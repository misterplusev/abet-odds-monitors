"""Fail-open odds metering. Provider credentials and URLs never enter receipts.

Receipts are written to the local outbox immediately and batched into a single
Hugging Face dataset commit when flushed (at cycle end via flush_consumer(),
at process exit via atexit, or when the oldest queued receipt exceeds
ABET_RECEIPT_FLUSH_SECONDS).
"""
import atexit
import base64
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

_next_prune = {}
_next_upload = {}
_touched_consumers = set()
_DEFAULT_FLUSH_SECONDS = 300.0


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def cutoff():
    return (datetime.now(timezone.utc).date() - timedelta(days=89)).isoformat()


def emit(event, record):
    try:
        print(event + " " + json.dumps(record, separators=(",", ":")), flush=True)
    except Exception:
        pass


def counter(response, name):
    value = response.headers.get(name, "")
    return int(value) if re.fullmatch(r"[0-9]{1,15}", value) else None


def folder_path(consumer):
    return Path(os.getenv("ABET_BASE_DIR", "/home/user/app")) / "data/credit_receipts" / consumer


def save(folder, record, suffix):
    path = folder / (record["id"] + suffix)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(suffix + ".tmp")
    tmp.write_text(json.dumps(record, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)
    return path


def store_and_log(folder, record, suffix):
    try:
        return save(folder, record, suffix)
    except Exception as exc:
        emit("[CREDIT_OUTBOX_ERROR]", {"id": record["id"], "error": type(exc).__name__})
        return None
    finally:
        emit("[CREDIT_RECEIPT]", record)


def prefix(environment):
    return "credit_receipts/v1/" + environment.replace("/", "--")


def remote_path(row):
    name = row["id"] + ("-pending" if row["state"] == "pending" else "") + ".json"
    return "/".join((prefix(row["environment"]), row["started_at"][:10], row["consumer"], name))


def commit(repo, token, operations):
    header = {"key": "header", "value": {"summary": "Odds receipt batch"}}
    body = "\n".join(json.dumps(op, separators=(",", ":")) for op in [header, *operations]) + "\n"
    r = requests.post("https://huggingface.co/api/datasets/" + repo + "/commit/main",
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/x-ndjson"},
                      data=body.encode(), timeout=(3, 8), allow_redirects=False)
    r.raise_for_status()
    if r.status_code != 200:
        raise RuntimeError("Receipt commit unconfirmed")


def prune_remote(repo, token, environment):
    root = prefix(environment)
    url = "https://huggingface.co/api/datasets/" + repo + "/tree/main/" + root
    expired = []
    while url:
        r = requests.get(url, headers={"Authorization": "Bearer " + token},
                         timeout=(3, 8))
        if r.status_code == 404:
            return
        r.raise_for_status()
        for item in r.json():
            path = item["path"]
            day = path.rsplit("/", 1)[-1]
            if (item["type"] == "directory" and path == root + "/" + day
                    and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and day < cutoff()):
                expired.append({"key": "deletedFolder", "value": {"path": path}})
        url = r.links.get("next", {}).get("url")
        if url and not url.startswith("https://huggingface.co/"):
            raise ValueError("Unexpected retention pagination origin")
    if expired:
        commit(repo, token, expired)


def _flush_interval():
    try:
        return max(0.0, float(os.getenv("ABET_RECEIPT_FLUSH_SECONDS", str(_DEFAULT_FLUSH_SECONDS))))
    except ValueError:
        return _DEFAULT_FLUSH_SECONDS


def _outbox_due(folder, now_wall):
    interval = _flush_interval()
    if interval <= 0:
        return True
    if not folder.exists():
        return False
    oldest = None
    for path in folder.glob("*.outbox"):
        try:
            mt = path.stat().st_mtime
            if oldest is None or mt < oldest:
                oldest = mt
        except OSError:
            continue
    return oldest is not None and (now_wall - oldest) >= interval


def flush(folder, current=None, remote=True):
    # Final files are immutable. Concurrent flushes can repeat the same ID safely.
    # Old pending intents use separate remote paths and cannot overwrite completed rows.
    rows = {}
    if current is not None:
        rows[remote_path(current)] = current
    sent = []
    oldest_day = cutoff()
    now = time.time()
    if folder.exists():
        for path in folder.glob("*"):
            if path.suffix not in (".outbox", ".json", ".pending"):
                continue
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
                if row["started_at"][:10] < oldest_day:
                    path.unlink(missing_ok=True)
                    continue
                if not remote or (path.suffix == ".pending" and now - path.stat().st_mtime < 3600):
                    continue
                rows[remote_path(row)] = row
                sent.append(path)
            except (FileNotFoundError, KeyError, ValueError, OSError):
                continue
    if not remote or not rows or time.monotonic() < _next_upload.get(folder, 0):
        return 0
    repo = os.getenv("ABET_STATE_REPO", "abetco/mlb-monitors-state")
    token = os.environ["HF_TOKEN"]
    ops = []
    for path, row in rows.items():
        payload = json.dumps(row, separators=(",", ":")).encode()
        ops.append({"key": "file", "value": {"path": path, "encoding": "base64",
                                              "content": base64.b64encode(payload).decode("ascii")}})
    try:
        commit(repo, token, ops)
    except Exception:
        _next_upload[folder] = time.monotonic() + 60
        raise
    for path in sent:
        path.unlink(missing_ok=True)
    environment = (current or next(iter(rows.values())))["environment"]
    if time.monotonic() >= _next_prune.get(environment, 0):
        _next_prune[environment] = time.monotonic() + 86400
        try:
            prune_remote(repo, token, environment)
        except Exception as exc:
            emit("[CREDIT_PRUNE_ERROR]", {"environment": environment, "error": type(exc).__name__})
    return len(ops)


def flush_consumer(consumer, *, remote=None):
    """Best-effort single-commit flush of all queued receipts for a consumer."""
    if remote is None:
        remote = os.getenv("ABET_ODDS_RECEIPTS_REMOTE") == "1"
    folder = folder_path(consumer)
    try:
        return flush(folder, current=None, remote=remote)
    except Exception as exc:
        emit("[CREDIT_UPLOAD_ERROR]", {"consumer": consumer, "error": type(exc).__name__})
        return 0


def flush_all():
    for consumer in list(_touched_consumers):
        flush_consumer(consumer)


atexit.register(flush_all)


def get(session, consumer, slot, route, url, *, params, timeout, sport=None, attempt=1, flush_now=False):
    remote = os.getenv("ABET_ODDS_RECEIPTS_REMOTE") == "1"
    environment = os.getenv("SPACE_ID", "abetco/mlb-monitors") if remote else "local-verification"
    folder = folder_path(consumer)
    _touched_consumers.add(consumer)
    rec = dict(id=uuid.uuid4().hex, consumer=consumer, environment=environment, slot=slot,
               route=route, sport=sport, attempt=attempt, cache="bypass", started_at=utc(),
               completed_at=None, state="pending", http=None, last=None, used=None, remaining=None)
    pending = store_and_log(folder, rec, ".pending")
    response = None
    try:
        response = session.get(url, params=params, timeout=timeout, allow_redirects=False)
        return response
    except requests.RequestException as exc:
        # The existing handlers catch Exception. Suppress credential-bearing request URLs.
        rec["error"] = type(exc).__name__
        raise RuntimeError("Provider transport failed; credit cost unknown") from None
    finally:
        try:
            rec.update(completed_at=utc(), state="transport_unknown" if response is None else "response")
            if response is not None:
                rec.update(http=response.status_code, last=counter(response, "x-requests-last"),
                           used=counter(response, "x-requests-used"), remaining=counter(response, "x-requests-remaining"))
            saved = store_and_log(folder, rec, ".outbox" if remote else ".json")
            if saved and pending:
                pending.unlink(missing_ok=True)
            if flush_now or (remote and (saved is None or _outbox_due(folder, time.time()))):
                flush(folder, rec if saved is None else None, remote)
        except Exception as exc:
            emit("[CREDIT_UPLOAD_ERROR]", {"id": rec["id"], "error": type(exc).__name__})
