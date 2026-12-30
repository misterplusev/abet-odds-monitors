#!/usr/bin/env python3
"""
MLB Monitor Coordinator v004
Manages all monitor subprocesses with auto-restart, structured logging,
Discord alerting, and persistent restart state tracking.

Monitors launched:
  1. mlb_schedule_monitor_v003.py  → #mlb-schedule (+ schedule graphic)
  2. mlb_lineup_monitor_v003.py   → #starting-lineups
  3. mlb_pitcher_monitor_v003.py  → #probable-pitchers
  4. mlb_umpire_monitor_v003.py   → #umpires
  5. mlb_unified_odds_monitor.py  → #mlb-moneylines, #mlb-spreads, #mlb-totals
  6. mlb_daily_leaders_monitor_v1.py → daily hitting/pitching leader graphics

Changes in v004 (2026-03-14):
  - Added structured event logging via event_logger.py
  - Added Discord system alerts for crashes, restarts, and abandonment
  - Added try/except around main polling loop
  - Added persistent restart state (survives coordinator restarts)
  - Added periodic heartbeat logging
  - Added exponential backoff for rapid crash-loops
"""

import os
import sys
import time
import signal
import subprocess
import datetime as dt
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

# Import structured event logger
try:
    from event_logger import (
        log_event, log_crash, log_restart, log_abandon,
        log_startup, log_shutdown, log_error, log_watchdog_action,
        EventType, send_discord_system_alert, COLOR_STARTUP, COLOR_SHUTDOWN,
        increment_restart_count, load_restart_state,
    )
    HAS_EVENT_LOGGER = True
except ImportError as e:
    print(f"[COORDINATOR] ⚠ event_logger not available: {e}", flush=True)
    HAS_EVENT_LOGGER = False

MONITORS = [
    "mlb_schedule_monitor_v003.py",
    "mlb_lineup_monitor_v003.py",
    "mlb_pitcher_monitor_v003.py",
    "mlb_umpire_monitor_v003.py",
    "mlb_unified_odds_monitor.py",
    "nba_unified_odds_monitor.py",
    "nhl_unified_odds_monitor.py",
    "nfl_unified_odds_monitor.py",
    "mlb_daily_leaders_monitor_v2.py",
    "mlb_leaders_monitor_v1.py",
    # 2026-11-12: NFL season-leader graphics (posters -> data/images + Discord).
    # Weekly cadence, daemon mode, 5 min start delay.
    "nfl_leaders_monitor_20261102_v1_0_0.py",
]

# Monitor display names for logging/alerting
MONITOR_NAMES = {
    "mlb_schedule_monitor_v003.py": "Schedule Monitor",
    "mlb_lineup_monitor_v003.py": "Lineup Monitor",
    "mlb_pitcher_monitor_v003.py": "Pitcher Monitor",
    "mlb_umpire_monitor_v003.py": "Umpire Monitor",
    "mlb_unified_odds_monitor.py": "Odds Monitor (MLB)",
    "nba_unified_odds_monitor.py": "Odds Monitor (NBA)",
    "nhl_unified_odds_monitor.py": "Odds Monitor (NHL)",
    "nfl_unified_odds_monitor.py": "Odds Monitor (NFL)",
    "mlb_daily_leaders_monitor_v2.py": "Daily Leaders Monitor",
    "mlb_leaders_monitor_v1.py": "Season Leaders Monitor",
    "nfl_leaders_monitor_20261102_v1_0_0.py": "NFL Leaders Monitor",
}

processes = {}
running = True
MAX_RESTARTS = 10
POLL_INTERVAL = 30          # seconds between health checks
HEARTBEAT_INTERVAL = 1800   # 30 min heartbeat log
BASE_RESTART_DELAY = 5      # base delay before restart (seconds)
MAX_RESTART_DELAY = 120     # max delay with exponential backoff


def _ts():
    """Current UTC timestamp string."""
    return dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _log(msg: str, level: str = "INFO"):
    """Structured console log with timestamp."""
    print(f"[{_ts()}] [COORDINATOR] [{level}] {msg}", flush=True)


def signal_handler(sig, frame):
    global running
    _log(f"Shutdown signal received (sig={sig})", "WARN")
    running = False

    if HAS_EVENT_LOGGER:
        log_shutdown("coordinator", reason=f"Signal {sig}")
        send_discord_system_alert(
            "🛑 Coordinator Shutting Down",
            f"Received signal {sig}. Stopping all monitors.",
            color=COLOR_SHUTDOWN,
        )

    for name, proc in processes.items():
        if proc and proc.poll() is None:
            _log(f"Stopping {MONITOR_NAMES.get(name, name)}...", "INFO")
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _log(f"Force-killing {name} (didn't stop in 10s)", "WARN")
                proc.kill()
    sys.exit(0)


signal.signal(signal.SIGTERM, signal_handler)
signal.signal(signal.SIGINT, signal_handler)


def start_monitor(name: str):
    """Start a monitor subprocess. Returns Popen object or None."""
    script_path = SCRIPT_DIR / name
    display_name = MONITOR_NAMES.get(name, name)

    if not script_path.exists():
        _log(f"✗ {display_name} not found at {script_path}", "ERROR")
        if HAS_EVENT_LOGGER:
            log_error("coordinator", f"{display_name} script not found: {script_path}")
        return None

    _log(f"Starting {display_name}...", "INFO")
    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", str(script_path)],
            cwd=str(SCRIPT_DIR.parent),
            env={**os.environ, "PYTHONPATH": str(SCRIPT_DIR)},
        )
        _log(f"✓ {display_name} started (PID {proc.pid})", "INFO")

        if HAS_EVENT_LOGGER:
            log_event(
                EventType.STARTUP, "coordinator",
                f"Started {display_name} (PID {proc.pid})",
                details={"monitor": name, "pid": proc.pid},
            )

        return proc
    except Exception as e:
        _log(f"✗ Failed to start {display_name}: {e}", "ERROR")
        if HAS_EVENT_LOGGER:
            log_error("coordinator", f"Failed to start {display_name}: {e}",
                      notify_discord=True)
        return None


def get_restart_delay(restart_count: int) -> int:
    """Calculate restart delay with exponential backoff."""
    # 5s, 10s, 20s, 40s, 80s, 120s (capped)
    delay = min(BASE_RESTART_DELAY * (2 ** (restart_count - 1)), MAX_RESTART_DELAY)
    return delay


def main():
    _log("═" * 55)
    _log("  MLB Monitor Coordinator v004")
    _log(f"  Launching {len(MONITORS)} monitors")
    _log(f"  Structured logging: {'ENABLED' if HAS_EVENT_LOGGER else 'DISABLED'}")
    _log("═" * 55)

    if HAS_EVENT_LOGGER:
        startup_id = log_startup("coordinator", details={
            "version": "004",
            "monitors": MONITORS,
            "max_restarts": MAX_RESTARTS,
            "poll_interval": POLL_INTERVAL,
        })
        send_discord_system_alert(
            "🟢 Coordinator Started",
            f"Launching {len(MONITORS)} monitors with crash detection and auto-restart.",
            color=COLOR_STARTUP,
            fields=[
                {"name": "Max Restarts", "value": str(MAX_RESTARTS), "inline": True},
                {"name": "Poll Interval", "value": f"{POLL_INTERVAL}s", "inline": True},
                {"name": "Backoff", "value": f"{BASE_RESTART_DELAY}s → {MAX_RESTART_DELAY}s", "inline": True},
            ],
            event_id=startup_id,
        )

    # Load persistent restart state
    if HAS_EVENT_LOGGER:
        state = load_restart_state()
        restart_counts = {name: state.get("monitors", {}).get(name, 0) for name in MONITORS}
        _log(f"Loaded restart state: {restart_counts}")
    else:
        restart_counts = {name: 0 for name in MONITORS}

    # Track abandoned monitors
    abandoned = set()

    # Track last restart time for backoff calculations
    last_restart_time = {name: 0.0 for name in MONITORS}

    # Stagger launches to avoid API bursts
    for name in MONITORS:
        processes[name] = start_monitor(name)
        time.sleep(3)

    _log("All monitors launched. Watching for crashes...")
    last_heartbeat = time.time()

    try:
        while running:
            time.sleep(POLL_INTERVAL)

            for name in MONITORS:
                # Skip abandoned monitors
                if name in abandoned:
                    continue

                proc = processes.get(name)
                if proc is None:
                    continue

                display_name = MONITOR_NAMES.get(name, name)

                if proc.poll() is not None:
                    exit_code = proc.returncode
                    restart_counts[name] += 1
                    count = restart_counts[name]

                    # Persist restart count
                    if HAS_EVENT_LOGGER:
                        increment_restart_count(name)

                    # Log the crash
                    _log(f"⚠ {display_name} exited (code={exit_code}). "
                         f"Restart {count} of {MAX_RESTARTS}", "ERROR")

                    if HAS_EVENT_LOGGER:
                        log_crash(
                            "coordinator", exit_code,
                            monitor_name=display_name,
                            restart_num=count,
                            max_restarts=MAX_RESTARTS,
                        )

                    # Check restart limit
                    if count > MAX_RESTARTS:
                        _log(f"✗ {display_name} exceeded {MAX_RESTARTS} restarts. ABANDONED.", "CRITICAL")
                        abandoned.add(name)

                        if HAS_EVENT_LOGGER:
                            log_abandon("coordinator", display_name, MAX_RESTARTS)
                        continue

                    # Exponential backoff
                    delay = get_restart_delay(count)
                    _log(f"Restarting {display_name} in {delay}s (backoff)...", "WARN")
                    time.sleep(delay)

                    if not running:
                        break

                    # Restart
                    processes[name] = start_monitor(name)
                    new_pid = processes[name].pid if processes[name] else 0
                    last_restart_time[name] = time.time()

                    if HAS_EVENT_LOGGER:
                        log_restart(
                            "coordinator", display_name,
                            restart_num=count,
                            max_restarts=MAX_RESTARTS,
                            pid=new_pid,
                        )

            # Periodic heartbeat
            now = time.time()
            if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                last_heartbeat = now
                alive = sum(1 for n in MONITORS
                            if n not in abandoned
                            and processes.get(n)
                            and processes[n].poll() is None)
                total = len(MONITORS)
                status_parts = []
                for n in MONITORS:
                    dn = MONITOR_NAMES.get(n, n)
                    if n in abandoned:
                        status_parts.append(f"  ❌ {dn}: ABANDONED")
                    elif processes.get(n) and processes[n].poll() is None:
                        status_parts.append(f"  ✅ {dn}: running (PID {processes[n].pid})")
                    else:
                        status_parts.append(f"  ⚠ {dn}: not running")

                _log(f"═══ HEARTBEAT: {alive} of {total} monitors alive ═══")
                for s in status_parts:
                    _log(s)

                if HAS_EVENT_LOGGER:
                    log_event(
                        EventType.HEARTBEAT, "coordinator",
                        f"Heartbeat: {alive} of {total} monitors alive, "
                        f"{len(abandoned)} abandoned",
                        details={
                            "alive": alive,
                            "total": total,
                            "abandoned": list(abandoned),
                            "restart_counts": restart_counts,
                        },
                    )

    except KeyboardInterrupt:
        _log("Keyboard interrupt received", "WARN")
        if HAS_EVENT_LOGGER:
            log_shutdown("coordinator", reason="KeyboardInterrupt")
    except Exception as e:
        _log(f"FATAL: Main loop exception: {e}", "CRITICAL")
        import traceback
        traceback.print_exc()

        if HAS_EVENT_LOGGER:
            log_error(
                "coordinator",
                f"Fatal main loop exception: {str(e)[:300]}",
                recoverable=False,
                notify_discord=True,
            )

        # Still try to clean up
        for name, proc in processes.items():
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass

        raise  # Let the launcher watchdog handle the restart
    finally:
        _log("Coordinator exiting")
        if HAS_EVENT_LOGGER:
            log_shutdown("coordinator", reason="Process exit")


if __name__ == "__main__":
    main()
