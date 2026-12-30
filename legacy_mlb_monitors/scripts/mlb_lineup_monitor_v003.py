#!/usr/bin/env python3
"""
MLB Starting Lineup Monitor v003
Tracks and posts starting lineups with ML-optimized polling.
Posts BOTH teams side-by-side in a single embed per game.
"""

SCRIPT_VERSION = "003"
SCRIPT_NAME = "MLB Starting Lineup Monitor"

import json
import time
import datetime as dt
import statistics
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import urllib.request
import ssl
import sys
import os

# ── Supabase ML Client ──
try:
    from supabase_client import SupabaseClient
    HAS_SUPABASE = True
except ImportError:
    HAS_SUPABASE = False
    print("[WARN] supabase_client not found — ML polling disabled, using static bands")

# ── Durable state ──
# Survives the EPHEMERAL HuggingFace Space filesystem. Without it, every restart
# empties LineupTracker.posted and needs_post() re-announces every lineup.
# Guarded so a missing/broken module degrades to the old in-memory behaviour
# instead of taking the monitor down.
try:
    sys.path.insert(0, str(Path(__file__).parent))
    import durable_state
except Exception as _e:                                   # pragma: no cover
    print(f"[WARN] durable_state unavailable: {_e} — trackers are in-memory only")

    class _NoDurableState:
        @staticmethod
        def load_tracker(_name):
            return {"posted": {}, "game_details": {}, "daily_counts": {}}

        @staticmethod
        def save_tracker(*_a, **_k):
            return False

        @staticmethod
        def load_json(_name, default=None):
            return {} if default is None else default

        @staticmethod
        def save_json(*_a, **_k):
            return False

        @staticmethod
        def flush(*_a, **_k):
            return 0

        @staticmethod
        def int_keys(d):
            return d if isinstance(d, dict) else {}

        @staticmethod
        def enabled():
            return False

    durable_state = _NoDurableState()

# Portable game-time formatting. `%-d` / `%-I` are glibc extensions that raise
# ValueError on Windows, musl (Alpine) and BSD/macOS — see fmt_game_time() in
# mlb_daily.py for the full explanation. Imported from there so there is ONE
# implementation; the fallback keeps this monitor runnable if mlb_daily is not
# importable for any reason.
try:
    from mlb_daily import fmt_game_time
except Exception:                                         # pragma: no cover
    def fmt_game_time(t, with_date: bool = True) -> str:
        if not t:
            return "TBD"
        hour12 = t.hour % 12 or 12
        clock = f"{hour12}:{t.minute:02d} {t.strftime('%p')} ET"
        return f"{t.strftime('%a %b')} {t.day} • {clock}" if with_date else clock

# ── Lineup graphic generator ──
try:
    from mlb_lineup_daily import generate_lineup_card, post_lineup_graphic
    HAS_GRAPHIC = True
except ImportError as e:
    HAS_GRAPHIC = False
    print(f"[WARN] mlb_lineup_daily import failed: {e}", flush=True)

# ========= CONFIGURATION =========
BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
RUNTIME_DIR = BASE_DIR / "data" / "runtime" / "mlb"
SNAP_DIR = RUNTIME_DIR / "lineup_snapshots"
LEARN_PATH = RUNTIME_DIR / "lineup_learning.json"
LOG_DIR = BASE_DIR / "data" / "logs"

# Discord webhook (from environment)
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_MLB_STARTING_LINEUPS", "")

# Create directories
for _d in [RUNTIME_DIR, SNAP_DIR, LOG_DIR]:
    _d.mkdir(parents=True, exist_ok=True)

# Polling intervals (seconds) — static fallback
BAND_VERY_CLOSE = 60
BAND_CLOSE = 120
BAND_NEAR = 300
BAND_MODERATE = 600
DEFAULT_IDLE = 600
CONSOLE_HEARTBEAT_SEC = 3600

# Discord embed colors
COLOR_LINEUP = 0x00FF00       # Green — new lineup posted
COLOR_UPDATE = 0x3498DB       # Blue — lineup updated
COLOR_ERROR = 0xFF0000
COLOR_INFO = 0x9B59B6

# ANSI Colors
class Colors:
    RESET = "\033[0m"
    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    CYAN = "\033[96m"
    GRAY = "\033[90m"

LOG_FILE = LOG_DIR / "lineup_monitor.log"

def _ts():
    return dt.datetime.utcnow().strftime("%H:%M:%S")

def _log_to_file(level: str, msg: str):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{dt.datetime.utcnow().isoformat()}] {level}: {msg}\n")
    except:
        pass

def log_info(msg):
    print(f"{Colors.CYAN}ℹ [{_ts()}] {msg}{Colors.RESET}", flush=True)
    _log_to_file("INFO", msg)

def log_success(msg):
    print(f"{Colors.GREEN}✓ [{_ts()}] {msg}{Colors.RESET}", flush=True)
    _log_to_file("SUCCESS", msg)

def log_warning(msg):
    print(f"{Colors.YELLOW}⚠ [{_ts()}] {msg}{Colors.RESET}", flush=True)
    _log_to_file("WARN", msg)

def log_error(msg, e=None):
    full = f"{msg} — {e}" if e else msg
    print(f"{Colors.RED}✗ [{_ts()}] {full}{Colors.RESET}", flush=True)
    _log_to_file("ERROR", full)


# ========= Team Abbreviations =========
TEAM_ABBR = {
    "Arizona Diamondbacks": "AZ", "Atlanta Braves": "ATL", "Baltimore Orioles": "BAL",
    "Boston Red Sox": "BOS", "Chicago Cubs": "CHC", "Chicago White Sox": "CWS",
    "Cincinnati Reds": "CIN", "Cleveland Guardians": "CLE", "Colorado Rockies": "COL",
    "Detroit Tigers": "DET", "Houston Astros": "HOU", "Kansas City Royals": "KC",
    "Los Angeles Angels": "LAA", "Los Angeles Dodgers": "LAD", "Miami Marlins": "MIA",
    "Milwaukee Brewers": "MIL", "Minnesota Twins": "MIN", "New York Mets": "NYM",
    "New York Yankees": "NYY", "Oakland Athletics": "ATH", "Athletics": "ATH", "Philadelphia Phillies": "PHI",
    "Pittsburgh Pirates": "PIT", "San Diego Padres": "SD", "Seattle Mariners": "SEA",
    "San Francisco Giants": "SF", "St. Louis Cardinals": "STL", "Tampa Bay Rays": "TB",
    "Texas Rangers": "TEX", "Toronto Blue Jays": "TOR", "Washington Nationals": "WSH",
}

def abbr(name: str) -> str:
    return TEAM_ABBR.get(name, name[:3].upper())


# ========= API / Discord =========

def api_get(url: str, timeout: int = 15) -> Optional[dict]:
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        req = urllib.request.Request(url, headers={"User-Agent": "MLB-Monitor/3.0"})
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        log_error(f"API error: {url}", e)
        return None


def post_discord_embed(title: str, description: str, color: int, fields=None):
    if not DISCORD_WEBHOOK:
        return False
    embed = {"title": title, "color": color, "timestamp": dt.datetime.utcnow().isoformat()}
    if description:
        embed["description"] = description
    if fields:
        embed["fields"] = fields

    try:
        data = json.dumps({"embeds": [embed]}).encode("utf-8")
        req = urllib.request.Request(
            DISCORD_WEBHOOK, data=data,
            headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            method="POST",
        )
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
            ok = resp.status in (200, 204)
            if ok:
                try:
                    from discord_post_logger import log_post
                    log_post("lineup_monitor", "#starting-lineups", "text_embed",
                             title=title, description=description, color=color,
                             fields=fields)
                except Exception:
                    pass
            return ok
    except Exception as e:
        log_error("Discord post failed", e)
        return False


# ========= Time helpers =========

def now_et():
    try:
        import pytz
        return dt.datetime.now(pytz.timezone("America/New_York"))
    except ImportError:
        return dt.datetime.utcnow() - dt.timedelta(hours=4)

def parse_game_time_et(iso_str: str):
    try:
        import pytz
        utc = dt.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return utc.astimezone(pytz.timezone("America/New_York"))
    except:
        return None


# ========= Lineup Tracker =========

class LineupTracker:
    """
    Tracks lineups at the GAME level (not per-team).
    A game's lineups are posted together (side-by-side) once both are available.
    """

    STATE_FILE = "lineup_tracker.json"

    def __init__(self):
        # {game_pk: {"away": [players], "home": [players]}}
        # Repopulated from StatsAPI every cycle — no need to persist.
        self.current = {}
        # {game_pk: {"away": [players], "home": [players], "version": int}}
        # DURABLE: this is the ONLY field that gates a re-post. needs_post()
        # (line 237) returns True for any pk not in here, so an empty dict after
        # a restart means every lineup is announced again. The Space filesystem
        # is ephemeral, so it was empty after every deploy.
        self.posted = durable_state.int_keys(
            durable_state.load_json(self.STATE_FILE, {}))
        # Track first-seen time so we can post partial after timeout
        self.first_seen = {}  # {game_pk: timestamp}
        # Structured lineup data for graphics: {game_pk: {"away": [...], "home": [...]}}
        # Each entry: {"id": int, "name": str, "pos": str}
        self.raw_lineups = {}

    def persist(self, force: bool = False) -> None:
        durable_state.save_json(self.STATE_FILE, self.posted, force=force)

    def update_lineup(self, pk: int, side: str, players: List[str]) -> bool:
        """Store a lineup. Returns True if it's new/changed."""
        if pk not in self.current:
            self.current[pk] = {}
        old = self.current[pk].get(side, [])
        if set(players) == set(old):
            return False
        self.current[pk][side] = players
        if pk not in self.first_seen:
            self.first_seen[pk] = time.time()
        return True

    def has_both(self, pk: int) -> bool:
        g = self.current.get(pk, {})
        return len(g.get("away", [])) >= 9 and len(g.get("home", [])) >= 9

    def has_any(self, pk: int) -> bool:
        g = self.current.get(pk, {})
        return len(g.get("away", [])) > 0 or len(g.get("home", [])) > 0

    def needs_post(self, pk: int) -> bool:
        """Check if this game needs a (re-)post."""
        if pk not in self.current:
            return False
        curr = self.current[pk]
        prev = self.posted.get(pk, {})
        # Never posted — need to post
        if pk not in self.posted:
            return True
        # Check if either lineup changed from what was posted
        if set(curr.get("away", [])) != set(prev.get("away", [])):
            return True
        if set(curr.get("home", [])) != set(prev.get("home", [])):
            return True
        return False

    def is_update(self, pk: int) -> bool:
        """Is this a lineup UPDATE (was previously posted)?"""
        return pk in self.posted

    def mark_posted(self, pk: int):
        curr = self.current.get(pk, {})
        version = self.posted.get(pk, {}).get("version", 0) + 1
        self.posted[pk] = {
            "away": list(curr.get("away", [])),
            "home": list(curr.get("home", [])),
            "version": version,
        }
        self.persist()

    def wait_expired(self, pk: int, max_wait: float = 120) -> bool:
        """Has one side been waiting too long for the other?"""
        seen = self.first_seen.get(pk)
        if not seen:
            return False
        return time.time() - seen > max_wait


# ========= Learning Data =========

def load_learning() -> dict:
    if LEARN_PATH.exists():
        try:
            return json.loads(LEARN_PATH.read_text())
        except:
            pass
    return {"samples": [], "stats": {"global": {"median": 1.5, "n": 0}}}

def save_learning(learn: dict):
    try:
        LEARN_PATH.write_text(json.dumps(learn, indent=2))
    except:
        pass

def update_stats(learn: dict):
    samples = learn.get("samples", [])
    if samples:
        learn["stats"]["global"] = {
            "median": statistics.median(samples),
            "n": len(samples),
        }


# ========= Post Lineup Embed =========

def format_lineup_field(players: List[str]) -> str:
    """Format a lineup as a numbered list for a Discord embed field."""
    if not players:
        return "*Lineup not yet announced*"
    lines = []
    for i, p in enumerate(players[:9]):
        lines.append(f"`{i+1}.` {p}")
    return "\n".join(lines)


def post_game_lineup(game: dict, tracker: LineupTracker, is_update: bool = False):
    """Post both teams' lineups as a graphic + text embed."""
    pk = game["pk"]
    lineups = tracker.current.get(pk, {})
    away_players = lineups.get("away", [])
    home_players = lineups.get("home", [])

    time_str = fmt_game_time(game.get("time"))
    # ── 1. Post graphic (if available) ──
    if HAS_GRAPHIC:
        try:
            raw = tracker.raw_lineups.get(pk, {})
            game_info = {
                "away_team_id": game.get("away_team_id", 0),
                "home_team_id": game.get("home_team_id", 0),
                "away_name": game["away"],
                "home_name": game["home"],
                "away_abbr": game["away_abbr"],
                "home_abbr": game["home_abbr"],
                "time_str": time_str,
                "away_lineup": raw.get("away", []),
                "home_lineup": raw.get("home", []),
                "away_pitcher": game.get("away_pitcher"),
                "home_pitcher": game.get("home_pitcher"),
                "is_update": is_update,
            }
            img_path = str(RUNTIME_DIR / f"lineup_{game['away_abbr']}_{game['home_abbr']}.png")
            result = generate_lineup_card(game_info, output=img_path)
            if result:
                post_lineup_graphic(result, game_info)
                try:
                    os.remove(result)
                except:
                    pass
                log_success(f"Posted lineup graphic: {game['matchup']}")
                time.sleep(1)  # Rate limit between graphic + embed
        except Exception as e:
            log_error(f"Graphic generation failed for {game['matchup']}", e)

    # ── 2. Post text embed (always) ──
    title_prefix = "🔄" if is_update else "⚾"
    title_suffix = " (Updated)" if is_update else ""

    fields = [
        {
            "name": f"🏃 {abbr(game['away'])} — Away",
            "value": format_lineup_field(away_players),
            "inline": True,
        },
        {
            "name": f"🏠 {abbr(game['home'])} — Home",
            "value": format_lineup_field(home_players),
            "inline": True,
        },
    ]

    post_discord_embed(
        title=f"{title_prefix} {game['away']} @ {game['home']}{title_suffix}",
        description=f"🕐 {time_str}",
        color=COLOR_UPDATE if is_update else COLOR_LINEUP,
        fields=fields,
    )


# ========= Main Loop =========

def main():
    print(f"\n{Colors.CYAN}{'='*60}{Colors.RESET}")
    print(f"{Colors.CYAN}  {SCRIPT_NAME} v{SCRIPT_VERSION}{Colors.RESET}")
    print(f"{Colors.CYAN}{'='*60}{Colors.RESET}\n")

    learn = load_learning()
    update_stats(learn)
    tracker = LineupTracker()

    # ── Supabase ML ──
    db = SupabaseClient() if HAS_SUPABASE else None
    if db and db.connected:
        if db.test_connection():
            log_success("Supabase connected — ML polling active")
            stats = db.get_stats("lineup")
            log_info(f"ML stats: median={stats.get('median_hours', 1.5):.1f}h, "
                     f"IQR=[{stats.get('p25_hours', 1.0):.1f}, {stats.get('p75_hours', 2.5):.1f}]")
        else:
            log_warning("Supabase connection failed — falling back to static bands")
            db = None
    else:
        log_warning("Supabase not configured — using static bands")
        db = None

    post_discord_embed(
        "🚀 MLB Lineup Monitor Started",
        f"Version {SCRIPT_VERSION} — Side-by-side lineups"
        + (" • ML polling active" if db else " • static polling"),
        COLOR_INFO,
    )

    if db:
        db.update_status("lineup", status="running", check_count=0)

    check_count = 0
    last_heartbeat = time.time()
    games_posted_today = 0

    while True:
        try:
            check_count += 1
            now = now_et()
            today = now.strftime("%Y-%m-%d")

            if time.time() - last_heartbeat >= CONSOLE_HEARTBEAT_SEC:
                last_heartbeat = time.time()
                log_info(f"Heartbeat — checks={check_count}, posted={games_posted_today}")

            log_info(f"Check #{check_count}")

            # Get schedule
            sched = api_get(f"https://statsapi.mlb.com/api/v1/schedule?sportId=1&date={today}&hydrate=probablePitcher")
            if not sched:
                if "--once" in sys.argv[1:]:
                    log_info("One-shot (--once) cycle complete (no schedule); exiting 0")
                    break
                time.sleep(DEFAULT_IDLE)
                continue

            games = []
            for d in sched.get("dates", []):
                for g in d.get("games", []):
                    pk = g.get("gamePk")
                    if not isinstance(pk, int):
                        continue
                    status = g.get("status", {}).get("abstractGameState", "")
                    if status == "Final":
                        continue

                    teams = g.get("teams", {})
                    away_team = teams.get("away", {}).get("team", {})
                    home_team = teams.get("home", {}).get("team", {})
                    away = away_team.get("name", "Away")
                    home = home_team.get("name", "Home")
                    game_time = parse_game_time_et(g.get("gameDate", ""))

                    # Probable pitchers for graphic
                    away_pp = teams.get("away", {}).get("probablePitcher", {})
                    home_pp = teams.get("home", {}).get("probablePitcher", {})

                    games.append({
                        "pk": pk, "away": away, "home": home,
                        "away_abbr": abbr(away), "home_abbr": abbr(home),
                        "away_team_id": away_team.get("id", 0),
                        "home_team_id": home_team.get("id", 0),
                        "time": game_time,
                        "matchup": f"{away} @ {home}",
                        "away_pitcher": {"id": away_pp.get("id"), "name": away_pp.get("fullName", "TBD")} if away_pp else None,
                        "home_pitcher": {"id": home_pp.get("id"), "name": home_pp.get("fullName", "TBD")} if home_pp else None,
                    })

            log_info(f"Found {len(games)} active games")

            # ── Collect lineups for all games ──
            any_new = False
            for game in games:
                try:
                    feed = api_get(f"https://statsapi.mlb.com/api/v1.1/game/{game['pk']}/feed/live")
                    if not feed:
                        continue

                    boxscore = feed.get("liveData", {}).get("boxscore", {})

                    for side in ["away", "home"]:
                        team_data = boxscore.get("teams", {}).get(side, {})
                        batting_order = team_data.get("battingOrder", [])
                        if not batting_order:
                            continue

                        players_data = team_data.get("players", {})
                        lineup = []
                        raw_lineup = []
                        for pid in batting_order:
                            player = players_data.get(f"ID{pid}", {})
                            name = player.get("person", {}).get("fullName", "Unknown")
                            pos = player.get("position", {}).get("abbreviation", "")
                            lineup.append(f"{name} ({pos})")
                            raw_lineup.append({"id": pid, "name": name, "pos": pos})

                        if lineup:
                            changed = tracker.update_lineup(game["pk"], side, lineup)
                            # Store raw structured data for graphic generation
                            if game["pk"] not in tracker.raw_lineups:
                                tracker.raw_lineups[game["pk"]] = {}
                            tracker.raw_lineups[game["pk"]][side] = raw_lineup[:9]
                            if changed:
                                any_new = True
                                team_name = game[side]
                                log_info(f"New/updated {side} lineup: {abbr(team_name)}")

                                # ML sample + Supabase live data
                                if db and game["time"]:
                                    hours_before = (game["time"] - now).total_seconds() / 3600
                                    if hours_before > 0:
                                        db.record_sample("lineup", str(game["pk"]),
                                                         team_name, hours_before, today)
                                    lineup_json = [{"slot": i+1, "name": p} for i, p in enumerate(lineup[:9])]
                                    db.upsert_live_lineup(str(game["pk"]), team_name, lineup_json,
                                                          fmt_game_time(game["time"], with_date=False))
                                    db.upsert_game(str(game["pk"]), today, game["home"], game["away"],
                                                   game["time"].isoformat() if game["time"] else None)

                except Exception as e:
                    log_error(f"Error fetching game {game['pk']}", e)

            # ── Post lineups (side-by-side) ──
            for game in games:
                pk = game["pk"]
                if not tracker.needs_post(pk):
                    continue

                # Prefer waiting for both lineups
                if tracker.has_both(pk):
                    is_upd = tracker.is_update(pk)
                    post_game_lineup(game, tracker, is_update=is_upd)
                    tracker.mark_posted(pk)
                    games_posted_today += 1
                    label = "Updated" if is_upd else "Posted"
                    log_success(f"{label} lineup: {game['matchup']}")
                    time.sleep(1)

                elif tracker.has_any(pk) and tracker.wait_expired(pk, max_wait=180):
                    # One side available for 3 min+, post partial
                    is_upd = tracker.is_update(pk)
                    post_game_lineup(game, tracker, is_update=is_upd)
                    tracker.mark_posted(pk)
                    games_posted_today += 1
                    log_warning(f"Posted partial lineup (timeout): {game['matchup']}")
                    time.sleep(1)

            # ── Adaptive polling interval ──
            next_check = DEFAULT_IDLE
            for game in games:
                if game["time"]:
                    hours_until = (game["time"] - now).total_seconds() / 3600
                    if db:
                        interval = db.get_adaptive_interval("lineup", hours_until)
                        next_check = min(next_check, interval)
                    else:
                        if 0 < hours_until < 1:
                            next_check = min(next_check, BAND_VERY_CLOSE)
                        elif 1 <= hours_until < 2:
                            next_check = min(next_check, BAND_CLOSE)
                        elif 2 <= hours_until < 4:
                            next_check = min(next_check, BAND_NEAR)

            # Refresh ML stats every 10 checks
            if db and check_count % 10 == 0:
                db.refresh_stats("lineup")

            # Update monitor health
            if db:
                db.update_status("lineup",
                    last_check_at=now.isoformat(),
                    poll_interval=next_check,
                    check_count=check_count,
                    games_today=len(games),
                    detections_today=games_posted_today,
                )

            log_info(f"Next check in {next_check}s" + (" (ML)" if db else " (static)"))
            if "--once" in sys.argv[1:]:
                log_info("One-shot (--once) cycle complete; exiting 0")
                break
            time.sleep(next_check)

        except KeyboardInterrupt:
            log_warning("Shutdown requested")
            post_discord_embed(
                "🛑 MLB Lineup Monitor Stopped",
                "Monitoring stopped by user",
                COLOR_ERROR
            )
            if db:
                db.update_status("lineup", status="stopped")
            break
        except Exception as e:
            log_error("Main loop error", e)
            import traceback
            traceback.print_exc()
            post_discord_embed(
                "💥 MLB Lineup Monitor Error",
                f"Error: {str(e)[:200]}",
                COLOR_ERROR
            )
            if "--once" in sys.argv[1:]:
                sys.exit(1)
            time.sleep(60)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Module-level crash protection — catches errors during startup/init
        import traceback
        ts = dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n[{ts}] [FATAL] Lineup Monitor crashed during startup: {e}", flush=True)
        traceback.print_exc()
        try:
            post_discord_embed(
                "🚨 Lineup Monitor FATAL CRASH",
                f"Process crashed during startup/initialization:\n```{str(e)[:300]}```",
                COLOR_ERROR, footer="Process will be restarted by coordinator"
            )
        except Exception:
            pass
        sys.exit(1)
