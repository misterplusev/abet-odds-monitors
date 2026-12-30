#!/usr/bin/env python3
"""
MLB Umpire Monitor v003
Tracks umpire crew assignments with ML-optimized adaptive polling.
Scans multiple days ahead, posts rich Discord embeds, saves snapshots,
records ML learning samples to local JSON + Supabase.
"""

SCRIPT_VERSION = "003"
SCRIPT_NAME = "MLB Umpire Crew Monitor"

import os
import sys
import json
import time
import datetime as dt
import statistics
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import urllib.request
import ssl

# ═══════════════════════════════════════════════════════════════════
#  CONFIGURATION
# ═══════════════════════════════════════════════════════════════════

BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
RUNTIME_DIR = BASE_DIR / "data" / "runtime" / "mlb"
SNAP_DIR = RUNTIME_DIR / "umpire_snapshots"
LOG_DIR = BASE_DIR / "data" / "logs"
LEARN_PATH = RUNTIME_DIR / "umpire_learning.json"

RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
SNAP_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

# Discord webhook (from environment)
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_MLB_UMPIRES", "")

# Scanning
MAX_DAYS_AHEAD = 7
CONSOLE_HEARTBEAT_SEC = 3600

# Local fallback polling bands (umpires are announced ~2-4h before game)
BAND_VERY_CLOSE = 120        # |delta| < 1h from median → 2 min
BAND_CLOSE = 300             # |delta| < 3h → 5 min
BAND_NEAR = 600              # |delta| < 6h → 10 min
BAND_MODERATE = 1800         # default → 30 min
BAND_TOO_EARLY = 3600        # far before median → 1 hour
DEFAULT_IDLE = 1800           # no future games → 30 min

# Discord embed colors
COLOR_FIRST = 0x00FF00        # Green — first umpires announced
COLOR_UPDATE = 0x3498DB       # Blue — updates / changes
COLOR_COMPLETE = 0xFFD700     # Gold — all crews set
COLOR_ERROR = 0xFF0000        # Red — errors
COLOR_INFO = 0x9B59B6         # Purple — info/startup
COLOR_DATE = 0x2ECC71         # Sea green — date detail embeds

# SSL context for HF proxy
_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

# Supabase (optional — graceful fallback if unavailable)
HAS_SUPABASE = False
_db = None
try:
    sys.path.insert(0, str(Path(__file__).parent))
    from supabase_client import SupabaseClient
    _db = SupabaseClient()
    if _db.connected:
        HAS_SUPABASE = True
except Exception:
    pass

# Durable state — survives the EPHEMERAL HuggingFace Space filesystem.
# Without this, every restart empties the posted-tracker and the whole slate is
# re-announced to Discord. Guarded so a missing/broken module degrades to the
# old in-memory behaviour instead of taking the monitor down.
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

# Umpire graphic generator (optional)
HAS_GRAPHIC = False
HAS_CONSOLIDATED_GRAPHIC = False
try:
    from mlb_umpire_daily import generate_umpire_card, post_umpire_graphic
    HAS_GRAPHIC = True
    try:
        from mlb_umpire_daily import (generate_consolidated_umpire_card,
                                      post_consolidated_umpire_graphic)
        HAS_CONSOLIDATED_GRAPHIC = True
    except ImportError:
        print("[WARN] Consolidated umpire graphic not available (update mlb_umpire_daily)")
except ImportError as e:
    print(f"[WARN] mlb_umpire_daily not importable: {e} — umpire graphics disabled")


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

SYM = {"ok": "✓", "err": "✗", "warn": "⚠", "info": "ℹ", "star": "★"}
VERBOSE = True


def _log_to_file(msg: str):
    """Append to daily log file."""
    try:
        ts = dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        log_file = LOG_DIR / "umpire_monitor.log"
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def log_info(msg):
    if VERBOSE:
        print(f"{C.CYAN}{SYM['info']} {msg}{C.RESET}", flush=True)
    _log_to_file(f"INFO  {msg}")

def log_ok(msg):
    print(f"{C.GREEN}{SYM['ok']} {msg}{C.RESET}", flush=True)
    _log_to_file(f"OK    {msg}")

def log_warn(msg):
    print(f"{C.YELLOW}{SYM['warn']} {msg}{C.RESET}", flush=True)
    _log_to_file(f"WARN  {msg}")

def log_err(msg):
    print(f"{C.RED}{SYM['err']} {msg}{C.RESET}", flush=True)
    _log_to_file(f"ERROR {msg}")


# ═══════════════════════════════════════════════════════════════════
#  TEAM ABBREVIATIONS
# ═══════════════════════════════════════════════════════════════════

_TEAM_ABBR = {
    "Arizona Diamondbacks": "AZ", "Atlanta Braves": "ATL",
    "Baltimore Orioles": "BAL", "Boston Red Sox": "BOS",
    "Chicago Cubs": "CHC", "Chicago White Sox": "CWS",
    "Cincinnati Reds": "CIN", "Cleveland Guardians": "CLE",
    "Colorado Rockies": "COL", "Detroit Tigers": "DET",
    "Houston Astros": "HOU", "Kansas City Royals": "KC",
    "Los Angeles Angels": "LAA", "Los Angeles Dodgers": "LAD",
    "Miami Marlins": "MIA", "Milwaukee Brewers": "MIL",
    "Minnesota Twins": "MIN", "New York Mets": "NYM",
    "New York Yankees": "NYY", "Oakland Athletics": "ATH",
    "Athletics": "ATH",
    "Philadelphia Phillies": "PHI", "Pittsburgh Pirates": "PIT",
    "San Diego Padres": "SD", "San Francisco Giants": "SF",
    "Seattle Mariners": "SEA", "St. Louis Cardinals": "STL",
    "Tampa Bay Rays": "TB", "Texas Rangers": "TEX",
    "Toronto Blue Jays": "TOR", "Washington Nationals": "WSH",
}


def get_abbr(name: str) -> str:
    return _TEAM_ABBR.get(name, name[:3].upper())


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
        log_err(f"API error: {e}")
        return None


def post_discord_embed(title: str, desc: str, color: int,
                       fields: Optional[List[dict]] = None,
                       footer: Optional[str] = None) -> bool:
    """Send a rich embed to Discord via webhook."""
    if not DISCORD_WEBHOOK:
        return False

    embed = {"title": title, "description": desc, "color": color,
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
                    log_post("umpire_monitor", "#umpires", "text_embed",
                             title=title, description=desc, color=color,
                             fields=fields, footer=footer)
                except Exception:
                    pass
            return ok
    except Exception as e:
        log_err(f"Discord post failed: {e}")
        return False


# ═══════════════════════════════════════════════════════════════════
#  TIME HELPERS
# ═══════════════════════════════════════════════════════════════════

def now_local() -> dt.datetime:
    """Current local time (best-effort ET)."""
    try:
        import pytz
        return dt.datetime.now(pytz.timezone("US/Eastern")).replace(tzinfo=None)
    except ImportError:
        return dt.datetime.now()


def parse_game_time(zstr: str) -> Optional[dt.datetime]:
    """Parse ISO game time to local datetime."""
    try:
        aware = dt.datetime.fromisoformat(zstr.replace("Z", "+00:00"))
        return aware.astimezone().replace(tzinfo=None)
    except Exception:
        return None


def fmt_time(game_time: Optional[dt.datetime]) -> str:
    if not game_time:
        return "TBD"
    return game_time.strftime("%I:%M %p").lstrip("0")


def fmt_date_header(date_str: str) -> str:
    try:
        d = dt.datetime.strptime(date_str, "%Y-%m-%d")
        return d.strftime("%A, %B %d")
    except Exception:
        return date_str


# ═══════════════════════════════════════════════════════════════════
#  ML LEARNING (local file — fallback when Supabase unavailable)
# ═══════════════════════════════════════════════════════════════════

def load_learning() -> dict:
    try:
        with open(LEARN_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}

    data.setdefault("discoveries_all", [])
    data.setdefault("discoveries_by_dow", {})
    data.setdefault("stats", {})
    if not data["stats"].get("global"):
        data["stats"]["global"] = {"median": 3.0, "stdev": 2.0, "n": 0}
    return data


def save_learning(learn: dict):
    try:
        LEARN_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LEARN_PATH, "w", encoding="utf-8") as f:
            json.dump(learn, f, indent=2)
    except Exception as e:
        log_err(f"Save learning failed: {e}")


def update_local_stats(learn: dict):
    """Recompute local median/stdev from discovery samples."""
    vals = [v for v in learn["discoveries_all"] if isinstance(v, (int, float))]
    n = len(vals)
    if n >= 2:
        med = statistics.median(vals)
        std = statistics.stdev(vals) if n > 2 else 2.0
    elif n == 1:
        med, std = vals[0], 2.0
    else:
        med, std = 3.0, 2.0   # default for umpires (typically ~3h before game)
    learn["stats"]["global"] = {"median": med, "stdev": std, "n": n}

    # Per-DOW stats
    dow_stats = {}
    for k, v_list in learn["discoveries_by_dow"].items():
        v = [x for x in v_list if isinstance(x, (int, float))]
        if len(v) >= 2:
            dow_stats[k] = {
                "median": statistics.median(v),
                "stdev": statistics.stdev(v) if len(v) > 2 else 2.0,
                "n": len(v),
            }
    learn["stats"]["dow"] = dow_stats


def record_local_discovery(learn: dict, hours_before: float, dow: int):
    """Record an umpire crew discovery to local learning file."""
    k = str(max(0, min(6, int(dow))))
    learn["discoveries_all"].append(hours_before)
    learn["discoveries_all"] = learn["discoveries_all"][-300:]
    lst = learn["discoveries_by_dow"].setdefault(k, [])
    lst.append(hours_before)
    learn["discoveries_by_dow"][k] = lst[-150:]
    update_local_stats(learn)
    save_learning(learn)


def choose_local_interval(hours_until: float, learn: dict, dow: int) -> Tuple[int, str]:
    """Local fallback interval selection (when no Supabase)."""
    sdow = learn.get("stats", {}).get("dow", {}).get(str(dow))
    sglob = learn.get("stats", {}).get("global", {})

    if sdow and sdow.get("n", 0) >= 5:
        median = sdow["median"]
        source = f"DOW-{dow}"
    else:
        median = sglob.get("median", 3.0)
        source = "Global"

    delta = abs(hours_until - median)

    if delta < 1.0:
        interval, band = BAND_VERY_CLOSE, "VERY_CLOSE"
    elif delta < 3.0:
        interval, band = BAND_CLOSE, "CLOSE"
    elif delta < 6.0:
        interval, band = BAND_NEAR, "NEAR"
    elif hours_until > median + 12.0:
        interval, band = BAND_TOO_EARLY, "TOO_EARLY"
    else:
        interval, band = BAND_MODERATE, "MODERATE"

    return interval, f"{band} ({source}: {median:.1f}h)"


# ═══════════════════════════════════════════════════════════════════
#  UMPIRE TRACKER
# ═══════════════════════════════════════════════════════════════════

UMPIRE_POSITIONS = ["Home Plate", "First Base", "Second Base", "Third Base"]
POSITION_KEYS = {"Home Plate": "HP", "First Base": "1B",
                 "Second Base": "2B", "Third Base": "3B"}


class UmpireTracker:
    """Tracks umpire crew assignments with signature-based change detection."""

    STATE_FILE = "umpire_tracker.json"

    def __init__(self):
        # DURABLE — see PitcherTracker for the full rationale. Empty state on a
        # restart means every crew reads as newly assigned and gets re-posted.
        snap = durable_state.load_tracker(self.STATE_FILE)
        self.posted = snap["posted"]              # game_pk → crew JSON signature
        self.game_details = snap["game_details"]  # game_pk → full game details dict
        self.daily_counts = snap["daily_counts"]  # date_str → count of games
        self.discovery_times = {}                 # not persisted: timing only

    def persist(self, force: bool = False) -> None:
        durable_state.save_tracker(self.STATE_FILE, self.posted,
                                   self.game_details, self.daily_counts,
                                   force=force)

    def is_new_crew(self, game_pk: int, crew: dict) -> bool:
        sig = json.dumps(crew, sort_keys=True)
        return self.posted.get(game_pk) != sig

    def record_crew(self, game_pk: int, crew: dict, details: dict):
        sig = json.dumps(crew, sort_keys=True)
        self.posted[game_pk] = sig
        self.game_details[game_pk] = details
        self.discovery_times[game_pk] = dt.datetime.now()

        date_str = details["date_str"]
        if crew.get("HP"):
            self.daily_counts[date_str] = self.daily_counts.get(date_str, 0) + 1
        self.persist()

    def get_stats_for_date(self, date_str: str,
                           all_games: list) -> Tuple[int, int, int]:
        """Returns (complete, partial, none) counts for a date."""
        complete = partial = none = 0
        for g in all_games:
            if g["date_str"] != date_str:
                continue
            if g["pk"] in self.game_details:
                crew = self.game_details[g["pk"]]["crew"]
                filled = sum(1 for pos in ["HP", "1B", "2B", "3B"] if crew.get(pos))
                if filled == 4:
                    complete += 1
                elif filled > 0:
                    partial += 1
                else:
                    none += 1
            else:
                none += 1
        return complete, partial, none


# ═══════════════════════════════════════════════════════════════════
#  SNAPSHOT SAVING
# ═══════════════════════════════════════════════════════════════════

def save_snapshot(game_pk: int, matchup: str,
                  game_time: Optional[dt.datetime],
                  crew: dict):
    """Save JSON snapshot of umpire crew discovery."""
    now = now_local()
    dstr = now.strftime("%Y-%m-%d")
    outdir = SNAP_DIR / dstr
    outdir.mkdir(parents=True, exist_ok=True)

    snap = {
        "timestamp": now.isoformat(),
        "game_pk": game_pk,
        "matchup": matchup,
        "game_time": game_time.isoformat() if game_time else None,
        "crew": crew,
        "discovery_time": now.strftime("%H:%M:%S"),
    }
    fname = outdir / f"ump_{now:%H%M%S}_{game_pk}.json"
    try:
        with open(fname, "w", encoding="utf-8") as f:
            json.dump(snap, f, indent=2)
    except Exception as e:
        log_err(f"Snapshot save failed: {e}")


# ═══════════════════════════════════════════════════════════════════
#  API PARSING
# ═══════════════════════════════════════════════════════════════════

def extract_umpire_crew(game_data: dict) -> dict:
    """Extract umpire crew from game data (hydrate=officials)."""
    crew = {"HP": None, "1B": None, "2B": None, "3B": None}
    officials = game_data.get("officials", [])
    for off in officials:
        role = off.get("officialType", "")
        name = off.get("official", {}).get("fullName", "")
        if role in POSITION_KEYS and name:
            crew[POSITION_KEYS[role]] = name
    return crew


def crew_has_any(crew: dict) -> bool:
    """Check if at least one umpire position is filled."""
    return any(crew.get(pos) for pos in ["HP", "1B", "2B", "3B"])


def crew_is_complete(crew: dict) -> bool:
    """Check if all 4 umpire positions are filled."""
    return all(crew.get(pos) for pos in ["HP", "1B", "2B", "3B"])


def sort_games(games: list) -> list:
    """Sort games chronologically by date then time."""
    def key(g):
        t = g.get("time")
        return (g.get("date_str", "9999"), t.timestamp() if t else 9999999999)
    return sorted(games, key=key)


# ═══════════════════════════════════════════════════════════════════
#  DISCORD EMBED BUILDERS
# ═══════════════════════════════════════════════════════════════════

def build_summary_embed(tracker: UmpireTracker, dates: list,
                        new_games: list, all_games: list,
                        next_interval: int, ml_info: str):
    """Build the summary embed showing overall progress."""
    total = len(all_games)
    with_crews = 0
    with_complete = 0
    games_by_date = {}

    for g in all_games:
        ds = g["date_str"]
        games_by_date.setdefault(ds, []).append(g)
        if g["pk"] in tracker.game_details:
            crew = tracker.game_details[g["pk"]]["crew"]
            if crew_has_any(crew):
                with_crews += 1
                if crew_is_complete(crew):
                    with_complete += 1

    pct = (with_crews / total * 100) if total > 0 else 0

    # Title + color
    is_first = with_crews == len(new_games) and len(new_games) > 0
    if is_first:
        title, color = "👨‍⚖️ First Umpire Crews Announced!", COLOR_FIRST
    elif with_crews == total and with_complete == total:
        title, color = "🏆 All Umpire Crews Complete!", COLOR_COMPLETE
    else:
        title, color = "📊 Umpire Crew Update", COLOR_UPDATE

    # Description
    dr = dates[0] if len(dates) == 1 else f"{dates[0]} to {dates[-1]}"
    desc = f"**Monitoring:** {dr}\n"
    desc += f"**Overall Progress:** {with_crews} of {total} games ({pct:.0f}%)"
    if new_games:
        desc += f"\n**New Announcements:** {len(new_games)}"

    # Per-date summary fields
    fields = []
    for ds in sorted(games_by_date):
        dg = games_by_date[ds]
        comp, part, none_ = tracker.get_stats_for_date(ds, all_games)
        parts = []
        if comp > 0:
            parts.append(f"✅ {comp} complete")
        if part > 0:
            parts.append(f"⚠️ {part} partial")
        if none_ > 0:
            parts.append(f"❌ {none_} TBD")
        val = " | ".join(parts) if parts else "No games"
        fields.append({
            "name": f"📅 {fmt_date_header(ds)}",
            "value": f"{len(dg)} games: {val}",
            "inline": False,
        })

    # Status field
    if with_crews == total and with_complete == total:
        fields.append({
            "name": "✅ All Set!",
            "value": f"All {total} games have umpire crews assigned!",
            "inline": False,
        })
    else:
        remaining = total - with_crews
        fields.append({
            "name": "⏳ Status",
            "value": (f"Waiting for {remaining} more crew assignments\n"
                      f"**Next check:** {next_interval // 60} minutes\n"
                      f"**ML:** {ml_info}"),
            "inline": False,
        })

    footer = (f"MLB Umpire Monitor | {len(new_games)} new | "
              f"Last check: {now_local():%H:%M}")

    return title, desc, color, fields, footer


def build_date_detail_embeds(new_games: list):
    """Build per-date detail embeds for newly discovered umpire crews."""
    sorted_g = sort_games(new_games)
    by_date = {}
    for g in sorted_g:
        by_date.setdefault(g["date_str"], []).append(g)

    embeds = []
    for ds in sorted(by_date):
        dg = by_date[ds]
        fdate = fmt_date_header(ds)
        all_fields = []

        for g in dg:
            crew = g["crew"]
            gt = fmt_time(g.get("time"))

            # Status emoji
            filled = sum(1 for pos in ["HP", "1B", "2B", "3B"] if crew.get(pos))
            if filled == 4:
                status = "✅"
            elif filled > 0:
                status = "⚠️"
            else:
                status = "❌"

            aa, ha = g.get("away_abbr", "?"), g.get("home_abbr", "?")

            crew_text = (
                f"**HP:** {crew.get('HP', 'TBD')}\n"
                f"**1B:** {crew.get('1B', 'TBD')}\n"
                f"**2B:** {crew.get('2B', 'TBD')}\n"
                f"**3B:** {crew.get('3B', 'TBD')}"
            )

            all_fields.append({
                "name": f"{status} {gt} — {aa} @ {ha}",
                "value": crew_text,
                "inline": True,
            })

        # Pagination (Discord max 25 fields, use 24 to be safe)
        chunks = [all_fields[i:i + 24] for i in range(0, len(all_fields), 24)]
        for idx, chunk in enumerate(chunks):
            if idx == 0:
                title = f"📅 {fdate} — Umpire Crews"
                desc = f"**{len(dg)}** new umpire crew assignment(s)"
            else:
                title = f"📅 {fdate} — Continued (Part {idx + 1})"
                desc = ""
            footer = f"Page {idx + 1} of {len(chunks)} | {fdate}"
            embeds.append((title, desc, COLOR_DATE, chunk, footer))

    return embeds


def build_consolidated_umpire_embed(tracker: UmpireTracker,
                                    all_games: list) -> List[tuple]:
    """Build a consolidated embed showing ALL games and their umpire assignments.

    Similar to the schedule monitor's consolidated text embed — one message
    with every game and its HP umpire (or TBD) listed.
    Returns a list of (title, desc, color, fields, footer) tuples
    (paginated if needed, Discord max 4096 chars in description).
    """
    sorted_g = sort_games(all_games)
    by_date = {}
    for g in sorted_g:
        by_date.setdefault(g["date_str"], []).append(g)

    # Build one text block per date — only include dates with at least
    # one crew assigned (skip entire days of TBD)
    sections = []
    total_assigned = 0
    total_games = 0

    for ds in sorted(by_date):
        dg = by_date[ds]
        date_lines = []
        date_assigned = 0

        for g in dg:
            gt = fmt_time(g.get("time"))
            aa = g.get("away_abbr", get_abbr(g.get("away", "?")))
            ha = g.get("home_abbr", get_abbr(g.get("home", "?")))

            if g["pk"] in tracker.game_details:
                crew = tracker.game_details[g["pk"]]["crew"]
                hp = crew.get("HP")
                if hp:
                    date_assigned += 1
                    crew_parts = []
                    for pos in ["HP", "1B", "2B", "3B"]:
                        name = crew.get(pos, "TBD")
                        crew_parts.append(f"{pos}: {name}")
                    crew_str = " | ".join(crew_parts)
                    date_lines.append(f"⚾ `{gt}` **{aa} @ {ha}**\n> {crew_str}")
                else:
                    date_lines.append(f"⏳ `{gt}` **{aa} @ {ha}** — TBD")
            else:
                date_lines.append(f"⏳ `{gt}` **{aa} @ {ha}** — TBD")

        # Skip entire date section if no crews assigned yet
        if date_assigned == 0:
            continue

        total_assigned += date_assigned
        total_games += len(dg)
        header = f"**{fmt_date_header(ds)}** ({date_assigned} of {len(dg)} assigned)"
        sections.append(header + "\n" + "\n".join(date_lines))

    # If nothing assigned anywhere, don't send the consolidated embed
    if not sections:
        return []

    full_text = "\n\n".join(sections)

    # Pagination: Discord description max is 4096 chars
    embeds = []
    if len(full_text) <= 3900:
        pct = (total_assigned / total_games * 100) if total_games else 0
        title = f"👨‍⚖️ Umpire Assignments — {total_assigned} of {total_games} ({pct:.0f}%)"
        footer = f"MLB Umpire Monitor | {now_local():%I:%M %p ET}"
        embeds.append((title, full_text, COLOR_DATE, None, footer))
    else:
        # Split by date sections
        chunk_text = ""
        page = 1
        for section in sections:
            if len(chunk_text) + len(section) + 2 > 3900:
                pct = (total_assigned / total_games * 100) if total_games else 0
                title = f"👨‍⚖️ Umpire Assignments (Page {page})"
                footer = f"MLB Umpire Monitor | {now_local():%I:%M %p ET}"
                embeds.append((title, chunk_text, COLOR_DATE, None, footer))
                chunk_text = section
                page += 1
            else:
                chunk_text = chunk_text + "\n\n" + section if chunk_text else section
        if chunk_text:
            pct = (total_assigned / total_games * 100) if total_games else 0
            title = f"👨‍⚖️ Umpire Assignments (Page {page}) — {total_assigned} of {total_games}"
            footer = f"MLB Umpire Monitor | {now_local():%I:%M %p ET}"
            embeds.append((title, chunk_text, COLOR_DATE, None, footer))

    return embeds


def send_umpire_updates(tracker: UmpireTracker, dates: list,
                        new_games: list, all_games: list,
                        next_interval: int, ml_info: str) -> bool:
    """Send summary + consolidated + detail embeds to Discord."""
    # Summary
    title, desc, color, fields, footer = build_summary_embed(
        tracker, dates, new_games, all_games, next_interval, ml_info
    )
    ok = post_discord_embed(title, desc, color, fields, footer)
    if not ok:
        log_err("Failed to send summary embed")
        return False

    # Consolidated embed — all games + umpires in one message
    time.sleep(0.5)
    consolidated = build_consolidated_umpire_embed(tracker, all_games)
    for i, (ct, cd, cc, cf, cft) in enumerate(consolidated):
        if i > 0:
            time.sleep(0.5)
        if not post_discord_embed(ct, cd, cc, cf, cft):
            log_err(f"Failed to send consolidated embed {i + 1}")
            ok = False
        time.sleep(0.5)

    # Detail embeds per date (individual game crew breakdowns)
    if new_games:
        detail_embeds = build_date_detail_embeds(new_games)
        for i, (t, d, c, f, ft) in enumerate(detail_embeds):
            if i > 0:
                time.sleep(0.5)
            if not post_discord_embed(t, d, c, f, ft):
                log_err(f"Failed to send detail embed {i + 1}")
                ok = False
            time.sleep(0.5)

    # Consolidated umpire graphic — TODAY only, skip if nothing assigned
    if HAS_CONSOLIDATED_GRAPHIC:
        try:
            today_str = now_local().strftime("%Y-%m-%d")
            today_games = []
            today_assigned = 0

            for g in sort_games(all_games):
                if g["date_str"] != today_str:
                    continue

                game_time = g.get("time")
                if game_time:
                    try:
                        ts = fmt_game_time(game_time)
                    except ValueError:
                        ts = game_time.strftime("%a %b %d \u2022 %I:%M %p ET")
                else:
                    ts = "TBD"

                if g["pk"] in tracker.game_details:
                    crew = tracker.game_details[g["pk"]]["crew"]
                else:
                    crew = {"HP": None, "1B": None, "2B": None, "3B": None}

                if crew.get("HP"):
                    today_assigned += 1

                today_games.append({
                    "away_name": g.get("away", g.get("away_team", "Away")),
                    "home_name": g.get("home", g.get("home_team", "Home")),
                    "away_abbr": g.get("away_abbr", "?"),
                    "home_abbr": g.get("home_abbr", "?"),
                    "away_team_id": g.get("away_team_id", 0),
                    "home_team_id": g.get("home_team_id", 0),
                    "time_str": ts,
                    "crew": crew,
                })

            # Only generate if at least one crew is assigned today
            if today_games and today_assigned > 0:
                cons_by_date = {today_str: today_games}
                png_path = generate_consolidated_umpire_card(cons_by_date)
                if png_path:
                    post_consolidated_umpire_graphic(
                        png_path, total_games=len(today_games),
                        assigned=today_assigned, games=today_games
                    )
                    log_ok(f"[GFX] Today's umpire card posted: "
                           f"{today_assigned} of {len(today_games)} assigned")
            else:
                log_info("[GFX] No umpire crews assigned today — skipping consolidated graphic")
            time.sleep(1)
        except Exception as e:
            log_err(f"[GFX] Consolidated umpire card failed: {e}")

    # Umpire crew card graphics (one per game)
    if HAS_GRAPHIC and new_games:
        for g in sort_games(new_games):
            crew = g.get("crew", {})
            if not crew_has_any(crew):
                continue
            try:
                game_time = g.get("time")
                if game_time:
                    try:
                        time_str = fmt_game_time(game_time)
                    except ValueError:
                        time_str = game_time.strftime("%a %b %d \u2022 %I:%M %p ET")
                else:
                    time_str = "TBD"

                card_info = {
                    "away_name": g.get("away_team", "Away"),
                    "home_name": g.get("home_team", "Home"),
                    "away_abbr": g.get("away_abbr", "AWY"),
                    "home_abbr": g.get("home_abbr", "HME"),
                    "away_team_id": g.get("away_team_id", 0),
                    "home_team_id": g.get("home_team_id", 0),
                    "time_str": time_str,
                    "crew": crew,
                }
                png_path = generate_umpire_card(card_info)
                if png_path:
                    post_umpire_graphic(png_path, card_info)
                    log_ok(f"[GFX] Umpire card posted: "
                           f"{g.get('away_abbr')} @ {g.get('home_abbr')}")
                time.sleep(1)
            except Exception as e:
                log_err(f"[GFX] Umpire card failed: {e}")

    return ok


# ═══════════════════════════════════════════════════════════════════
#  BATCH PROCESSING
# ═══════════════════════════════════════════════════════════════════

def process_games_batch(tracker: UmpireTracker, games: list,
                        learn: dict) -> list:
    """Process all games, return list of newly discovered umpire crew details."""
    new_found = []
    now = now_local()

    for g in sort_games(games):
        crew = extract_umpire_crew(g["raw"])
        if not crew_has_any(crew):
            continue

        if not tracker.is_new_crew(g["pk"], crew):
            continue

        # Skip finished games
        abstract = g.get("status", "")
        if abstract == "Final":
            continue

        details = {
            "pk": g["pk"],
            "matchup": g["matchup"],
            "away_team": g["away"],
            "home_team": g["home"],
            "away_abbr": g["away_abbr"],
            "home_abbr": g["home_abbr"],
            "away_team_id": g.get("away_team_id", 0),
            "home_team_id": g.get("home_team_id", 0),
            "time": g["time"],
            "crew": crew,
            "date_str": g["date_str"],
        }
        tracker.record_crew(g["pk"], crew, details)
        new_found.append(details)

        # Snapshot
        save_snapshot(g["pk"], g["matchup"], g["time"], crew)

        # ML learning
        if g["time"]:
            hrs = (g["time"] - now).total_seconds() / 3600.0
            if hrs > 0:
                record_local_discovery(learn, hrs, g["time"].weekday())

                # Supabase ML sample
                if HAS_SUPABASE and _db:
                    try:
                        _db.record_sample(
                            "umpire", str(g["pk"]),
                            g["away_abbr"], hours_before=hrs,
                            game_date=g["date_str"],
                        )
                    except Exception:
                        pass

                # Supabase live umpire data
                if HAS_SUPABASE and _db:
                    try:
                        _db.upsert_live_umpire(
                            str(g["pk"]),
                            hp=crew.get("HP", ""),
                            first=crew.get("1B", ""),
                            second=crew.get("2B", ""),
                            third=crew.get("3B", ""),
                        )
                    except Exception:
                        pass

        # Console log
        hp = crew.get("HP", "TBD")
        emoji = "✓" if crew_is_complete(crew) else "⚠"
        log_ok(f"{emoji} {g['date_str']} {g['away_abbr']} @ {g['home_abbr']}: "
               f"HP={hp}")

    return new_found


# ═══════════════════════════════════════════════════════════════════
#  MAIN LOOP
# ═══════════════════════════════════════════════════════════════════

def main():
    print(f"\n{C.HEADER}{'=' * 60}{C.RESET}")
    print(f"{C.HEADER}  {SCRIPT_NAME} v{SCRIPT_VERSION}{C.RESET}")
    print(f"{C.HEADER}  Supabase: {'Connected' if HAS_SUPABASE else 'Unavailable (local fallback)'}{C.RESET}")
    print(f"{C.HEADER}  Graphics: {'Enabled' if HAS_GRAPHIC else 'Disabled (mlb_umpire_daily not found)'}{C.RESET}")
    print(f"{C.HEADER}{'=' * 60}{C.RESET}\n")

    tracker = UmpireTracker()
    learn = load_learning()
    update_local_stats(learn)

    gstats = learn["stats"].get("global", {})
    log_info(f"Local ML: median={gstats.get('median', 3.0):.1f}h, n={gstats.get('n', 0)}")

    # Startup embed
    fields = [
        {"name": "📊 ML Learning",
         "value": (f"**Median:** {gstats.get('median', 3.0):.1f}h before games\n"
                   f"**Samples:** {gstats.get('n', 0)}\n"
                   f"**Supabase:** {'✅ Connected' if HAS_SUPABASE else '❌ Local only'}"),
         "inline": True},
        {"name": "⚙️ Strategy",
         "value": (f"Scanning up to {MAX_DAYS_AHEAD} days ahead\n"
                   "Adaptive ML polling\n"
                   "Per-matchup crew embeds"),
         "inline": True},
    ]
    post_discord_embed(
        "🚀 MLB Umpire Monitor Started",
        f"Version {SCRIPT_VERSION} — Tracking umpire crew assignments",
        COLOR_INFO, fields,
        "Monitoring continuously"
    )

    check_count = 0
    last_heartbeat = time.time()
    supabase_refresh_counter = 0

    while True:
        try:
            check_count += 1
            now = now_local()

            # Heartbeat
            if time.time() - last_heartbeat >= CONSOLE_HEARTBEAT_SEC:
                last_heartbeat = time.time()
                print(f"{C.GRAY}[{now:%I:%M:%S %p}] heartbeat | "
                      f"checks={check_count} | tracked={len(tracker.posted)}{C.RESET}",
                      flush=True)

            log_info(f"Check #{check_count}")

            # ── Refresh Supabase stats every 10 checks ──
            supabase_refresh_counter += 1
            if HAS_SUPABASE and _db and supabase_refresh_counter >= 10:
                supabase_refresh_counter = 0
                try:
                    _db.refresh_stats("umpire")
                except Exception:
                    pass

            # ── Scan dates ──
            dates_checked = []
            all_games = []
            consecutive_empty = 0

            log_info("Scanning future dates for umpire assignments...")

            for days_ahead in range(MAX_DAYS_AHEAD):
                check_date = now + dt.timedelta(days=days_ahead)
                date_str = check_date.strftime("%Y-%m-%d")

                sched = api_get(
                    f"https://statsapi.mlb.com/api/v1/schedule"
                    f"?sportId=1&date={date_str}&hydrate=officials"
                )
                if not sched:
                    consecutive_empty += 1
                    if consecutive_empty >= 3:
                        log_info("No data for 3 consecutive days, stopping scan")
                        break
                    continue

                has_games = False
                date_ump_count = 0

                for d in sched.get("dates", []):
                    for g in d.get("games", []):
                        pk = g.get("gamePk")
                        if not isinstance(pk, int):
                            continue

                        # Skip finished games
                        abstract = g.get("status", {}).get("abstractGameState", "")
                        if abstract == "Final":
                            continue

                        has_games = True
                        teams = g.get("teams", {})
                        away = teams.get("away", {}).get("team", {}).get("name", "Away")
                        home = teams.get("home", {}).get("team", {}).get("name", "Home")
                        game_time = parse_game_time(g.get("gameDate", ""))

                        # Check for umpires
                        officials = g.get("officials", [])
                        has_officials = any(
                            off.get("officialType") in POSITION_KEYS
                            and off.get("official", {}).get("fullName")
                            for off in officials
                        )
                        if has_officials:
                            date_ump_count += 1

                        all_games.append({
                            "pk": pk,
                            "away": away,
                            "home": home,
                            "away_abbr": get_abbr(away),
                            "home_abbr": get_abbr(home),
                            "away_team_id": teams.get("away", {}).get("team", {}).get("id", 0),
                            "home_team_id": teams.get("home", {}).get("team", {}).get("id", 0),
                            "time": game_time,
                            "matchup": f"{away} @ {home}",
                            "date_str": date_str,
                            "status": abstract,
                            "raw": g,
                        })

                if has_games:
                    dates_checked.append(date_str)
                    consecutive_empty = 0
                    log_info(f"  {date_str}: {date_ump_count} crew(s)")
                else:
                    consecutive_empty += 1

            if not all_games:
                if "--once" in sys.argv[1:]:
                    log_info("One-shot (--once) cycle complete (no games found); exiting 0")
                    break
                log_info(f"No games found, sleeping {DEFAULT_IDLE}s")
                time.sleep(DEFAULT_IDLE)
                continue

            all_games = sort_games(all_games)
            log_info(f"Games: {len(all_games)} | Days: {len(dates_checked)} | "
                     f"Range: {dates_checked[0]} to {dates_checked[-1]}")

            # ── Process batch ──
            new_found = process_games_batch(tracker, all_games, learn)

            # ── Send Discord updates ──
            if new_found:
                log_ok(f"Found {len(new_found)} new umpire crew assignment(s)!")

                # Determine next interval for display in embed
                future = [g for g in all_games if g["time"] and g["time"] > now]
                if future:
                    nxt = min(future, key=lambda x: x["time"])
                    hrs = (nxt["time"] - now).total_seconds() / 3600.0
                    if HAS_SUPABASE and _db:
                        display_interval = _db.get_adaptive_interval("umpire", hrs)
                        ml_info_str = f"Supabase ML ({hrs:.1f}h until game)"
                    else:
                        display_interval, ml_info_str = choose_local_interval(
                            hrs, learn, nxt["time"].weekday()
                        )
                else:
                    display_interval = DEFAULT_IDLE
                    ml_info_str = "No future games"

                if send_umpire_updates(tracker, dates_checked, new_found,
                                       all_games, display_interval, ml_info_str):
                    log_ok(f"Discord: {len(new_found)} new crew(s) posted")
                else:
                    log_err("Some Discord posts failed")
            else:
                log_info("No new umpire crew assignments")

            # ── Compute sleep interval ──
            future = [g for g in all_games if g["time"] and g["time"] > now]
            incomplete = []
            for g in future:
                if g["pk"] not in tracker.posted:
                    incomplete.append(g)
                else:
                    det = tracker.game_details.get(g["pk"])
                    if det and not crew_is_complete(det["crew"]):
                        incomplete.append(g)

            if not incomplete:
                interval = DEFAULT_IDLE
                log_info("All games have complete crews (or no future games)")
            else:
                nxt = min(incomplete, key=lambda x: x["time"])
                hrs = (nxt["time"] - now).total_seconds() / 3600.0

                if HAS_SUPABASE and _db:
                    interval = _db.get_adaptive_interval("umpire", hrs)
                    band_info = f"Supabase ML ({hrs:.1f}h)"
                else:
                    interval, band_info = choose_local_interval(
                        hrs, learn, nxt["time"].weekday()
                    )

                log_info(f"Next incomplete: {nxt['away_abbr']} @ {nxt['home_abbr']} "
                         f"({nxt['date_str']} {fmt_time(nxt['time'])})")
                log_info(f"Hours until: {hrs:.1f} | ML: {band_info}")

            # ── Status summary ──
            comp = part = none_ = 0
            for g in all_games:
                if g["pk"] in tracker.game_details:
                    crew = tracker.game_details[g["pk"]]["crew"]
                    if crew_is_complete(crew):
                        comp += 1
                    elif crew_has_any(crew):
                        part += 1
                    else:
                        none_ += 1
                else:
                    none_ += 1
            total = len(all_games)
            log_info(f"Status: ✅ {comp} of {total} complete, "
                     f"⚠ {part} of {total} partial, ❌ {none_} of {total} TBD")

            log_info(f"Next check in {interval}s ({interval // 60}m)")
            if "--once" in sys.argv[1:]:
                log_info("One-shot (--once) cycle complete; exiting 0")
                break
            time.sleep(interval)

        except KeyboardInterrupt:
            log_warn("Shutdown requested")
            post_discord_embed(
                "🛑 MLB Umpire Monitor Stopped",
                "Monitoring stopped by user",
                COLOR_ERROR, footer="Manual shutdown"
            )
            break
        except Exception as e:
            log_err(f"Main loop error: {e}")
            import traceback
            traceback.print_exc()
            post_discord_embed(
                "💥 MLB Umpire Monitor Error",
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
        import traceback
        ts = dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n[{ts}] [FATAL] Umpire Monitor crashed during startup: {e}", flush=True)
        traceback.print_exc()
        try:
            post_discord_embed(
                "🚨 Umpire Monitor FATAL CRASH",
                f"Process crashed during startup/initialization:\n```{str(e)[:300]}```",
                COLOR_ERROR, footer="Process will be restarted by coordinator"
            )
        except Exception:
            pass
        sys.exit(1)
