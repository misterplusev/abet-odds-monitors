#!/usr/bin/env python3
"""Once-daily ET scheduler for the versioned MLB daily-leaders capture."""

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytz

from mlb_daily_leaders_v1 import run_daily


BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
OUTPUT_ROOT = BASE_DIR / "data" / "runtime" / "mlb" / "daily_leaders"
STATE_PATH = OUTPUT_ROOT / "monitor_state_v1.json"
POST_HOUR_ET = int(os.environ.get("MLB_DAILY_LEADERS_POST_HOUR_ET", "8"))
POLL_SECONDS = int(os.environ.get("MLB_DAILY_LEADERS_POLL_SECONDS", "900"))
ET = pytz.timezone("America/New_York")


def target_date(now_et: datetime) -> str | None:
    if now_et.hour < POST_HOUR_ET:
        return None
    return (now_et.date() - timedelta(days=1)).isoformat()


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def main() -> None:
    print(
        f"[DAILY LEADERS] monitor v1 started; post hour={POST_HOUR_ET}:00 ET",
        flush=True,
    )
    while True:
        try:
            now_et = datetime.now(ET)
            candidate = target_date(now_et)
            state = load_state()
            if candidate and state.get("last_successful_date") != candidate:
                manifest = run_daily(candidate, OUTPUT_ROOT, post=True)
                if manifest.get("post_ok"):
                    save_state({
                        "last_successful_date": candidate,
                        "completed_at": datetime.utcnow().isoformat() + "Z",
                        "status": manifest.get("status"),
                    })
                else:
                    print(f"[DAILY LEADERS] post failed for {candidate}; will retry", flush=True)
        except Exception as exc:
            # requests/urllib3 put the FULL webhook URL (id + token) into the
            # exception text. Log the failure without ever printing the secret.
            import re as _re
            _msg = _re.sub(r"(/api/webhooks/\d+/)[\w-]+", r"\1<redacted>", str(exc))
            print(f"[DAILY LEADERS] cycle failed: {type(exc).__name__}: {_msg}", flush=True)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
