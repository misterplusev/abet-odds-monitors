#!/usr/bin/env python3
"""
launcher.py — Hugging Face Spaces entry point for MLB Monitor Suite.

Responsibilities:
  1. Ensure runtime directory tree exists
  2. Start mlb_coordinator.py as a managed subprocess
  3. Serve an HTTP status dashboard on port 7860 (HF requirement)
  4. Auto-restart coordinator if it dies
  5. Serve live stats from runtime JSON files + Supabase
"""

import os
import sys
import json
import time
import signal
import threading
import subprocess
import traceback
import datetime as dt
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler

# ─────────────────────────────────────────────────────────────────────────────
# Paths — must match what monitors use (ABET_BASE_DIR / data / runtime / mlb)
# ─────────────────────────────────────────────────────────────────────────────

BASE_DIR      = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
RUNTIME_DIR   = BASE_DIR / "data" / "runtime" / "mlb"
LOGS_DIR      = BASE_DIR / "data" / "logs"
SCRIPTS_DIR   = Path(__file__).parent / "scripts"
COORDINATOR   = SCRIPTS_DIR / "mlb_coordinator.py"
def _dated_log(name):
    """Date-stamped log path so history accumulates."""
    return LOGS_DIR / f"{name}_{dt.date.today().isoformat()}.log"

COORD_LOG     = _dated_log("coordinator")
LAUNCHER_LOG  = _dated_log("launcher")

# Runtime stat files written by monitors (same paths as monitors use)
LEARN_FILES = {
    "lineup":   RUNTIME_DIR / "lineup_learning.json",
    "umpire":   RUNTIME_DIR / "umpire_learning.json",
    "pitcher":  RUNTIME_DIR / "pitcher_learning.json",
}

# ─────────────────────────────────────────────────────────────────────────────
# Globals
# ─────────────────────────────────────────────────────────────────────────────

coordinator_proc = None
restart_count    = 0
start_time       = time.time()
shutdown_flag    = threading.Event()
_supabase_client = None  # Initialized in main()

# Try importing SupabaseClient for dashboard stats
try:
    sys.path.insert(0, str(SCRIPTS_DIR))
    from supabase_client import SupabaseClient
    _HAS_SUPABASE = True
except ImportError:
    _HAS_SUPABASE = False

# Structured event logger
try:
    from event_logger import (
        log_event, log_crash, log_startup, log_shutdown, log_error,
        log_watchdog_action, EventType, send_discord_system_alert,
        COLOR_STARTUP, COLOR_SHUTDOWN, COLOR_CRASH, COLOR_WARN,
        increment_coordinator_restart, read_recent_events, get_system_health,
    )
    _HAS_EVENT_LOGGER = True
except ImportError as e:
    print(f"[LAUNCHER] ⚠ event_logger not available: {e}", flush=True)
    _HAS_EVENT_LOGGER = False

# ─────────────────────────────────────────────────────────────────────────────
# Directory setup
# ─────────────────────────────────────────────────────────────────────────────

def setup_dirs():
    for d in [BASE_DIR, RUNTIME_DIR, LOGS_DIR,
              BASE_DIR / "data" / "database",
              BASE_DIR / "data" / "raw_odds",
              RUNTIME_DIR / "charts",
              RUNTIME_DIR / "lineup_snapshots",
              RUNTIME_DIR / "umpire_snapshots",
              RUNTIME_DIR / "pitcher_snapshots"]:
        d.mkdir(parents=True, exist_ok=True)

    # Prune old logs (keep 14 days)
    if LOGS_DIR.exists():
        cutoff = dt.date.today() - dt.timedelta(days=14)
        for f in LOGS_DIR.glob("*_*.log"):
            try:
                # Parse date from filename: name_YYYY-MM-DD.log
                date_part = f.stem.rsplit("_", 1)[-1]
                fdate = dt.date.fromisoformat(date_part)
                if fdate < cutoff:
                    f.unlink()
                    log(f"  Pruned old log: {f.name}")
            except (ValueError, IndexError):
                pass

# ─────────────────────────────────────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────────────────────────────────────

def log(msg: str):
    ts = dt.datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    try:
        with open(LAUNCHER_LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass

# ─────────────────────────────────────────────────────────────────────────────
# Coordinator management
# ─────────────────────────────────────────────────────────────────────────────

def start_coordinator():
    global coordinator_proc, restart_count

    if not COORDINATOR.exists():
        log(f"✗ Coordinator not found: {COORDINATOR}")
        return False

    try:
        # Route coordinator + all monitor stdout/stderr to today's dated log
        # tail_logs() thread will relay new content to container stdout
        today_log = LOGS_DIR / f"coordinator_{dt.date.today().isoformat()}.log"
        log_fh = open(today_log, "a", buffering=1)
        coordinator_proc = subprocess.Popen(
            [sys.executable, "-u", str(COORDINATOR)],
            cwd=str(SCRIPTS_DIR),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
        )
        restart_count += 1
        log(f"✓ Coordinator started PID={coordinator_proc.pid} (start #{restart_count})")
        log(f"  Logging to: {today_log}")
        return True
    except Exception as e:
        log(f"✗ Failed to start coordinator: {e}")
        return False


def tail_logs():
    """Background thread: tail monitor log files to stdout so HF logs show output."""
    import glob
    seen_positions = {}
    while not shutdown_flag.is_set():
        log_dir = LOGS_DIR
        if log_dir.exists():
            for log_file in sorted(log_dir.glob("*.log")):
                key = str(log_file)
                pos = seen_positions.get(key, 0)
                try:
                    with open(log_file, encoding='utf-8', errors='replace') as f:
                        f.seek(pos)
                        new_content = f.read()
                        if new_content:
                            for line in new_content.splitlines():
                                print(f"[{log_file.stem}] {line}", flush=True)
                        seen_positions[key] = f.tell()
                except Exception:
                    pass
        time.sleep(5)


def coordinator_watchdog():
    """Background thread: restart coordinator if it dies.

    Protected with try/except to prevent silent thread death.
    Uses exponential backoff for rapid crash-loops.
    Sends Discord alerts on coordinator crash/restart.
    """
    consecutive_crashes = 0
    MAX_BACKOFF = 300  # 5 minute max between restarts

    while not shutdown_flag.is_set():
        try:
            time.sleep(30)
            if coordinator_proc is None:
                continue
            if coordinator_proc.poll() is not None:
                rc = coordinator_proc.returncode
                consecutive_crashes += 1

                # Exponential backoff: 10s, 20s, 40s, 80s, 160s, 300s (capped)
                delay = min(10 * (2 ** (consecutive_crashes - 1)), MAX_BACKOFF)

                log(f"⚠ Coordinator exited (rc={rc}), crash #{consecutive_crashes}. "
                    f"Restarting in {delay}s …")

                # Structured logging + Discord alert
                if _HAS_EVENT_LOGGER:
                    event_id = log_crash(
                        "launcher", rc,
                        monitor_name="coordinator",
                        restart_num=consecutive_crashes,
                        max_restarts=0,  # unlimited for coordinator
                    )
                    log_watchdog_action(
                        "launcher", "restart_coordinator",
                        "coordinator",
                        details={
                            "exit_code": rc,
                            "consecutive_crashes": consecutive_crashes,
                            "backoff_delay": delay,
                        },
                    )

                time.sleep(delay)

                if not shutdown_flag.is_set():
                    success = start_coordinator()
                    if success:
                        if _HAS_EVENT_LOGGER:
                            increment_coordinator_restart()
                        # Reset backoff on successful start (will re-increment if it crashes again)
                        if consecutive_crashes > 3:
                            log(f"⚠ Coordinator has crashed {consecutive_crashes} times today")
                    else:
                        log(f"✗ Failed to restart coordinator (attempt #{consecutive_crashes})")
                        if _HAS_EVENT_LOGGER:
                            log_error("launcher", "Failed to restart coordinator",
                                      recoverable=True, notify_discord=True)
            else:
                # Coordinator is running — slowly reset consecutive counter
                if consecutive_crashes > 0:
                    # Only reset after coordinator has been stable for 5 minutes (10 poll cycles)
                    consecutive_crashes = max(0, consecutive_crashes - 1)

        except Exception as e:
            # CRITICAL: Protect the watchdog thread from dying
            log(f"✗ WATCHDOG ERROR: {e}")
            try:
                import traceback as _tb
                _tb.print_exc()
            except Exception:
                pass

            if _HAS_EVENT_LOGGER:
                try:
                    log_error("launcher", f"Watchdog thread error: {str(e)[:300]}",
                              recoverable=True, notify_discord=True)
                except Exception:
                    pass

            # Sleep and continue — the watchdog must never die
            time.sleep(60)


def keepalive_ping():
    """Background thread: multi-strategy keepalive to GUARANTEE HF never sleeps.

    HuggingFace free CPU Spaces sleep after gcTimeout (48h) of no external
    HTTP traffic. The timeout CANNOT be changed on free tier.

    For PRIVATE spaces, unauthenticated pings return 404 at the HF proxy
    level — the request never reaches the container and doesn't count.

    Defense layers:
      1. Authenticated ping to Space URL every 10 min (counted as real traffic)
      2. HF API GET to /api/spaces/{repo} (secondary heartbeat)
      3. HF API status check — if Space is SLEEPING, auto-restart it
      4. Discord alert if keepalive is failing
    """
    import urllib.request
    import ssl

    SPACE_URL = os.environ.get("SPACE_URL", "https://abetco-mlb-monitors.hf.space/")
    HF_TOKEN = os.environ.get("HF_TOKEN", "")
    REPO_ID = "abetco/mlb-monitors"
    HF_API_URL = f"https://huggingface.co/api/spaces/{REPO_ID}"
    HF_RESTART_URL = f"https://huggingface.co/api/spaces/{REPO_ID}/restart"
    PING_INTERVAL = 600  # 10 minutes — aggressive to be safe

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    ping_count = 0
    consecutive_failures = 0

    # Alert on startup if no token
    if not HF_TOKEN:
        log("🚨 CRITICAL: HF_TOKEN not set — keepalive CANNOT prevent sleep for private Spaces!")
        if _HAS_EVENT_LOGGER:
            try:
                send_discord_system_alert(
                    "🚨 KEEPALIVE BROKEN — No HF_TOKEN",
                    "The HF_TOKEN environment variable is not set. "
                    "Keepalive pings cannot authenticate, and the Space **will sleep** "
                    "after 48 hours. Set HF_TOKEN as a Space secret immediately.",
                    color=0xFF0000,
                )
            except Exception:
                pass

    while not shutdown_flag.is_set():
        time.sleep(PING_INTERVAL)
        ping_count += 1
        ok = False

        # ── Strategy 1: Authenticated ping to Space URL ────────────────
        # Goes through HF proxy with Bearer auth → reaches container → counts as traffic
        if HF_TOKEN:
            try:
                headers = {
                    "User-Agent": "ABET-KeepAlive/1.0",
                    "Authorization": f"Bearer {HF_TOKEN}",
                }
                req = urllib.request.Request(SPACE_URL, headers=headers)
                with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
                    status = resp.status
                if ping_count % 6 == 1:  # Log every ~1 hour instead of every ping
                    log(f"✓ Keepalive #{ping_count} OK (auth {status})")
                ok = True
            except Exception as e:
                log(f"⚠ Keepalive auth ping failed: {e}")

        # ── Strategy 2: HF API GET (secondary heartbeat) ──────────────
        # Calling the API about the Space may count as activity
        if not ok and HF_TOKEN:
            try:
                headers = {
                    "User-Agent": "ABET-KeepAlive/1.0",
                    "Authorization": f"Bearer {HF_TOKEN}",
                }
                req = urllib.request.Request(HF_API_URL, headers=headers)
                with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
                    status = resp.status
                log(f"✓ Keepalive #{ping_count} OK (API {status})")
                ok = True

                # ── Strategy 3: Check if Space is sleeping and auto-wake ──
                # Parse the API response to check runtime stage
                try:
                    import json as _json
                    space_data = _json.loads(body)
                    stage = space_data.get("runtime", {}).get("stage", "UNKNOWN")
                    if stage in ("SLEEPING", "PAUSED", "STOPPED"):
                        log(f"🚨 Space is {stage}! Sending restart command...")
                        restart_req = urllib.request.Request(
                            HF_RESTART_URL,
                            data=b"",
                            headers={
                                "Authorization": f"Bearer {HF_TOKEN}",
                                "Content-Type": "application/json",
                            },
                            method="POST",
                        )
                        with urllib.request.urlopen(restart_req, timeout=30, context=ctx) as rr:
                            log(f"✓ Restart command sent (status {rr.status})")

                        if _HAS_EVENT_LOGGER:
                            send_discord_system_alert(
                                "🔄 Space Auto-Restarted",
                                f"Keepalive detected Space was **{stage}** and sent a restart command. "
                                f"This should not happen if keepalive is working correctly.",
                                color=0xFF9900,
                            )
                except Exception as parse_e:
                    log(f"⚠ Failed to parse Space status: {parse_e}")

            except Exception as e:
                log(f"⚠ Keepalive API ping failed: {e}")

        # ── Strategy 4: Localhost self-ping (in-container fallback) ────
        if not ok:
            try:
                req = urllib.request.Request(
                    "http://localhost:7860/",
                    headers={"User-Agent": "ABET-KeepAlive/1.0"},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    status = resp.status
                log(f"⚠ Keepalive #{ping_count} localhost only ({status}) — auth ping failed!")
            except Exception as e2:
                log(f"🚨 Keepalive #{ping_count} ALL strategies failed: {e2}")

        # ── Failure tracking + Discord alert ──────────────────────────
        if ok:
            if consecutive_failures > 0:
                log(f"✓ Keepalive recovered after {consecutive_failures} failures")
            consecutive_failures = 0
        else:
            consecutive_failures += 1
            # Alert after 3 consecutive failures (~30 min of no successful pings)
            if consecutive_failures == 3 and _HAS_EVENT_LOGGER:
                try:
                    send_discord_system_alert(
                        "⚠️ Keepalive Failing",
                        f"Keepalive has failed {consecutive_failures} times in a row. "
                        f"The Space may go to sleep if this continues. "
                        f"HF_TOKEN set: {'Yes' if HF_TOKEN else '**NO**'}",
                        color=0xFF0000,
                    )
                except Exception:
                    pass
            # Every 30 failures (~5 hours), send another alert
            if consecutive_failures > 0 and consecutive_failures % 30 == 0 and _HAS_EVENT_LOGGER:
                try:
                    send_discord_system_alert(
                        "🚨 Keepalive Still Failing",
                        f"Keepalive has failed {consecutive_failures} consecutive times "
                        f"({consecutive_failures * PING_INTERVAL // 60} min). "
                        f"Space will sleep at 48h mark!",
                        color=0xFF0000,
                    )
                except Exception:
                    pass

# ─────────────────────────────────────────────────────────────────────────────
# Stats helpers
# ─────────────────────────────────────────────────────────────────────────────

def read_learn(name: str) -> dict:
    """Read ML stats from local JSON first, then fallback to Supabase."""
    path = LEARN_FILES.get(name)
    if path and path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass

    # Fallback: read from Supabase if available
    if _supabase_client and _supabase_client.connected:
        try:
            stats = _supabase_client.get_stats(name)
            if stats and stats.get("median_hours"):
                return {
                    "stats": {"global": {
                        "median": stats.get("median_hours", 0),
                        "n": stats.get("sample_count", 0),
                    }},
                    "discoveries_all": [None] * stats.get("sample_count", 0),
                }
        except Exception:
            pass
    return {}


def uptime_str() -> str:
    secs = int(time.time() - start_time)
    h, rem = divmod(secs, 3600)
    m, s   = divmod(rem, 60)
    return f"{h}h {m}m {s}s"


def coord_status() -> str:
    if coordinator_proc is None:
        return "not started"
    if coordinator_proc.poll() is None:
        return f"running (PID {coordinator_proc.pid})"
    return f"stopped (rc={coordinator_proc.returncode})"


def _log_history_html() -> str:
    """List historical log files with sizes."""
    if not LOGS_DIR.exists():
        return "<p>No log directory</p>"
    files = sorted(LOGS_DIR.glob("*.log"), reverse=True)
    if not files:
        return "<p>No log files yet</p>"
    rows = ""
    for f in files[:20]:
        sz = f.stat().st_size
        if sz > 1024 * 1024:
            sz_str = f"{sz / (1024*1024):.1f} MB"
        elif sz > 1024:
            sz_str = f"{sz / 1024:.1f} KB"
        else:
            sz_str = f"{sz} B"
        rows += f"<tr><td>{f.name}</td><td>{sz_str}</td></tr>"
    return f"<table><tr><th>File</th><th>Size</th></tr>{rows}</table>"


def last_log_lines(n: int = 20) -> str:
    # Read from today's coordinator log
    today_log = LOGS_DIR / f"coordinator_{dt.date.today().isoformat()}.log"
    try:
        lines = today_log.read_text(errors="replace").splitlines()
        return "\n".join(lines[-n:])
    except Exception:
        return "(no log yet)"

# ─────────────────────────────────────────────────────────────────────────────
# HTTP status server
# ─────────────────────────────────────────────────────────────────────────────

STATUS_CSS = """
body{font-family:monospace;background:#0d1117;color:#e6edf3;margin:0;padding:20px}
h1{color:#58a6ff;border-bottom:1px solid #30363d;padding-bottom:8px}
h2{color:#79c0ff;margin-top:24px;margin-bottom:8px}
.card{background:#161b22;border:1px solid #30363d;border-radius:6px;padding:16px;margin:8px 0}
.ok{color:#3fb950}.warn{color:#d29922}.err{color:#f85149}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
pre{background:#010409;padding:12px;border-radius:4px;overflow-x:auto;font-size:12px;
    white-space:pre-wrap;max-height:300px;overflow-y:auto}
.label{color:#8b949e;font-size:12px}
.value{font-size:18px;font-weight:bold}
table{border-collapse:collapse;width:100%}
td,th{padding:6px 12px;border-bottom:1px solid #21262d;text-align:left}
th{color:#8b949e;font-size:12px}
"""

def _odds_summary() -> dict:
    """Read odds_v3.db and return a JSON summary."""
    import sqlite3
    db_path = BASE_DIR / "data" / "database" / "odds_v3.db"
    if not db_path.exists():
        return {"error": "odds_v3.db not found", "games": [], "total_records": 0}

    try:
        conn = sqlite3.connect(str(db_path), timeout=5)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        # Game count and list
        c.execute("SELECT game_id, sport_key, commence_time, home_team, away_team, last_update FROM games ORDER BY commence_time DESC LIMIT 100")
        games = [dict(r) for r in c.fetchall()]

        # Total odds records
        c.execute("SELECT COUNT(*) FROM odds")
        odds_count = c.fetchone()[0]

        # Total history records
        c.execute("SELECT COUNT(*) FROM odds_history")
        history_count = c.fetchone()[0]

        # Latest fetch timestamp
        c.execute("SELECT MAX(fetch_timestamp) FROM odds_history")
        latest_fetch = c.fetchone()[0]

        # API usage summary
        c.execute("SELECT COUNT(*), SUM(credits_used) FROM api_usage")
        usage_row = c.fetchone()
        total_fetches = usage_row[0] or 0
        total_credits = usage_row[1] or 0

        conn.close()

        return {
            "games": games,
            "game_count": len(games),
            "odds_records": odds_count,
            "history_records": history_count,
            "latest_fetch": latest_fetch,
            "api_fetches": total_fetches,
            "api_credits_used": total_credits,
            "db_path": str(db_path),
            "db_size_mb": round(db_path.stat().st_size / (1024 * 1024), 2),
        }
    except Exception as e:
        return {"error": str(e), "games": [], "total_records": 0}


def _odds_game_detail(game_id: str) -> dict:
    """Return detailed odds for a specific game."""
    import sqlite3
    db_path = BASE_DIR / "data" / "database" / "odds_v3.db"
    if not db_path.exists():
        return {"error": "odds_v3.db not found"}

    try:
        conn = sqlite3.connect(str(db_path), timeout=5)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        # Game info
        c.execute("SELECT * FROM games WHERE game_id = ?", (game_id,))
        game = c.fetchone()
        if not game:
            conn.close()
            return {"error": f"Game {game_id} not found"}

        # Current odds
        c.execute("""
            SELECT bookmaker_key, bookmaker_title, market_key, outcome_name,
                   price_decimal, point, bet_limit, timestamp
            FROM odds WHERE game_id = ? AND bookmaker_key != 'betrivers' ORDER BY market_key, bookmaker_key
        """, (game_id,))
        current_odds = [dict(r) for r in c.fetchall()]

        # History (last 50 entries per market)
        c.execute("""
            SELECT bookmaker_key, market_key, outcome_name, price_decimal,
                   point, bet_limit, fetch_timestamp
            FROM odds_history WHERE game_id = ? AND bookmaker_key != 'betrivers'
            ORDER BY fetch_timestamp DESC LIMIT 200
        """, (game_id,))
        history = [dict(r) for r in c.fetchall()]

        conn.close()

        return {
            "game": dict(game),
            "current_odds": current_odds,
            "history": history,
            "history_count": len(history),
        }
    except Exception as e:
        return {"error": str(e)}


def _read_api_state() -> dict:
    """Read api_state.json for API key status display."""
    path = RUNTIME_DIR / "api_state.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def _api_keys_json() -> dict:
    """Return API key status as JSON (for /api/keys endpoint)."""
    state = _read_api_state()
    keys = []
    # Handle flat format from APIKeyManager: {API_1: {...}, ...}
    for kid in sorted(k for k in state if k.startswith("API_")):
        ks = state[kid]
        keys.append({
            "id": kid,
            "credits_used": ks.get("credits_used", 0),
            "credits_limit": 500,
            "total_requests": ks.get("total_requests", 0),
            "last_used": ks.get("last_used"),
        })
    # Handle seeded format: {"keys": [...]}
    if not keys and isinstance(state.get("keys"), list):
        for k in state["keys"]:
            keys.append({
                "id": k.get("id", "?"),
                "credits_used": k.get("credits_used", k.get("total_used", 0)),
                "credits_limit": 500,
                "total_requests": k.get("total_requests", 0),
                "last_used": k.get("last_used"),
            })
    return {
        "keys": keys,
        "total_keys": len(keys),
        "last_updated": state.get("last_updated"),
    }


def _api_keys_html() -> str:
    """Build HTML for API key rotation status section."""
    data = _api_keys_json()
    keys = data.get("keys", [])
    if not keys:
        return "<p>No API key state available yet</p>"

    rows = ""
    for k in keys:
        kid = k["id"]
        used = k["credits_used"]
        total_req = k["total_requests"]
        last = k.get("last_used", "—") or "—"
        if last != "—":
            try:
                last = dt.datetime.fromisoformat(last).strftime("%H:%M %b %d")
            except Exception:
                pass
        pct = min(100, int((used / 500) * 100)) if used else 0
        color = "#3fb950" if pct < 60 else "#d29922" if pct < 90 else "#f85149"
        rows += (
            f"<tr>"
            f"<td>{kid}</td>"
            f"<td>{used}/500</td>"
            f"<td><div style='background:#21262d;height:10px;border-radius:5px;width:100px;display:inline-block'>"
            f"<div style='background:{color};height:10px;border-radius:5px;width:{pct}px'></div></div> {pct}%</td>"
            f"<td>{total_req}</td>"
            f"<td>{last}</td>"
            f"</tr>"
        )

    updated = data.get("last_updated", "—") or "—"
    return (
        f"<table>"
        f"<tr><th>Key ID</th><th>Credits Used</th><th>Usage</th><th>Requests</th><th>Last Used</th></tr>"
        f"{rows}"
        f"</table>"
        f"<p class='label'>Last updated: {updated}</p>"
    )


def _daily_leaders_status() -> dict:
    """Return a compact receipt for the newest daily-leaders capture."""
    root = RUNTIME_DIR / "daily_leaders"
    manifests = sorted(root.glob("*/manifest.json"), reverse=True)
    if not manifests:
        return {"status": "not_run", "date": None}
    try:
        manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
        groups = manifest.get("groups", {})
        return {
            "status": manifest.get("status", "unknown"),
            "date": manifest.get("date"),
            "generated_at": manifest.get("generated_at"),
            "post_attempted": manifest.get("post_attempted", False),
            "post_ok": manifest.get("post_ok", False),
            "hitting_stats": groups.get("hitting", {}).get("stat_count", 0),
            "pitching_stats": groups.get("pitching", {}).get("stat_count", 0),
            "hitting_latency_ms": manifest.get("source_receipts", {}).get("hitting", {}).get("latency_ms"),
            "pitching_latency_ms": manifest.get("source_receipts", {}).get("pitching", {}).get("latency_ms"),
            "manifest_path": str(manifests[0].relative_to(BASE_DIR)),
        }
    except Exception as exc:
        return {"status": "invalid_manifest", "error": str(exc)}


def build_status_html() -> str:
    # Coordinator status
    coord_ok  = coordinator_proc is not None and coordinator_proc.poll() is None
    coord_cls = "ok" if coord_ok else "err"
    coord_txt = coord_status()

    # Supabase status
    sb_status = "not available"
    sb_cls = "err"
    if _supabase_client and _supabase_client.connected:
        sb_status = "connected"
        sb_cls = "ok"
    elif os.getenv("SUPABASE_KEY"):
        sb_status = "key set, not connected"
        sb_cls = "warn"

    # ML stats
    ml_rows = ""
    for name in ["lineup", "umpire", "pitcher"]:
        d     = read_learn(name)
        stats = d.get("stats", {}).get("global", {})
        n     = stats.get("n", 0)
        med   = stats.get("median", 0)
        disc  = len(d.get("discoveries_all", []))
        source = "supabase" if (_supabase_client and _supabase_client.connected and n > 0) else ("local" if n > 0 else "none")
        ml_rows += (
            f"<tr><td>{name}</td>"
            f"<td>{disc}</td>"
            f"<td>{med:.2f}h</td>"
            f"<td>{n}</td>"
            f"<td class='{'ok' if source == 'supabase' else 'warn' if source == 'local' else 'err'}'>{source}</td></tr>"
        )

    # Recent log
    log_tail = last_log_lines(25)

    # Secrets check
    secrets = {
        "SUPABASE_KEY":                         bool(os.getenv("SUPABASE_KEY")),
        "SUPABASE_URL":                         bool(os.getenv("SUPABASE_URL", "https://kiujpszjsszqzinyxkoi.supabase.co")),
        "DISCORD_WEBHOOK_MLB_STARTING_LINEUPS": bool(os.getenv("DISCORD_WEBHOOK_MLB_STARTING_LINEUPS")),
        "DISCORD_WEBHOOK_MLB_PROBABLE_PITCHERS": bool(os.getenv("DISCORD_WEBHOOK_MLB_PROBABLE_PITCHERS")),
        "DISCORD_WEBHOOK_MLB_UMPIRES":          bool(os.getenv("DISCORD_WEBHOOK_MLB_UMPIRES")),
        "DISCORD_WEBHOOK_MLB_SCHEDULE":         bool(os.getenv("DISCORD_WEBHOOK_MLB_SCHEDULE")),
        "DISCORD_WEBHOOK_MLB_MONEYLINE":        bool(os.getenv("DISCORD_WEBHOOK_MLB_MONEYLINE")),
        "DISCORD_WEBHOOK_MLB_SPREADS":          bool(os.getenv("DISCORD_WEBHOOK_MLB_SPREADS")),
        "DISCORD_WEBHOOK_MLB_TOTALS":           bool(os.getenv("DISCORD_WEBHOOK_MLB_TOTALS")),
        "DISCORD_WEBHOOK_MLB_DAILY_LEADERS":    bool(os.getenv("DISCORD_WEBHOOK_MLB_DAILY_LEADERS")),
    }
    api_keys = sum(1 for i in (1, 2, 3, 4, 5, 6, 8, 9, 10) if os.getenv(f"ODDS_API_KEY_{i}"))
    secret_rows = "".join(
        f"<tr><td>{k}</td><td class='{'ok' if v else 'err'}'>{'✓ set' if v else '✗ missing'}</td></tr>"
        for k, v in secrets.items()
    )
    secret_rows += f"<tr><td>ODDS_API_KEY_1 … 9</td><td class='{'ok' if api_keys==9 else 'warn'}'>{api_keys}/9 set</td></tr>"

    # API key rotation status
    api_keys_html = _api_keys_html()
    leader_status = _daily_leaders_status()
    leader_cls = "ok" if leader_status.get("status") in ("pass", "no_data") else "warn"
    leader_text = (
        f"{leader_status.get('date') or 'not run'} • "
        f"{leader_status.get('hitting_stats', 0)}H/{leader_status.get('pitching_stats', 0)}P"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta http-equiv="refresh" content="30">
<title>MLB Monitor Suite — Status</title>
<style>{STATUS_CSS}</style></head>
<body>
<h1>⚾ MLB Monitor Suite</h1>

<div class="grid">
  <div class="card">
    <div class="label">Uptime</div>
    <div class="value ok">{uptime_str()}</div>
  </div>
  <div class="card">
    <div class="label">Coordinator</div>
    <div class="value {coord_cls}">{coord_txt}</div>
  </div>
  <div class="card">
    <div class="label">Auto-restarts</div>
    <div class="value">{restart_count - 1}</div>
  </div>
  <div class="card">
    <div class="label">Supabase</div>
    <div class="value {sb_cls}">{sb_status}</div>
  </div>
  <div class="card">
    <div class="label">Server time (UTC)</div>
    <div class="value">{dt.datetime.utcnow().strftime('%H:%M:%S')}</div>
  </div>
  <div class="card">
    <div class="label">Daily leaders</div>
    <div class="value {leader_cls}">{leader_text}</div>
  </div>
</div>

<h2>API Key Rotation</h2>
<div class="card">
{api_keys_html}
</div>

<h2>ML Adaptive Polling</h2>
<div class="card">
<table>
<tr><th>Monitor</th><th>Discoveries</th><th>Median hours before game</th><th>Stats samples</th><th>Source</th></tr>
{ml_rows}
</table>
</div>

<h2>Secrets / Environment</h2>
<div class="card">
<table>
<tr><th>Variable</th><th>Status</th></tr>
{secret_rows}
</table>
</div>

<h2>Coordinator Log (last 25 lines)</h2>
<div class="card"><pre>{log_tail}</pre></div>

<h2>Log History</h2>
<div class="card">
{_log_history_html()}
</div>

<p class="label">Auto-refreshes every 30s</p>
</body></html>"""


class StatusHandler(BaseHTTPRequestHandler):
    def _json_response(self, data):
        """Send a JSON response with CORS headers."""
        body = json.dumps(data).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/keys":
            self._json_response(_api_keys_json())
            return

        if self.path == "/api/health":
            if _HAS_EVENT_LOGGER:
                self._json_response(get_system_health())
            else:
                self._json_response({"error": "event_logger not available"})
            return

        if self.path == "/api/daily-leaders":
            self._json_response(_daily_leaders_status())
            return

        if self.path.startswith("/api/events"):
            if _HAS_EVENT_LOGGER:
                from urllib.parse import urlparse, parse_qs
                parsed = urlparse(self.path)
                params = parse_qs(parsed.query)
                limit = int(params.get("limit", ["50"])[0])
                event_type = params.get("type", [None])[0]
                source = params.get("source", [None])[0]
                events = read_recent_events(
                    limit=limit, event_type=event_type, source=source
                )
                self._json_response({"events": events, "count": len(events)})
            else:
                self._json_response({"error": "event_logger not available", "events": []})
            return

        if self.path == "/api/ml-stats":
            global _supabase_client
            if _supabase_client and hasattr(_supabase_client, 'get_ml_summary'):
                try:
                    summary = _supabase_client.get_ml_summary()
                    self._json_response({
                        "ml_stats": summary,
                        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "status": "ok",
                    })
                except Exception as e:
                    self._json_response({"error": str(e), "ml_stats": {}})
            elif _HAS_SUPABASE:
                try:
                    client = SupabaseClient()
                    summary = client.get_ml_summary()
                    self._json_response({
                        "ml_stats": summary,
                        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "status": "ok",
                    })
                except Exception as e:
                    self._json_response({"error": str(e), "ml_stats": {}})
            else:
                self._json_response({"error": "Supabase client not available", "ml_stats": {}})
            return

        if self.path == "/api/odds" or self.path.startswith("/api/odds?"):
            # Parse query params
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            game_id = params.get("game_id", [None])[0]
            if game_id:
                self._json_response(_odds_game_detail(game_id))
            else:
                self._json_response(_odds_summary())
            return

        if self.path.startswith("/api/posts"):
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            limit = int(params.get("limit", ["50"])[0])
            source = params.get("source", [None])[0]
            channel = params.get("channel", [None])[0]
            post_type = params.get("type", [None])[0]
            try:
                from scripts.discord_post_logger import read_posts
                posts = read_posts(limit=limit, source=source,
                                   channel=channel, post_type=post_type)
                self._json_response({"posts": posts, "count": len(posts)})
            except Exception as e:
                self._json_response({"error": str(e), "posts": []})
            return

        if self.path.startswith("/api/images/"):
            # Serve saved images from data/images/
            import re as _re
            rel_path = self.path.replace("/api/images/", "", 1)
            # Sanitize: only allow alphanumeric, underscore, hyphen, dot, slash
            if not _re.match(r'^[a-zA-Z0-9_\-./]+$', rel_path) or '..' in rel_path:
                self.send_response(400)
                self.end_headers()
                return
            from pathlib import Path as _P
            base = _P(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
            img_path = base / "data" / "images" / rel_path
            if img_path.exists() and img_path.suffix in ('.png', '.jpg', '.jpeg'):
                body = img_path.read_bytes()
                ct = "image/png" if img_path.suffix == ".png" else "image/jpeg"
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "public, max-age=3600")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(b'{"error":"image not found"}')
            return

        if self.path == "/api/images" or self.path.startswith("/api/images?"):
            # List saved images
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            source = params.get("source", [None])[0]
            limit = int(params.get("limit", ["50"])[0])
            try:
                from scripts.discord_post_logger import list_images
                images = list_images(source=source, limit=limit)
                self._json_response({"images": images, "count": len(images)})
            except Exception as e:
                self._json_response({"error": str(e), "images": []})
            return

        body = build_status_html().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass  # Suppress default access logging


def run_http_server():
    server = HTTPServer(("0.0.0.0", 7860), StatusHandler)
    log("✓ Status server on http://0.0.0.0:7860")
    server.serve_forever()

# ─────────────────────────────────────────────────────────────────────────────
# Signal handling
# ─────────────────────────────────────────────────────────────────────────────

def handle_signal(signum, frame):
    log(f"Received signal {signum}, shutting down …")
    if _HAS_EVENT_LOGGER:
        log_shutdown("launcher", reason=f"Signal {signum}")
        send_discord_system_alert(
            "🛑 MLB Monitor Suite Shutting Down",
            f"Launcher received signal {signum}.",
            color=COLOR_SHUTDOWN,
        )
    shutdown_flag.set()
    if coordinator_proc and coordinator_proc.poll() is None:
        coordinator_proc.terminate()
    sys.exit(0)

signal.signal(signal.SIGINT,  handle_signal)
signal.signal(signal.SIGTERM, handle_signal)

# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def seed_api_state():
    """Build api_state.json from ODDS_API_KEY_1..9 env vars.
    This replaces the GHA workflow seeder that built the file in CI.
    Called once at launcher startup before coordinator is spawned.
    """
    keys = []
    for i in (1, 2, 3, 4, 5, 6, 8, 9, 10):
        k = os.getenv(f"ODDS_API_KEY_{i}")
        if k:
            keys.append({
                "id": f"key_{i}",
                "key": k,
                "active": True,
                "credits_remaining": 500,
                "total_used": 0
            })
    if not keys:
        log("⚠ No ODDS_API_KEY_* env vars found — odds monitor will fail")
        return
    import json as _json
    import datetime as _dt
    state = {
        "keys": keys,
        "last_updated": _dt.datetime.utcnow().isoformat()
    }
    dest = RUNTIME_DIR / "api_state.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(_json.dumps(state, indent=2), encoding="utf-8")
    log(f"✓ api_state.json seeded with {len(keys)} keys → {dest}")


def main():
    global _supabase_client

    log("=" * 60)
    log("MLB Monitor Suite — Hugging Face Spaces Launcher")
    log(f"Event Logger: {'ENABLED' if _HAS_EVENT_LOGGER else 'DISABLED'}")
    log("=" * 60)

    if _HAS_EVENT_LOGGER:
        log_startup("launcher", details={
            "has_supabase": _HAS_SUPABASE,
            "has_event_logger": True,
        })
        send_discord_system_alert(
            "🟢 MLB Monitor Suite Starting",
            "Launcher initializing on HuggingFace Spaces.",
            color=COLOR_STARTUP,
        )

    # Set up directory tree
    setup_dirs()
    log(f"✓ Base dir: {BASE_DIR}")
    log(f"✓ Runtime dir: {RUNTIME_DIR}")
    log(f"✓ Logs dir: {LOGS_DIR}")

    # Validate secrets
    missing_webhooks = [
        k for k in [
            "DISCORD_WEBHOOK_MLB_STARTING_LINEUPS",
            "DISCORD_WEBHOOK_MLB_PROBABLE_PITCHERS",
            "DISCORD_WEBHOOK_MLB_UMPIRES",
            "DISCORD_WEBHOOK_MLB_SCHEDULE",
        ]
        if not os.getenv(k)
    ]
    if missing_webhooks:
        log(f"⚠ Missing Discord webhooks: {', '.join(missing_webhooks)}")
    else:
        log("✓ All Discord webhooks present")

    # Check Supabase
    if _HAS_SUPABASE:
        _supabase_client = SupabaseClient()
        if _supabase_client.connected:
            if _supabase_client.test_connection():
                log("✓ Supabase connected — dashboard will show ML stats from DB")
            else:
                log("⚠ Supabase connection test failed — ML stats from local JSON only")
                _supabase_client = None
        else:
            log("⚠ SUPABASE_KEY not set — ML stats from local JSON only")
            _supabase_client = None
    else:
        log("⚠ supabase_client.py not found — ML stats from local JSON only")

    api_key_count = sum(1 for i in (1, 2, 3, 4, 5, 6, 8, 9, 10) if os.getenv(f"ODDS_API_KEY_{i}"))
    log(f"✓ Odds API keys loaded: {api_key_count}/9")

    # Seed api_state.json from env vars (replaces GHA workflow seeder)
    seed_api_state()

    # Start coordinator
    if not start_coordinator():
        log("✗ Coordinator failed to start — status server still running")

    # Start watchdog thread
    watchdog = threading.Thread(target=coordinator_watchdog, daemon=True)
    watchdog.start()
    log("✓ Watchdog thread started")

    # Start log-tail thread (pipes monitor logs to HF container stdout)
    tailer = threading.Thread(target=tail_logs, daemon=True)
    tailer.start()
    log("✓ Log tailer started")

    # Start keepalive ping thread (prevents HF from putting Space to sleep)
    pinger = threading.Thread(target=keepalive_ping, daemon=True)
    pinger.start()
    log("✓ Keepalive ping thread started (every 15 min)")

    # Start HTTP server (blocks main thread)
    run_http_server()


if __name__ == "__main__":
    main()
