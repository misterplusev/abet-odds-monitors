import base64
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import abet_credit_receipts as ledger


class Receipts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, ABET_BASE_DIR=tmp.name, HF_TOKEN="fixture",
                         ABET_ODDS_RECEIPTS_REMOTE="1", ABET_RECEIPT_FLUSH_SECONDS="300")
        env.start()
        self.addCleanup(env.stop)
        ledger._next_upload.clear()
        ledger._next_prune.clear()
        ledger._touched_consumers.clear()
        self.folder = ledger.folder_path("hf-nfl")
        self.session = Mock()
        self.response = requests.Response()
        self.response.status_code = 200
        self.response.headers["x-requests-last"] = "3"
        self.response.headers["x-requests-used"] = "211"
        self.session.get.return_value = self.response

    def fetch(self, **kwargs):
        return ledger.get(self.session, "hf-nfl", "API_2", "odds", "https://example.test",
                          params={"apiKey": "never-in-receipts"}, timeout=1, **kwargs)

    def test_burst_decoupled_then_single_batch_commit(self):
        commits = []
        def upload(repo, token, ops):
            commits.append([json.loads(base64.b64decode(op["value"]["content"])) for op in ops])
        with patch.object(ledger, "commit", side_effect=upload), patch.object(ledger, "prune_remote"):
            for _ in range(10):
                self.assertIs(self.fetch(), self.response)
            # Decoupled: 0 HF commits during the 10-call burst
            self.assertEqual(len(commits), 0)
            self.assertEqual(len(list(self.folder.glob("*.outbox"))), 10)
            count = ledger.flush_consumer("hf-nfl")
        self.assertEqual(count, 10)
        self.assertEqual([len(c) for c in commits], [10])
        self.assertFalse(list(self.folder.glob("*.outbox")))
        self.assertNotIn("never-in-receipts", str(commits))

    def test_outage_then_one_batch(self):
        commits = []
        def upload(repo, token, ops):
            self.assertTrue(self.session.get.called)
            commits.append([json.loads(base64.b64decode(op["value"]["content"])) for op in ops])
            if len(commits) == 1:
                raise requests.HTTPError("429")
        with patch.object(ledger, "commit", side_effect=upload), patch.object(ledger, "prune_remote"):
            self.assertIs(self.fetch(), self.response)
            self.assertEqual(ledger.flush_consumer("hf-nfl"), 0)
            self.assertIs(self.fetch(), self.response)
            self.assertEqual(ledger.flush_consumer("hf-nfl"), 0)  # backed off
            self.assertEqual(len(list(self.folder.glob("*.outbox"))), 2)
            ledger._next_upload.clear()
            self.assertIs(self.fetch(), self.response)
            self.assertEqual(ledger.flush_consumer("hf-nfl"), 3)
        self.assertEqual([len(c) for c in commits], [1, 3])
        self.assertFalse(list(self.folder.glob("*.outbox")))
        self.assertEqual(self.session.get.call_count, 3)
        self.assertNotIn("never-in-receipts", str(commits))
        self.assertEqual({r["last"] for r in commits[-1]}, {3})

    def test_disk_and_log_outage(self):
        with patch.object(ledger, "save", side_effect=OSError("full")), \
             patch("builtins.print", side_effect=BrokenPipeError()), \
             patch.object(ledger, "commit", side_effect=OSError()):
            self.assertIs(self.fetch(), self.response)
        self.session.get.assert_called_once()

    def test_io_order_transport_and_unknown_cost(self):
        history = []
        def provider(*args, **kwargs):
            self.assertEqual(len(list(self.folder.glob("*.pending"))), 1)
            history.append("provider")
            raise requests.Timeout()
        self.session.get.side_effect = provider
        with patch.object(ledger, "commit", side_effect=lambda *args: history.append("commit")), \
             patch.object(ledger, "prune_remote"):
            with redirect_stdout(io.StringIO()) as log, self.assertRaisesRegex(RuntimeError, "transport failed"):
                self.fetch()
            self.assertEqual(history, ["provider"])
            ledger.flush_consumer("hf-nfl")
        self.assertEqual(history, ["provider", "commit"])
        receipts = [json.loads(line.split("] ", 1)[1]) for line in log.getvalue().splitlines()
                    if line.startswith("[CREDIT_RECEIPT]")]
        self.assertEqual([r["state"] for r in receipts], ["pending", "transport_unknown"])
        self.assertIsNone(receipts[1]["last"])

    def test_retention_namespace_cutoff_and_404_ignored(self):
        root = ledger.prefix("abetco/mlb-monitors")
        r = Mock(status_code=200, links={})
        r.json.return_value = [{"type": "directory", "path": day} for day in
                               (root + "/2026-08-24", root + "/2026-08-25", "other/2020-01-01", root + "/keep")]
        with patch.object(ledger, "cutoff", return_value="2026-08-25"), \
             patch.object(ledger.requests, "get", return_value=r), \
             patch.object(ledger, "commit") as commit:
            ledger.prune_remote("repo", "token", "abetco/mlb-monitors")
        self.assertEqual(commit.call_args.args[2], [{"key": "deletedFolder", "value": {"path": root + "/2026-08-24"}}])

        r404 = Mock(status_code=404, links={})
        r404.raise_for_status.side_effect = requests.HTTPError("404")
        with patch.object(ledger.requests, "get", return_value=r404), \
             patch.object(ledger, "commit") as commit404:
            ledger.prune_remote("repo", "token", "abetco/mlb-monitors")
        commit404.assert_not_called()

    def test_prune_error_does_not_log_upload_error(self):
        with patch.object(ledger, "commit"), \
             patch.object(ledger, "prune_remote", side_effect=requests.HTTPError("502")), \
             redirect_stdout(io.StringIO()) as log:
            self.fetch()
            sent = ledger.flush_consumer("hf-nfl")
        self.assertEqual(sent, 1)
        out = log.getvalue()
        self.assertIn("[CREDIT_PRUNE_ERROR]", out)
        self.assertNotIn("[CREDIT_UPLOAD_ERROR]", out)

    def test_nfl_halts_on_depletion_and_batches_probes(self):
        import importlib
        import logging
        nfl_mod = importlib.import_module("abet_odds_nfl.sources.theoddsapi")
        def close_logs():
            for logger_name in list(logging.Logger.manager.loggerDict) + [""]:
                lg = logging.getLogger(logger_name)
                for h in list(lg.handlers):
                    if isinstance(h, logging.FileHandler):
                        lg.removeHandler(h)
                        h.close()
        self.addCleanup(close_logs)
        mgr = object.__new__(nfl_mod.APIKeyManager)
        mgr.env_keys = [("k1", "API_1"), ("k2", "API_2")]
        mgr.selected_key = None
        mgr.selected_id = None
        mgr.state = {
            "period": mgr._current_period(),
            "keys": [
                {"id": "API_1", "key": "k1", "active": True, "credits_remaining": 0, "credits_used": 500},
                {"id": "API_2", "key": "k2", "active": True, "credits_remaining": 0, "credits_used": 500},
            ],
        }
        mgr._save_state = Mock()
        # Must HALT (return empty), NEVER reset credits to 500
        with patch.object(nfl_mod, "log_error"), patch.object(nfl_mod, "log_info"), patch.object(nfl_mod, "log_warn"):
            key, kid = mgr.get_key()
            self.assertEqual((key, kid), ("", ""))
            self.assertEqual([k["credits_remaining"] for k in mgr.state["keys"]], [0, 0])

            # probe_balances batches all probed keys into ONE HF commit
            probe_resp = requests.Response()
            probe_resp.status_code = 200
            probe_resp.headers["x-requests-remaining"] = "12"
            probe_resp.headers["x-requests-used"] = "488"
            commits = []
            with patch.object(nfl_mod._session, "get", return_value=probe_resp), \
                 patch.object(ledger, "commit", side_effect=lambda r, t, ops: commits.append(len(ops))), \
                 patch.object(ledger, "prune_remote"):
                probed = mgr.probe_balances()
        self.assertEqual(probed, 2)
        self.assertEqual(commits, [2])
        self.assertEqual([k["credits_remaining"] for k in mgr.state["keys"]], [12, 12])


if __name__ == "__main__":
    unittest.main()
