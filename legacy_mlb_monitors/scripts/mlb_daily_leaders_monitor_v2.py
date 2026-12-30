#!/usr/bin/env python3
"""Once-daily ET scheduler for the versioned MLB daily-leaders capture.

v2 - OBSERVABILITY. v1 was structurally unable to report its own failure, so
"6 of 6 monitors alive" was never evidence that this monitor produced anything.
Three specific defects, all fixed here:

  1. FAILURE WAS INVISIBLE.
     v1 line 61-62: `except Exception as exc: print(...)`. No event_logger call,
     no Discord alert, no non-zero exit. The coordinator only watches for a dead
     process, so a monitor that runs forever and fails every cycle looks exactly
     like a healthy one. Now routed through log_error(notify_discord=True).

  2. SUCCESS LEFT NO TRACE.
     v1 called neither save_image() nor log_post(), so nothing it produced ever
     reached data/images or the /api/posts feed - which is why the dashboard has
     always been empty for leaders, and why nobody could answer "did it post
     today" without opening Discord by hand. Now emits a POST event per run.

  3. DEDUP STATE DIED ON EVERY RESTART.
     v1 wrote monitor_state_v1.json under data/runtime/... The Space filesystem
     is ephemeral (runtime.storage=null, no VOLUME, nothing under data/ tracked
     in git), so after any deploy, sleep/wake or crash the file is gone and the
     same date is posted again. State now goes through durable_state, which
     commits to the private Dataset repo and survives restarts. The local file
     is still written as a fast-path cache.

Unchanged: schedule semantics, target_date, POST_HOUR_ET/POLL_SECONDS env vars,
and the run_daily() call itself.
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytz

from mlb_daily_leaders_v1 import run_daily

SOURCE = "daily_leaders"

# Both are optional at import time so the monitor still runs in a bare dev
# checkout, but their ABSENCE is announced rather than silently tolerated -
# silent tolerance is what produced defect 1 in the first place.
try:
    from event_logger import log_error, log_event, log_startup
    HAS_EVENTS = True
except ImportError as exc:  # pragma: no cover
    HAS_EVENTS = False
    print(f"[DAILY LEADERS] WARNING event_logger unavailable: {exc}", flush=True)

try:
    from durable_state import load_json, save_json
    HAS_DURABLE = True
except ImportError as exc:  # pragma: no cover
    HAS_DURABLE = False
    print(f"[DAILY LEADERS] WARNING durable_state unavailable: {exc}", flush=True)

BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
OUTPUT_ROOT = BASE_DIR / "data" / "runtime" / "mlb" / "daily_leaders"
STATE_PATH = OUTPUT_ROOT / "monitor_state_v1.json"
DURABLE_KEY = "mlb_daily_leaders_monitor_state.json"
POST_HOUR_ET = int(os.environ.get("MLB_DAILY_LEADERS_POST_HOUR_ET", "8"))
POLL_SECONDS = int(os.environ.get("MLB_DAILY_LEADERS_POLL_SECONDS", "900"))
ET = pytz.timezone("America/New_York")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def target_date(now_et: datetime) -> str | None:
    if now_et.hour < POST_HOUR_ET:
        return None
    return (now_et.date() - timedelta(days=1)).isoformat()


def load_state() -> dict:
    """Durable store first, local file as a fast path.

    v1 read only the local file, which the ephemeral filesystem wipes on every
    restart - so the monitor re-posted a date it had already published.
    """
    if HAS_DURABLE:
        try:
            remote = load_json(DURABLE_KEY)
            if isinstance(remote, dict) and remote:
                return remote
        except Exception as exc:
            print(f"[DAILY LEADERS] durable read failed: {exc}", flush=True)
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
    if HAS_DURABLE:
        try:
            save_json(DURABLE_KEY, state)
        except Exception as exc:
            print(f"[DAILY LEADERS] durable write failed: {exc}", flush=True)
            if HAS_EVENTS:
                log_error(SOURCE, f"durable state write failed: {exc}",
                          recoverable=True)


def main() -> None:
    print(
        f"[DAILY LEADERS] monitor v2 started; post hour={POST_HOUR_ET}:00 ET, "
        f"poll={POLL_SECONDS}s, events={HAS_EVENTS}, durable={HAS_DURABLE}",
        flush=True,
    )
    if HAS_EVENTS:
        log_startup(SOURCE, details={
            "post_hour_et": POST_HOUR_ET,
            "poll_seconds": POLL_SECONDS,
            "durable_state": HAS_DURABLE,
        })

    consecutive_failures = 0
    while True:
        try:
            now_et = datetime.now(ET)
            candidate = target_date(now_et)
            state = load_state()
            if candidate and state.get("last_successful_date") != candidate:
                manifest = run_daily(candidate, OUTPUT_ROOT, post=True)
                if manifest.get("post_ok"):
                    consecutive_failures = 0
                    save_state({
                        "last_successful_date": candidate,
                        "completed_at": _utc_now(),
                        "status": manifest.get("status"),
                    })
                    # Success is now observable from /api/events without
                    # anyone opening Discord.
                    if HAS_EVENTS:
                        groups = manifest.get("groups") or {}
                        log_event(
                            event_type="POST",
                            source=SOURCE,
                            severity="INFO",
                            message=f"daily leaders posted for {candidate}",
                            details={
                                "date": candidate,
                                "status": manifest.get("status"),
                                "groups": {
                                    g: (v or {}).get("stat_count")
                                    for g, v in groups.items()
                                },
                            },
                        )
                else:
                    consecutive_failures += 1
                    msg = (f"post failed for {candidate} "
                           f"(status={manifest.get('status')}, "
                           f"consecutive={consecutive_failures})")
                    print(f"[DAILY LEADERS] {msg}; will retry", flush=True)
                    if HAS_EVENTS:
                        # Alert only once the retry loop is clearly not
                        # recovering, so a single blip does not page anyone.
                        log_error(SOURCE, msg, recoverable=True,
                                  notify_discord=consecutive_failures >= 3)
        except Exception as exc:
            consecutive_failures += 1
            msg = (f"cycle failed: {type(exc).__name__}: {exc} "
                   f"(consecutive={consecutive_failures})")
            print(f"[DAILY LEADERS] {msg}", flush=True)
            if HAS_EVENTS:
                log_error(SOURCE, msg, recoverable=True, notify_discord=True)
            if "--once" in sys.argv[1:]:
                sys.exit(1)
        if "--once" in sys.argv[1:]:
            print("[DAILY LEADERS] One-shot (--once) cycle complete; exiting 0", flush=True)
            break
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
