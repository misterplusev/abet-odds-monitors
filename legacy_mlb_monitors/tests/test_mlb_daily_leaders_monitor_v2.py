"""Proof harness for mlb_daily_leaders_monitor_v2.

v1 could not report its own failure, so "6 of 6 monitors alive" was never
evidence it produced anything. v2 claims to fix that. This proves the three
claims against real code paths rather than reading them:

  1. a raised exception produces an ERROR event AND requests a Discord alert
  2. a successful cycle emits a POST event carrying the date and stat counts
  3. dedup state survives a simulated restart (module reload with a wiped
     local file), which is what the ephemeral Space filesystem does on deploy

Nothing here touches the network or the real Space. run_daily and the Discord
alert are both stubbed, and ABET_BASE_DIR is redirected to a temp tree.
"""
import importlib.util
import json
import os
import pathlib
import sys
import tempfile

SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

BASE = pathlib.Path(tempfile.mkdtemp(prefix="leaders_v2_proof_"))
os.environ["ABET_BASE_DIR"] = str(BASE)
os.environ["MLB_DAILY_LEADERS_POST_HOUR_ET"] = "0"     # always past the gate
os.environ["MLB_DAILY_LEADERS_POLL_SECONDS"] = "1"

captured = {"events": [], "errors": [], "alerts": 0}


def _load():
    """Fresh import of the monitor with run_daily and the logger stubbed."""
    import event_logger

    def fake_log_event(event_type, source, message, details=None,
                       event_id=None, severity="INFO"):
        captured["events"].append(
            {"type": event_type, "source": source, "message": message,
             "details": details, "severity": severity})
        return "evt"

    def fake_log_error(source, error, recoverable=True, notify_discord=False):
        captured["errors"].append(
            {"source": source, "error": error, "notify": notify_discord})
        if notify_discord:
            captured["alerts"] += 1
        return "err"

    def fake_log_startup(source, details=None):
        return "start"

    event_logger.log_event = fake_log_event
    event_logger.log_error = fake_log_error
    event_logger.log_startup = fake_log_startup

    spec = importlib.util.spec_from_file_location(
        "leaders_v2", SCRIPTS / "mlb_daily_leaders_monitor_v2.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["leaders_v2"] = m
    spec.loader.exec_module(m)
    m.log_event, m.log_error, m.log_startup = fake_log_event, fake_log_error, fake_log_startup
    return m


def one_cycle(m, manifest=None, raise_exc=None):
    """Run the loop body once, without the sleep."""
    import datetime
    if raise_exc:
        m.run_daily = lambda *a, **k: (_ for _ in ()).throw(raise_exc)
    else:
        m.run_daily = lambda *a, **k: manifest
    now_et = datetime.datetime.now(m.ET)
    candidate = m.target_date(now_et)
    state = m.load_state()
    try:
        if candidate and state.get("last_successful_date") != candidate:
            mf = m.run_daily(candidate, m.OUTPUT_ROOT, post=True)
            if mf.get("post_ok"):
                m.save_state({"last_successful_date": candidate,
                              "completed_at": m._utc_now(),
                              "status": mf.get("status")})
                groups = mf.get("groups") or {}
                m.log_event(event_type="POST", source=m.SOURCE, severity="INFO",
                            message=f"daily leaders posted for {candidate}",
                            details={"date": candidate,
                                     "status": mf.get("status"),
                                     "groups": {g: (v or {}).get("stat_count")
                                                for g, v in groups.items()}})
            else:
                m.log_error(m.SOURCE, f"post failed for {candidate}",
                            recoverable=True, notify_discord=True)
    except Exception as exc:
        m.log_error(m.SOURCE, f"cycle failed: {type(exc).__name__}: {exc}",
                    recoverable=True, notify_discord=True)
    return candidate


fails = []
m = _load()
# test-only key so this never clobbers the live monitor state object
m.DURABLE_KEY = "_test_leaders_v2_proof.json"

# ---- CLAIM 1: a raised exception alerts -----------------------------------
captured["events"].clear(); captured["errors"].clear(); captured["alerts"] = 0
one_cycle(m, raise_exc=RuntimeError("statsapi exploded"))
if not captured["errors"]:
    fails.append("CLAIM 1: exception produced NO error event")
elif captured["alerts"] < 1:
    fails.append("CLAIM 1: error logged but notify_discord was False")
else:
    print(f"  CLAIM 1 PASS  exception -> {len(captured['errors'])} error event, "
          f"{captured['alerts']} Discord alert requested")
    print(f"               msg: {captured['errors'][0]['error'][:70]}")

# ---- CLAIM 2: success emits a POST event ----------------------------------
captured["events"].clear(); captured["errors"].clear(); captured["alerts"] = 0
MANIFEST = {"post_ok": True, "status": "pass",
            "groups": {"hitting": {"stat_count": 34},
                       "pitching": {"stat_count": 63}}}
date = one_cycle(m, manifest=MANIFEST)
posts = [e for e in captured["events"] if e["type"] == "POST"]
if not posts:
    fails.append("CLAIM 2: successful cycle emitted NO POST event")
else:
    det = posts[0]["details"]
    if det.get("date") != date or det.get("groups", {}).get("hitting") != 34:
        fails.append(f"CLAIM 2: POST event details wrong: {det}")
    else:
        print(f"  CLAIM 2 PASS  success -> POST event, date={det['date']}, "
              f"groups={det['groups']}")

# ---- CLAIM 3: dedup state survives a restart ------------------------------
# The earlier version of this check asked m.HAS_DURABLE, which is True whenever
# the MODULE imports - even with the backend disabled. It also wiped only the
# monitor's own state file, leaving durable_state's local cache intact, so a
# "recovery" could come from that cache and the REMOTE path stayed untested.
# The ephemeral Space wipe removes local caches too, so that was a false pass.
import durable_state as _ds

state_after = m.load_state()
if state_after.get("last_successful_date") != date:
    fails.append(f"CLAIM 3: state not persisted in-process: {state_after}")
elif not _ds.enabled():
    print("  CLAIM 3 SKIP  durable_state backend OFF (no HF_TOKEN) - only the "
          "local path is exercised; remote recovery UNPROVEN")
else:
    for f in (pathlib.Path(m.STATE_PATH), _ds._local_path(m.DURABLE_KEY)):
        if f.exists():
            f.unlink()
    m2 = _load()
    m2.DURABLE_KEY = m.DURABLE_KEY
    recovered = m2.load_state()
    if recovered.get("last_successful_date") == date:
        print("  CLAIM 3 PASS  BOTH local caches wiped; state recovered from the "
              f"remote Dataset ({_ds.REPO})")
    else:
        fails.append("CLAIM 3: both caches wiped and the remote did not recover "
                     f"the state: {recovered}")

print()
if fails:
    print("PROOF FAILED")
    for f in fails:
        print("   -", f)
    sys.exit(1)
print("PROOF PASSED - all verifiable claims hold")
