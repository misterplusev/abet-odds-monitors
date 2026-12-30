#!/usr/bin/env python3
"""
event_logger.py — Structured Event Logger for MLB Monitor Suite

Provides centralized, structured logging with:
  - UUID4 event IDs for tracing
  - ISO 8601 timestamps
  - Typed events (CRASH, RESTART, ERROR, STARTUP, SHUTDOWN, HEARTBEAT, ALERT)
  - JSON event log file for dashboard consumption
  - Discord alerting for critical/system events
  - Designed for import by coordinator, launcher, and monitors

Created: 2026-03-14
"""

import re
import os
import sys
import json
import time
import uuid
import datetime as dt
import urllib.request
import ssl
import threading
from pathlib import Path
from typing import Optional, Dict, Any

# ═══════════════════════════════════════════════════════════════════
#  CONFIGURATION
# ═══════════════════════════════════════════════════════════════════

BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
LOGS_DIR = BASE_DIR / "data" / "logs"
EVENTS_LOG = LOGS_DIR / "events.jsonl"          # Structured event log (JSON lines)
RESTART_STATE = LOGS_DIR / "restart_state.json"  # Persistent restart counters

# Discord webhook for system-level alerts (coordinator/launcher/watchdog).
# Secrets are injected through environment settings and never committed.
DISCORD_WEBHOOK_SYSTEM = (
    os.environ.get("DISCORD_WEBHOOK_MLB_SYSTEM")
    or os.environ.get("DISCORD_WEBHOOK_MLB_SCHEDULE", "")
)

# SSL context (needed for HF proxy environment)
_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

# Thread lock for file writes
_write_lock = threading.Lock()

# Discord embed colors
COLOR_CRASH   = 0xFF0000   # Red — process crash
COLOR_RESTART = 0xFF9900   # Orange — process restart
COLOR_ABANDON = 0x8B0000   # Dark red — max restarts exceeded
COLOR_STARTUP = 0x3FB950   # Green — process started
COLOR_SHUTDOWN = 0xD29922  # Yellow — clean shutdown
COLOR_ERROR   = 0xFF0000   # Red — runtime error
COLOR_WARN    = 0xFFD700   # Gold — warning
COLOR_INFO    = 0x58A6FF   # Blue — informational
COLOR_SYSTEM  = 0x9B59B6   # Purple — system-level event


# ═══════════════════════════════════════════════════════════════════
#  EVENT TYPES
# ═══════════════════════════════════════════════════════════════════

class EventType:
    """Standardized event type constants."""
    CRASH       = "CRASH"         # Process died unexpectedly
    RESTART     = "RESTART"       # Process being restarted
    ERROR       = "ERROR"         # Runtime error (recovered)
    STARTUP     = "STARTUP"       # Process started
    SHUTDOWN    = "SHUTDOWN"      # Clean shutdown
    HEARTBEAT   = "HEARTBEAT"     # Periodic health check
    ALERT       = "ALERT"         # System alert
    ABANDON     = "ABANDON"       # Max restarts exceeded
    WATCHDOG    = "WATCHDOG"      # Watchdog action
    CONFIG      = "CONFIG"        # Configuration event


# ═══════════════════════════════════════════════════════════════════
#  CORE EVENT LOGGING
# ═══════════════════════════════════════════════════════════════════

def generate_event_id() -> str:
    """Generate a short, unique event ID (first 8 chars of UUID4)."""
    return uuid.uuid4().hex[:8]


# --- credential redaction ----------------------------------------------------
# 2026-08-19: a monitor logged an SSLError whose text carried the full Discord
# webhook URL, and /api/events is served publicly through abet-mlb-proxy. Any
# exception string can contain a credential, so scrubbing happens HERE - at the
# single write point - rather than at each of the dozens of call sites.
_SECRET_PATTERNS = [
    # Match the PATH alone, not host+path. requests raises
    #   "HTTPSConnectionPool(host='discord.com', port=443) ... url: /api/webhooks/<id>/<token>"
    # so the host is NOT adjacent to the path and a host-anchored pattern misses
    # the exact string that leaked. This form catches both shapes.
    (re.compile(r"(/api/webhooks/\d+/)[\w-]+"), r"\1<redacted>"),
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}"), "<redacted-hf-token>"),
    (re.compile(r"\bsk-or-v1-[A-Za-z0-9]{20,}"), "<redacted-openrouter-key>"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "<redacted-github-token>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.?[A-Za-z0-9_-]*"),
     "<redacted-jwt>"),
    (re.compile(r"([?&](?:api[_-]?key|apikey|token|key)=)[^&\s]+", re.I),
     r"\1<redacted>"),
    (re.compile(r"(://[^/\s:@]+:)[^@\s]+(@)"), r"\1<redacted>\2"),
]


def _redact(value):
    """Scrub credential-shaped substrings from any str/dict/list, recursively."""
    if isinstance(value, str):
        out = value
        for pat, repl in _SECRET_PATTERNS:
            out = pat.sub(repl, out)
        return out
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_redact(v) for v in value)
    return value


def log_event(
    event_type: str,
    source: str,
    message: str,
    details: Optional[Dict[str, Any]] = None,
    event_id: Optional[str] = None,
    severity: str = "INFO",
) -> str:
    """
    Write a structured event to the JSON lines log file.

    Args:
        event_type: One of EventType constants
        source: Component name (e.g., "coordinator", "launcher", "pitcher_monitor")
        message: Human-readable event description
        details: Optional dict with additional structured data
        event_id: Optional pre-generated event ID (auto-generated if None)
        severity: INFO, WARN, ERROR, CRITICAL

    Returns:
        The event_id for correlation
    """
    if event_id is None:
        event_id = generate_event_id()

    # redact BEFORE the event is built, so nothing unscrubbed can be written
    message = _redact(message)
    details = _redact(details) if details else details

    event = {
        "event_id": event_id,
        "timestamp": dt.datetime.utcnow().isoformat() + "Z",
        "type": event_type,
        "source": source,
        "severity": severity,
        "message": message,
    }

    if details:
        event["details"] = details

    # Console output with structured format
    ts = dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    level_colors = {
        "INFO": "\033[96m",      # Cyan
        "WARN": "\033[93m",      # Yellow
        "ERROR": "\033[91m",     # Red
        "CRITICAL": "\033[91m",  # Red
    }
    color = level_colors.get(severity, "\033[0m")
    reset = "\033[0m"
    print(
        f"{color}[{ts}] [{event_id}] [{source}] [{event_type}] {message}{reset}",
        flush=True,
    )

    # Write to JSONL file
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    with _write_lock:
        try:
            with open(EVENTS_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(event) + "\n")
        except Exception as e:
            print(f"[EVENT_LOGGER] Failed to write event: {e}", flush=True)

        # Mirror to durable storage. EVENTS_LOG lives on the ephemeral Space
        # filesystem, so every deploy destroys it — which is exactly when the
        # log matters most, because that is when you need to know whether the
        # thing you just shipped worked. Buffered and flushed in batches so a
        # busy monitor does not produce one commit per event.
        try:
            _durable_buffer.append(event)
            _maybe_flush_durable()
        except Exception as e:
            print(f"[EVENT_LOGGER] durable mirror failed: {e}", flush=True)

    return event_id


# ── durable mirror ───────────────────────────────────────────────────────────
_durable_buffer: list = []
_durable_last_flush = [0.0]
DURABLE_FLUSH_EVENTS = int(os.environ.get("ABET_EVENT_FLUSH_N", "25"))
DURABLE_FLUSH_SEC = int(os.environ.get("ABET_EVENT_FLUSH_SEC", "300"))


def _maybe_flush_durable(force: bool = False) -> bool:
    """Append buffered events to the durable store on a size/time trigger."""
    import time as _t
    if not _durable_buffer:
        return False
    due = (len(_durable_buffer) >= DURABLE_FLUSH_EVENTS
           or (_t.monotonic() - _durable_last_flush[0]) >= DURABLE_FLUSH_SEC)
    if not (force or due):
        return False
    try:
        if str(Path(__file__).parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).parent))
        import durable_state
    except Exception:
        return False
    if not durable_state.enabled():
        return False
    name = f"events_{dt.datetime.utcnow().strftime('%Y%m%d')}.json"
    existing = durable_state.load_json(name, [])
    if not isinstance(existing, list):
        existing = []
    existing.extend(_durable_buffer)
    # Bound the file: a day of events is plenty for post-mortem work.
    if len(existing) > 5000:
        existing = existing[-5000:]
    ok = durable_state.save_json(name, existing, force=True)
    if ok:
        _durable_buffer.clear()
        _durable_last_flush[0] = _t.monotonic()
    return ok


def flush_durable_events() -> bool:
    """Force-flush buffered events. Call before a planned shutdown."""
    return _maybe_flush_durable(force=True)


# ═══════════════════════════════════════════════════════════════════
#  DISCORD SYSTEM ALERTS
# ═══════════════════════════════════════════════════════════════════

def send_discord_system_alert(
    title: str,
    description: str,
    color: int = COLOR_SYSTEM,
    fields: Optional[list] = None,
    footer: Optional[str] = None,
    event_id: Optional[str] = None,
) -> bool:
    """
    Send a Discord embed for system-level events.
    Uses DISCORD_WEBHOOK_MLB_SYSTEM or falls back to DISCORD_WEBHOOK_MLB_SCHEDULE.
    """
    if not DISCORD_WEBHOOK_SYSTEM:
        return False

    embed = {
        "title": title,
        "description": description,
        "color": color,
        "timestamp": dt.datetime.utcnow().isoformat(),
    }

    if fields:
        embed["fields"] = fields

    # Always include event ID in footer for tracing
    footer_parts = []
    if event_id:
        footer_parts.append(f"Event: {event_id}")
    if footer:
        footer_parts.append(footer)
    embed["footer"] = {"text": " | ".join(footer_parts) if footer_parts else "MLB Monitor System"}

    try:
        data = json.dumps({"embeds": [embed]}).encode("utf-8")
        req = urllib.request.Request(
            DISCORD_WEBHOOK_SYSTEM,
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "ABET-Monitor-System/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10, context=_SSL_CTX) as resp:
            return resp.status in (200, 204)
    except Exception as e:
        print(f"[EVENT_LOGGER] Discord alert failed: {e}", flush=True)
        return False


# ═══════════════════════════════════════════════════════════════════
#  PERSISTENT RESTART STATE
# ═══════════════════════════════════════════════════════════════════

def load_restart_state() -> Dict[str, Any]:
    """Load persistent restart counters from disk."""
    try:
        if RESTART_STATE.exists():
            data = json.loads(RESTART_STATE.read_text(encoding="utf-8"))
            # Reset counters if they're from a different day (fresh start each day)
            if data.get("date") != dt.date.today().isoformat():
                return {"date": dt.date.today().isoformat(), "monitors": {}, "coordinator": 0}
            return data
    except Exception as e:
        print(f"[EVENT_LOGGER] Failed to load restart state: {e}", flush=True)
    return {"date": dt.date.today().isoformat(), "monitors": {}, "coordinator": 0}


def save_restart_state(state: Dict[str, Any]):
    """Save persistent restart counters to disk."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    with _write_lock:
        try:
            state["last_updated"] = dt.datetime.utcnow().isoformat() + "Z"
            RESTART_STATE.write_text(
                json.dumps(state, indent=2), encoding="utf-8"
            )
        except Exception as e:
            print(f"[EVENT_LOGGER] Failed to save restart state: {e}", flush=True)


def increment_restart_count(monitor_name: str) -> int:
    """Increment and persist restart count for a monitor. Returns new count."""
    state = load_restart_state()
    monitors = state.get("monitors", {})
    current = monitors.get(monitor_name, 0)
    monitors[monitor_name] = current + 1
    state["monitors"] = monitors
    save_restart_state(state)
    return monitors[monitor_name]


def increment_coordinator_restart() -> int:
    """Increment and persist coordinator restart count. Returns new count."""
    state = load_restart_state()
    state["coordinator"] = state.get("coordinator", 0) + 1
    save_restart_state(state)
    return state["coordinator"]


# ═══════════════════════════════════════════════════════════════════
#  CONVENIENCE FUNCTIONS
# ═══════════════════════════════════════════════════════════════════

def log_crash(source: str, exit_code: int, monitor_name: str = "",
              restart_num: int = 0, max_restarts: int = 0) -> str:
    """Log a process crash with Discord alert."""
    event_id = generate_event_id()

    details = {"exit_code": exit_code}
    if monitor_name:
        details["monitor"] = monitor_name
    if restart_num:
        details["restart_attempt"] = restart_num
        details["max_restarts"] = max_restarts

    log_event(
        EventType.CRASH, source,
        f"Process crashed (exit_code={exit_code})",
        details=details, event_id=event_id, severity="ERROR"
    )

    # Discord alert
    fields = [
        {"name": "Exit Code", "value": str(exit_code), "inline": True},
    ]
    if restart_num:
        fields.append({"name": "Restart", "value": f"{restart_num} of {max_restarts}", "inline": True})
    if monitor_name:
        fields.append({"name": "Monitor", "value": monitor_name, "inline": True})

    send_discord_system_alert(
        f"💥 {source} Crashed",
        f"Process exited unexpectedly with code {exit_code}",
        color=COLOR_CRASH,
        fields=fields,
        footer="Auto-restart in progress" if restart_num <= max_restarts else "MAX RESTARTS EXCEEDED",
        event_id=event_id,
    )

    return event_id


def log_restart(source: str, monitor_name: str, restart_num: int,
                max_restarts: int, pid: int = 0) -> str:
    """Log a process restart."""
    event_id = generate_event_id()

    details = {
        "monitor": monitor_name,
        "restart_attempt": restart_num,
        "max_restarts": max_restarts,
    }
    if pid:
        details["new_pid"] = pid

    log_event(
        EventType.RESTART, source,
        f"Restarted {monitor_name} ({restart_num} of {max_restarts})",
        details=details, event_id=event_id, severity="WARN"
    )

    # Only Discord alert if restart count is concerning (3+)
    if restart_num >= 3:
        send_discord_system_alert(
            f"🔄 {monitor_name} Restarted ({restart_num}x)",
            f"Monitor has been restarted {restart_num} times today",
            color=COLOR_RESTART,
            fields=[
                {"name": "Restart Count", "value": f"{restart_num} of {max_restarts}", "inline": True},
                {"name": "New PID", "value": str(pid) if pid else "N/A", "inline": True},
            ],
            event_id=event_id,
        )

    return event_id


def log_abandon(source: str, monitor_name: str, max_restarts: int) -> str:
    """Log when a monitor exceeds max restarts and is abandoned."""
    event_id = generate_event_id()

    log_event(
        EventType.ABANDON, source,
        f"ABANDONED {monitor_name} after {max_restarts} restarts",
        details={"monitor": monitor_name, "max_restarts": max_restarts},
        event_id=event_id, severity="CRITICAL"
    )

    send_discord_system_alert(
        f"🚨 {monitor_name} ABANDONED",
        f"Monitor exceeded {max_restarts} restart attempts and has been permanently stopped. "
        f"**Manual intervention required.**",
        color=COLOR_ABANDON,
        fields=[
            {"name": "Max Restarts", "value": str(max_restarts), "inline": True},
            {"name": "Action Required", "value": "Investigate and restart manually", "inline": False},
        ],
        event_id=event_id,
    )

    return event_id


def log_startup(source: str, details: Optional[Dict] = None) -> str:
    """Log a process startup."""
    event_id = generate_event_id()
    log_event(
        EventType.STARTUP, source,
        f"{source} started",
        details=details, event_id=event_id, severity="INFO"
    )
    return event_id


def log_shutdown(source: str, reason: str = "clean shutdown") -> str:
    """Log a clean process shutdown."""
    event_id = generate_event_id()
    log_event(
        EventType.SHUTDOWN, source,
        f"{source} shutting down: {reason}",
        event_id=event_id, severity="INFO"
    )
    return event_id


def log_error(source: str, error: str, recoverable: bool = True,
              notify_discord: bool = False) -> str:
    """Log a runtime error."""
    event_id = generate_event_id()
    log_event(
        EventType.ERROR, source,
        f"Error: {_redact(error)[:500]}",
        details={"recoverable": recoverable},
        event_id=event_id,
        severity="ERROR" if recoverable else "CRITICAL"
    )

    if notify_discord:
        send_discord_system_alert(
            f"⚠️ {source} Error",
            f"```{_redact(error)[:300]}```",
            color=COLOR_ERROR,
            footer="Recoverable" if recoverable else "Non-recoverable",
            event_id=event_id,
        )

    return event_id


def log_watchdog_action(source: str, action: str, target: str,
                        details: Optional[Dict] = None) -> str:
    """Log a watchdog-initiated action."""
    event_id = generate_event_id()
    log_event(
        EventType.WATCHDOG, source,
        f"Watchdog: {action} → {target}",
        details=details, event_id=event_id, severity="WARN"
    )
    return event_id


# ═══════════════════════════════════════════════════════════════════
#  EVENT LOG READER (for dashboard consumption)
# ═══════════════════════════════════════════════════════════════════

def read_recent_events(limit: int = 100, event_type: Optional[str] = None,
                       source: Optional[str] = None) -> list:
    """
    Read recent events from the JSONL log.
    Optionally filter by event_type or source.
    Returns newest-first.
    """
    events = []
    try:
        if not EVENTS_LOG.exists():
            return []
        with open(EVENTS_LOG, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                    if event_type and event.get("type") != event_type:
                        continue
                    if source and event.get("source") != source:
                        continue
                    events.append(event)
                except json.JSONDecodeError:
                    continue
    except Exception:
        pass

    # Return newest first, limited
    return events[-limit:][::-1]


def get_system_health() -> Dict[str, Any]:
    """
    Get a system health summary for dashboard display.
    Returns counts of recent events by type and severity.
    """
    now = dt.datetime.utcnow()
    one_hour_ago = (now - dt.timedelta(hours=1)).isoformat() + "Z"
    today = dt.date.today().isoformat()

    all_events = read_recent_events(limit=500)

    # Count events in last hour
    recent = [e for e in all_events if e.get("timestamp", "") >= one_hour_ago]

    # Count by type
    type_counts = {}
    for e in recent:
        t = e.get("type", "UNKNOWN")
        type_counts[t] = type_counts.get(t, 0) + 1

    # Count today's crashes and restarts
    today_events = [e for e in all_events if e.get("timestamp", "").startswith(today)]
    crashes_today = sum(1 for e in today_events if e.get("type") == EventType.CRASH)
    restarts_today = sum(1 for e in today_events if e.get("type") == EventType.RESTART)

    # Restart state
    restart_state = load_restart_state()

    return {
        "timestamp": now.isoformat() + "Z",
        "events_last_hour": len(recent),
        "type_counts_last_hour": type_counts,
        "crashes_today": crashes_today,
        "restarts_today": restarts_today,
        "restart_state": restart_state,
        "last_event": all_events[0] if all_events else None,
    }
