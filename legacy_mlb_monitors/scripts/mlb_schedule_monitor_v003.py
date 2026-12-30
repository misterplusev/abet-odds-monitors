#!/usr/bin/env python3
"""
MLB Schedule Monitor v003
Posts daily schedule once in the morning, then monitors for changes
(postponements, cancellations, time changes, added/removed games).
Stores schedule data to Supabase, logs to file, crash notification.
"""

SCRIPT_VERSION = "003"
SCRIPT_NAME = "MLB Schedule Monitor"

import os
import sys
import json
import time
import datetime as dt
from pathlib import Path
from typing import Optional, Tuple
import urllib.request
import ssl

# Import graphic generator
sys.path.insert(0, str(Path(__file__).parent))
try:
    from mlb_daily import generate_infographic, post_to_discord as post_graphic
    HAS_GRAPHIC = True
except ImportError as e:
    print(f"[WARN] mlb_daily import failed: {e}", flush=True)
    HAS_GRAPHIC = False

# ═══════════════════════════════════════════════════════════════════
#  CONFIGURATION
# ═══════════════════════════════════════════════════════════════════

BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
RUNTIME_DIR = BASE_DIR / "data" / "runtime" / "mlb"
LOG_DIR = BASE_DIR / "data" / "logs"

# Discord webhook (from environment)
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_MLB_SCHEDULE", "")

RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

MORNING_POST_HOUR_ET = 8     # Post full schedule at 8 AM ET
CHECK_INTERVAL = 300          # Check for changes every 5 minutes
CONSOLE_HEARTBEAT_SEC = 3600
SNAPSHOT_PATH = RUNTIME_DIR / "schedule_snapshot.json"

COLOR_SCHEDULE = 0x1E90FF     # Blue — daily schedule
COLOR_CHANGE = 0xFF9900       # Orange — schedule change
COLOR_CANCEL = 0xFF0000       # Red — cancellation/postponement
COLOR_INFO = 0x9B59B6         # Purple — info/startup
COLOR_ERROR = 0xFF0000        # Red — errors

# SSL context for HF proxy
_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

# Supabase (optional — graceful fallback if unavailable)
HAS_SUPABASE = False
_db = None
try:
    from supabase_client import SupabaseClient
    _db = SupabaseClient()
    if _db.connected:
        HAS_SUPABASE = True
except Exception:
    pass


# ═══════════════════════════════════════════════════════════════════
#  LOGGING
# ═══════════════════════════════════════════════════════════════════

class C:
    RESET = "\033[0m"
    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    CYAN = "\033[96m"
    GRAY = "\033[90m"
    HEADER = "\033[95m"

SYM = {"ok": "✓", "err": "✗", "warn": "⚠", "info": "ℹ"}


def _log_to_file(msg: str):
    """Append to daily log file."""
    try:
        ts = dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        log_file = LOG_DIR / "schedule_monitor.log"
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def log_info(msg):
    ts = dt.datetime.utcnow().strftime("%H:%M:%S")
    print(f"{C.CYAN}{SYM['info']} [{ts}] {msg}{C.RESET}", flush=True)
    _log_to_file(f"INFO  {msg}")

def log_ok(msg):
    ts = dt.datetime.utcnow().strftime("%H:%M:%S")
    print(f"{C.GREEN}{SYM['ok']} [{ts}] {msg}{C.RESET}", flush=True)
    _log_to_file(f"OK    {msg}")

def log_err(msg, e=None):
    ts = dt.datetime.utcnow().strftime("%H:%M:%S")
    print(f"{C.RED}{SYM['err']} [{ts}] {msg}{C.RESET}", flush=True)
    if e:
        print(f"{C.RED}  {e}{C.RESET}", flush=True)
    _log_to_file(f"ERROR {msg}" + (f" | {e}" if e else ""))

def log_warn(msg):
    ts = dt.datetime.utcnow().strftime("%H:%M:%S")
    print(f"{C.YELLOW}{SYM['warn']} [{ts}] {msg}{C.RESET}", flush=True)
    _log_to_file(f"WARN  {msg}")


# ═══════════════════════════════════════════════════════════════════
#  HTTP HELPERS
# ═══════════════════════════════════════════════════════════════════

def api_get(url: str, timeout: int = 15) -> Optional[dict]:
    """Fetch JSON from MLB Stats API."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MLB-Monitor/3.0"})
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        log_err("API error", e)
        return None


def post_discord_embed(title: str, description: str, color: int,
                       fields=None, footer=None):
    """Send a rich embed to Discord via webhook."""
    if not DISCORD_WEBHOOK:
        return False
    embed = {"title": title, "description": description, "color": color,
             "timestamp": dt.datetime.utcnow().isoformat()}
    if fields:
        embed["fields"] = fields
    if footer:
        embed["footer"] = {"text": footer}

    try:
        data = json.dumps({"embeds": [embed]}).encode("utf-8")
        req = urllib.request.Request(
            DISCORD_WEBHOOK, data=data,
            headers={"Content-Type": "application/json",
                     "User-Agent": "Mozilla/5.0"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10, context=_SSL_CTX) as resp:
            ok = resp.status in (200, 204)
            if ok:
                try:
                    from discord_post_logger import log_post
                    log_post("schedule_monitor", "#mlb-schedule", "text_embed",
                             title=title, description=description, color=color,
                             fields=fields, footer=footer)
                except Exception:
                    pass
            return ok
    except Exception as e:
        log_err("Discord post failed", e)
        return False


# ═══════════════════════════════════════════════════════════════════
#  TIME HELPERS
# ═══════════════════════════════════════════════════════════════════

def now_et():
    """Get current time in US Eastern."""
    try:
        import pytz
        return dt.datetime.now(pytz.timezone("America/New_York"))
    except ImportError:
        # Fallback: UTC - 4 (rough ET estimate)
        return dt.datetime.utcnow() - dt.timedelta(hours=4)


def _pitcher_payload(pp: Optional[dict]) -> Optional[dict]:
    """Normalize probable pitcher payload for snapshots/change detection."""
    if not pp:
        return None
    return {
        "id": pp.get("id"),
        "name": pp.get("fullName") or pp.get("name") or "TBD",
    }


def _pitcher_name(pp: Optional[dict]) -> Optional[str]:
    if not pp:
        return None
    if isinstance(pp, dict):
        return pp.get("name") or pp.get("fullName")
    return str(pp)


def pitcher_slots_announced(game: dict) -> int:
    """Return number of announced probable pitcher slots (0-2)."""
    return int(bool(game.get("away_pitcher"))) + int(bool(game.get("home_pitcher")))


def schedule_coverage(games) -> dict:
    """Summarize probable-pitcher completeness across the full daily schedule."""
    if isinstance(games, dict):
        values = list(games.values())
    else:
        values = list(games or [])

    total_games = len(values)
    total_slots = total_games * 2
    announced_slots = sum(pitcher_slots_announced(g) for g in values)
    complete_games = sum(1 for g in values if pitcher_slots_announced(g) == 2)
    partial_games = sum(1 for g in values if pitcher_slots_announced(g) == 1)

    return {
        "total_games": total_games,
        "total_slots": total_slots,
        "announced_slots": announced_slots,
        "complete_games": complete_games,
        "partial_games": partial_games,
    }


# ═══════════════════════════════════════════════════════════════════
#  SCHEDULE SNAPSHOT
# ═══════════════════════════════════════════════════════════════════

def fetch_schedule(date_str: str) -> list:
    """Fetch today's games and return a normalized list of game dicts."""
    sched = api_get(
        f"https://statsapi.mlb.com/api/v1/schedule"
        f"?sportId=1&date={date_str}&hydrate=team,probablePitcher"
    )
    if not sched:
        return []

    games = []
    for d in sched.get("dates", []):
        for g in d.get("games", []):
            pk = g.get("gamePk")
            if not pk:
                continue

            away_team = g.get("teams", {}).get("away", {}).get("team", {}).get("name", "Away")
            home_team = g.get("teams", {}).get("home", {}).get("team", {}).get("name", "Home")
            away_pp = _pitcher_payload(g.get("teams", {}).get("away", {}).get("probablePitcher"))
            home_pp = _pitcher_payload(g.get("teams", {}).get("home", {}).get("probablePitcher"))
            status = g.get("status", {})
            abstract_state = status.get("abstractGameState", "Preview")
            detailed_state = status.get("detailedState", "Scheduled")
            game_date = g.get("gameDate", "")

            # Parse time
            try:
                utc = dt.datetime.fromisoformat(game_date.replace("Z", "+00:00"))
                et = utc - dt.timedelta(hours=4)
                time_str = et.strftime("%I:%M %p").lstrip("0") + " ET"
            except Exception:
                time_str = "TBD"

            games.append({
                "pk": pk,
                "away": away_team,
                "home": home_team,
                "matchup": f"{away_team} @ {home_team}",
                "time": time_str,
                "game_date": game_date,
                "status": abstract_state,
                "detailed_status": detailed_state,
                "away_pitcher": away_pp,
                "home_pitcher": home_pp,
            })

    return games


def save_snapshot(games: list, date_str: str):
    """Save current schedule state to disk."""
    data = {
        "date": date_str,
        "games": {str(g["pk"]): g for g in games},
        "saved_at": dt.datetime.utcnow().isoformat(),
    }
    SNAPSHOT_PATH.write_text(json.dumps(data, indent=2))


def load_snapshot() -> Optional[dict]:
    """Load previous schedule snapshot."""
    if SNAPSHOT_PATH.exists():
        try:
            return json.loads(SNAPSHOT_PATH.read_text())
        except Exception:
            pass
    return None


# ═══════════════════════════════════════════════════════════════════
#  CHANGE DETECTION
# ═══════════════════════════════════════════════════════════════════

def detect_changes(old_games: dict, new_games: list) -> list:
    """Compare old snapshot to current schedule. Returns list of change dicts."""
    changes = []
    new_by_pk = {str(g["pk"]): g for g in new_games}

    # Check for changes in existing games
    for pk, old in old_games.items():
        if pk not in new_by_pk:
            changes.append({
                "type": "removed",
                "matchup": old["matchup"],
                "detail": "Game removed from schedule",
            })
            continue

        new = new_by_pk[pk]

        # Status change (e.g., Scheduled → Postponed, Cancelled, Suspended)
        if old.get("detailed_status") != new.get("detailed_status"):
            old_status = old.get("detailed_status", "Scheduled")
            new_status = new.get("detailed_status", "Scheduled")

            # Skip normal progression
            normal_progression = {"Pre-Game", "Warmup", "In Progress", "Final", "Game Over"}
            if new_status in normal_progression:
                continue

            changes.append({
                "type": "status_change",
                "matchup": new["matchup"],
                "detail": f"{old_status} → **{new_status}**",
            })

        # Time change
        elif old.get("time") != new.get("time"):
            changes.append({
                "type": "time_change",
                "matchup": new["matchup"],
                "detail": f"{old['time']} → **{new['time']}**",
            })

        old_away = _pitcher_name(old.get("away_pitcher"))
        new_away = _pitcher_name(new.get("away_pitcher"))
        old_home = _pitcher_name(old.get("home_pitcher"))
        new_home = _pitcher_name(new.get("home_pitcher"))

        if old_away != new_away or old_home != new_home:
            detail_parts = []
            if old_away != new_away:
                detail_parts.append(f"Away pitcher: {old_away or 'TBD'} → **{new_away or 'TBD'}**")
            if old_home != new_home:
                detail_parts.append(f"Home pitcher: {old_home or 'TBD'} → **{new_home or 'TBD'}**")

            old_slots = pitcher_slots_announced(old)
            new_slots = pitcher_slots_announced(new)
            changes.append({
                "type": "pitcher_change",
                "matchup": new["matchup"],
                "detail": " | ".join(detail_parts),
                "pitcher_slots_added": max(0, new_slots - old_slots),
                "now_complete": old_slots < 2 and new_slots == 2,
            })

    # Check for new games added
    for pk, new in new_by_pk.items():
        if pk not in old_games:
            changes.append({
                "type": "added",
                "matchup": new["matchup"],
                "detail": f"New game added — {new['time']}",
            })

    return changes


def post_changes(changes: list, date_str: str):
    """Post detected schedule changes to Discord."""
    if not changes:
        return

    postponements = [c for c in changes if "Postponed" in c.get("detail", "") or "Cancelled" in c.get("detail", "")]
    time_changes = [c for c in changes if c["type"] == "time_change"]
    additions = [c for c in changes if c["type"] == "added"]
    pitcher_changes = [c for c in changes if c["type"] == "pitcher_change"]
    other = [c for c in changes if c not in postponements and c not in time_changes and c not in additions and c not in pitcher_changes]

    for c in postponements:
        post_discord_embed(f"🚨 {c['matchup']}", c["detail"], COLOR_CANCEL)
        log_ok(f"Posted change: {c['matchup']} — {c['detail']}")
        time.sleep(1)

    if time_changes:
        lines = [f"**{c['matchup']}** — {c['detail']}" for c in time_changes]
        post_discord_embed(f"🕐 Schedule Time Changes — {date_str}", "\n".join(lines), COLOR_CHANGE)
        log_ok(f"Posted {len(time_changes)} time change(s)")

    if additions:
        lines = [f"**{c['matchup']}** — {c['detail']}" for c in additions]
        post_discord_embed(f"➕ Games Added — {date_str}", "\n".join(lines), COLOR_SCHEDULE)
        log_ok(f"Posted {len(additions)} new game(s)")

    if pitcher_changes:
        improved = sum(c.get("pitcher_slots_added", 0) for c in pitcher_changes)
        completed = sum(1 for c in pitcher_changes if c.get("now_complete"))
        log_info(
            f"Pitcher coverage changed across {len(pitcher_changes)} game(s) "
            f"(+{improved} slots, {completed} newly complete)"
        )

    if other:
        lines = [f"**{c['matchup']}** — {c['detail']}" for c in other]
        post_discord_embed(f"📋 Schedule Updates — {date_str}", "\n".join(lines), COLOR_CHANGE)
        log_ok(f"Posted {len(other)} other change(s)")


def should_refresh_schedule_graphic(old_games: dict, new_games: list, changes: list) -> Tuple[bool, str]:
    """Decide whether the full-day schedule infographic should be regenerated."""
    old_cov = schedule_coverage(old_games)
    new_cov = schedule_coverage(new_games)

    if new_cov["announced_slots"] > old_cov["announced_slots"]:
        return True, (
            f"pitcher coverage improved "
            f"({old_cov['announced_slots']}/{old_cov['total_slots']} → "
            f"{new_cov['announced_slots']}/{new_cov['total_slots']})"
        )

    if (
        new_cov["total_games"] > 0 and
        new_cov["complete_games"] == new_cov["total_games"] and
        old_cov["complete_games"] < new_cov["complete_games"]
    ):
        return True, "all games now have both probable pitchers"

    graphic_change_types = {"time_change", "added", "removed"}
    if any(c["type"] in graphic_change_types for c in changes):
        return True, "schedule structure changed"

    disruptive_status = {"Postponed", "Cancelled", "Suspended", "Delayed"}
    if any(
        c["type"] == "status_change" and
        any(flag in c.get("detail", "") for flag in disruptive_status)
        for c in changes
    ):
        return True, "schedule status changed materially"

    return False, ""


# ═══════════════════════════════════════════════════════════════════
#  SUPABASE INTEGRATION
# ═══════════════════════════════════════════════════════════════════

def store_schedule_to_supabase(games: list, date_str: str):
    """Store game data to Supabase for dashboard consumption."""
    if not HAS_SUPABASE or not _db:
        return

    for g in games:
        try:
            # Parse game time for Supabase
            game_time_pt = None
            if g.get("game_date"):
                try:
                    utc = dt.datetime.fromisoformat(g["game_date"].replace("Z", "+00:00"))
                    game_time_pt = utc.isoformat()
                except Exception:
                    pass

            _db.upsert_game(
                str(g["pk"]),
                date_str,
                g["home"],
                g["away"],
                game_time_pt=game_time_pt,
                status=g.get("status", "Preview"),
            )
        except Exception:
            pass

    log_info(f"Stored {len(games)} games to Supabase")


# ═══════════════════════════════════════════════════════════════════
#  MORNING SCHEDULE POST
# ═══════════════════════════════════════════════════════════════════

def post_morning_schedule(today: str, now):
    """Post the full daily schedule graphic + embed."""
    log_info("Generating morning schedule infographic...")

    if HAS_GRAPHIC:
        try:
            img_path = str(RUNTIME_DIR / "mlb_infographic.png")
            result = generate_infographic(today, output=img_path)

            # Handle both old (string) and new (tuple) return signatures
            if isinstance(result, tuple):
                path, games_data, ds = result
            else:
                path, games_data, ds = result, None, today

            if path and os.path.exists(path):
                post_graphic(path, games=games_data, date_str=ds)
                log_ok("Posted schedule graphic + text listing")
                try:
                    os.remove(path)
                except Exception:
                    pass
                return True
            else:
                log_err("Infographic generation returned no output")
        except Exception as e:
            log_err(f"Graphic generation failed: {e}")

    # Text-only fallback
    games = fetch_schedule(today)
    if games:
        lines = [f"**{g['away']}** @ **{g['home']}** - {g['time']}" for g in games]
        post_discord_embed(
            f"📅 MLB Schedule — {now.strftime('%B %d, %Y')}",
            "\n".join(lines),
            COLOR_SCHEDULE,
        )
        log_ok(f"Posted text schedule with {len(games)} games")
        return True

    return False


# ═══════════════════════════════════════════════════════════════════
#  MAIN LOOP
# ═══════════════════════════════════════════════════════════════════

def main():
    print(f"\n{C.HEADER}{'=' * 60}{C.RESET}")
    print(f"{C.HEADER}  {SCRIPT_NAME} v{SCRIPT_VERSION}{C.RESET}")
    print(f"{C.HEADER}  Supabase: {'Connected' if HAS_SUPABASE else 'Unavailable'}{C.RESET}")
    print(f"{C.HEADER}{'=' * 60}{C.RESET}\n")

    daily_post_done = None   # Track which date we posted for
    check_count = 0
    last_heartbeat = time.time()

    post_discord_embed(
        "🚀 MLB Schedule Monitor Started",
        (f"Version {SCRIPT_VERSION} — Posts schedule at {MORNING_POST_HOUR_ET} AM ET, "
         f"monitors for changes every {CHECK_INTERVAL // 60} min\n"
         f"**Supabase:** {'✅ Connected' if HAS_SUPABASE else '❌ Unavailable'}"),
        COLOR_INFO,
    )

    while True:
        try:
            check_count += 1
            now = now_et()
            today = now.strftime("%Y-%m-%d")
            current_hour = now.hour

            # Heartbeat
            if time.time() - last_heartbeat >= CONSOLE_HEARTBEAT_SEC:
                last_heartbeat = time.time()
                print(f"{C.GRAY}[{now.strftime('%I:%M:%S %p')}] heartbeat | "
                      f"checks={check_count} | posted={daily_post_done}{C.RESET}",
                      flush=True)

            # ── Morning schedule post (once per day) ──
            if current_hour >= MORNING_POST_HOUR_ET and daily_post_done != today:
                if post_morning_schedule(today, now):
                    daily_post_done = today

                # Take initial snapshot for change detection
                games = fetch_schedule(today)
                if games:
                    save_snapshot(games, today)
                    log_info(f"Saved initial snapshot: {len(games)} games")

                    # Store to Supabase
                    store_schedule_to_supabase(games, today)

                    # Update monitor status
                    if HAS_SUPABASE and _db:
                        try:
                            _db.update_status("schedule",
                                              status="running",
                                              games_today=len(games),
                                              posted_date=today)
                        except Exception:
                            pass

            # ── Change detection (every check) ──
            elif daily_post_done == today:
                games = fetch_schedule(today)
                if games:
                    snapshot = load_snapshot()
                    if snapshot and snapshot.get("date") == today:
                        old_games = snapshot.get("games", {})
                        changes = detect_changes(old_games, games)

                        if changes:
                            log_warn(f"Detected {len(changes)} schedule change(s)!")
                            post_changes(changes, today)

                            refresh_graphic, reason = should_refresh_schedule_graphic(
                                old_games, games, changes
                            )
                            if refresh_graphic:
                                if post_morning_schedule(today, now):
                                    cov = schedule_coverage(games)
                                    log_ok(
                                        "Refreshed schedule infographic: "
                                        f"{reason} | coverage "
                                        f"{cov['announced_slots']}/{cov['total_slots']} "
                                        f"slots, {cov['complete_games']}/{cov['total_games']} complete"
                                    )
                                else:
                                    log_err(f"Schedule infographic refresh failed: {reason}")

                            # Update Supabase with changed game data
                            store_schedule_to_supabase(games, today)
                        else:
                            log_info(f"Check #{check_count} — no changes ({len(games)} games)")

                    # Update snapshot with current state
                    save_snapshot(games, today)

            # ── Before morning post hour, just wait ──
            else:
                log_info(f"Check #{check_count} — waiting for "
                         f"{MORNING_POST_HOUR_ET}:00 AM ET to post schedule")

            if "--once" in sys.argv[1:]:
                log_info("One-shot (--once) cycle complete; exiting 0")
                break
            time.sleep(CHECK_INTERVAL)

        except KeyboardInterrupt:
            log_warn("Shutdown requested")
            post_discord_embed(
                "🛑 MLB Schedule Monitor Stopped",
                "Monitoring stopped by user",
                COLOR_ERROR, footer="Manual shutdown"
            )
            break
        except Exception as e:
            log_err(f"Main loop error: {e}")
            import traceback
            traceback.print_exc()
            post_discord_embed(
                "💥 MLB Schedule Monitor Error",
                f"Error: {str(e)[:200]}",
                COLOR_ERROR, footer="Auto-recovery in 60s"
            )
            if "--once" in sys.argv[1:]:
                sys.exit(1)
            time.sleep(60)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Module-level crash protection — catches errors during startup/init
        # that happen before the main loop's try/except kicks in
        import traceback
        ts = dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n[{ts}] [FATAL] Schedule Monitor crashed during startup: {e}", flush=True)
        traceback.print_exc()
        try:
            post_discord_embed(
                "🚨 Schedule Monitor FATAL CRASH",
                f"Process crashed during startup/initialization:\n```{str(e)[:300]}```",
                COLOR_ERROR, footer="Process will be restarted by coordinator"
            )
        except Exception:
            pass
        sys.exit(1)
