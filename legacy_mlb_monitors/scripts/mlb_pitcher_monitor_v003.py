#!/usr/bin/env python3
"""
MLB Probable Pitcher Monitor v003
Tracks probable pitcher announcements with ML-optimized adaptive polling.
Scans multiple days ahead, posts rich Discord embeds, saves snapshots,
records ML learning samples to local JSON + Supabase.
"""

SCRIPT_VERSION = "003"
SCRIPT_NAME = "MLB Probable Pitcher Monitor"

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
SNAP_DIR = RUNTIME_DIR / "pitcher_snapshots"
LEARN_PATH = RUNTIME_DIR / "pitcher_learning.json"
LOG_DIR = BASE_DIR / "data" / "logs"

RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
SNAP_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

# Discord webhook (from environment)
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_MLB_PROBABLE_PITCHERS", "")

# Scanning
MAX_DAYS_AHEAD = 14
CONSOLE_HEARTBEAT_SEC = 3600

# Local fallback polling bands (when Supabase unavailable)
BAND_VERY_CLOSE = 900       # |delta| < 2h from median → 15 min
BAND_CLOSE = 1800            # |delta| < 6h → 30 min
BAND_NEAR = 3600             # |delta| < 12h → 1 hour
BAND_MODERATE = 7200         # default → 2 hours
BAND_TOO_EARLY = 14400       # far before median → 4 hours
DEFAULT_IDLE = 3600           # no future games → 1 hour

# Discord embed colors
COLOR_FIRST = 0x00FF00        # Green — first pitchers announced
COLOR_UPDATE = 0x3498DB       # Blue — updates
COLOR_COMPLETE = 0xFFD700     # Gold — all pitchers set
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

# Pitcher graphic generator (optional)
HAS_GRAPHIC = False
try:
    from mlb_pitcher_daily import generate_pitcher_card, post_pitcher_graphic
    HAS_GRAPHIC = True
except ImportError as e:
    print(f"[WARN] mlb_pitcher_daily not importable: {e} — pitcher graphics disabled")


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
        log_file = LOG_DIR / "pitcher_monitor.log"
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def log_info(msg):
    ts = dt.datetime.utcnow().strftime("%H:%M:%S")
    if VERBOSE:
        print(f"{C.CYAN}{SYM['info']} [{ts}] {msg}{C.RESET}", flush=True)
    _log_to_file(f"INFO  {msg}")

def log_ok(msg):
    ts = dt.datetime.utcnow().strftime("%H:%M:%S")
    print(f"{C.GREEN}{SYM['ok']} [{ts}] {msg}{C.RESET}", flush=True)
    _log_to_file(f"OK    {msg}")

def log_warn(msg):
    ts = dt.datetime.utcnow().strftime("%H:%M:%S")
    print(f"{C.YELLOW}{SYM['warn']} [{ts}] {msg}{C.RESET}", flush=True)
    _log_to_file(f"WARN  {msg}")

def log_err(msg):
    ts = dt.datetime.utcnow().strftime("%H:%M:%S")
    print(f"{C.RED}{SYM['err']} [{ts}] {msg}{C.RESET}", flush=True)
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
                    log_post("pitcher_monitor", "#probable-pitchers", "text_embed",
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
        data["stats"]["global"] = {"median": 36.0, "stdev": 12.0, "n": 0}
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
        std = statistics.stdev(vals) if n > 2 else 6.0
    elif n == 1:
        med, std = vals[0], 6.0
    else:
        med, std = 36.0, 12.0
    learn["stats"]["global"] = {"median": med, "stdev": std, "n": n}

    # Per-DOW stats
    dow_stats = {}
    for k, v_list in learn["discoveries_by_dow"].items():
        v = [x for x in v_list if isinstance(x, (int, float))]
        if len(v) >= 2:
            dow_stats[k] = {
                "median": statistics.median(v),
                "stdev": statistics.stdev(v) if len(v) > 2 else 6.0,
                "n": len(v),
            }
    learn["stats"]["dow"] = dow_stats


def record_local_discovery(learn: dict, hours_before: float, dow: int):
    """Record a pitcher discovery to local learning file."""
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
        median = sglob.get("median", 36.0)
        source = "Global"

    delta = abs(hours_until - median)

    if delta < 2.0:
        interval, band = BAND_VERY_CLOSE, "VERY_CLOSE"
    elif delta < 6.0:
        interval, band = BAND_CLOSE, "CLOSE"
    elif delta < 12.0:
        interval, band = BAND_NEAR, "NEAR"
    elif hours_until > median + 24.0:
        interval, band = BAND_TOO_EARLY, "TOO_EARLY"
    else:
        interval, band = BAND_MODERATE, "MODERATE"

    return interval, f"{band} ({source}: {median:.1f}h)"


# ═══════════════════════════════════════════════════════════════════
#  PITCHER TRACKER
# ═══════════════════════════════════════════════════════════════════

class PitcherTracker:
    """Tracks pitcher announcements with signature-based change detection."""

    STATE_FILE = "pitcher_tracker.json"

    def __init__(self):
        # DURABLE. These four dicts used to be created empty on every
        # construction. The Space filesystem is ephemeral, so every deploy,
        # sleep/wake and crash-restart wiped them — and an empty `posted` means
        # every game on the slate reads as new, so the whole slate was
        # re-announced to Discord. That was the spam.
        snap = durable_state.load_tracker(self.STATE_FILE)
        self.posted = snap["posted"]              # game_pk → pitcher JSON signature
        self.game_details = snap["game_details"]  # game_pk → full game details dict
        self.daily_counts = snap["daily_counts"]  # date_str → count of games
        self.discovery_times = {}                 # not persisted: timing only

    def persist(self, force: bool = False) -> None:
        durable_state.save_tracker(self.STATE_FILE, self.posted,
                                   self.game_details, self.daily_counts,
                                   force=force)

    def is_new_pitchers(self, game_pk: int, pitchers: dict) -> bool:
        sig = json.dumps(pitchers, sort_keys=True, default=str)
        return self.posted.get(game_pk) != sig

    def record_pitchers(self, game_pk: int, pitchers: dict, details: dict):
        sig = json.dumps(pitchers, sort_keys=True, default=str)
        self.posted[game_pk] = sig
        self.game_details[game_pk] = details
        self.discovery_times[game_pk] = dt.datetime.now()

        date_str = details["date_str"]
        if pitchers.get("away") or pitchers.get("home"):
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
                p = self.game_details[g["pk"]]["pitchers"]
                if p.get("away") and p.get("home"):
                    complete += 1
                elif p.get("away") or p.get("home"):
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
                  pitchers: dict):
    """Save JSON snapshot of pitcher discovery."""
    now = now_local()
    dstr = now.strftime("%Y-%m-%d")
    outdir = SNAP_DIR / dstr
    outdir.mkdir(parents=True, exist_ok=True)

    snap = {
        "timestamp": now.isoformat(),
        "game_pk": game_pk,
        "matchup": matchup,
        "game_time": game_time.isoformat() if game_time else None,
        "pitchers": pitchers,
        "discovery_time": now.strftime("%H:%M:%S"),
    }
    fname = outdir / f"pitch_{now:%H%M%S}_{game_pk}.json"
    try:
        with open(fname, "w", encoding="utf-8") as f:
            json.dump(snap, f, indent=2)
    except Exception as e:
        log_err(f"Snapshot save failed: {e}")


# ═══════════════════════════════════════════════════════════════════
#  API PARSING
# ═══════════════════════════════════════════════════════════════════

def extract_pitchers(game_data: dict) -> dict:
    """Extract probable pitchers from game data."""
    pitchers = {"away": None, "home": None}
    teams = game_data.get("teams", {})
    for side in ("away", "home"):
        pp = teams.get(side, {}).get("probablePitcher")
        if pp:
            pitchers[side] = {
                "id": pp.get("id"),
                "name": pp.get("fullName"),
            }
    return pitchers


def sort_games(games: list) -> list:
    """Sort games chronologically by date then time."""
    def key(g):
        t = g.get("time")
        return (g.get("date_str", "9999"), t.timestamp() if t else 9999999999)
    return sorted(games, key=key)


# ═══════════════════════════════════════════════════════════════════
#  DISCORD EMBED BUILDERS
# ═══════════════════════════════════════════════════════════════════

def build_summary_embed(tracker: PitcherTracker, dates: list,
                        new_games: list, all_games: list,
                        next_interval: int, ml_info: str):
    """Build the summary embed showing overall progress."""
    total = len(all_games)
    with_pitchers = 0
    with_complete = 0
    games_by_date = {}

    for g in all_games:
        ds = g["date_str"]
        games_by_date.setdefault(ds, []).append(g)
        if g["pk"] in tracker.game_details:
            p = tracker.game_details[g["pk"]]["pitchers"]
            if p.get("away") or p.get("home"):
                with_pitchers += 1
                if p.get("away") and p.get("home"):
                    with_complete += 1

    pct = (with_pitchers / total * 100) if total > 0 else 0

    # Title + color
    is_first = with_pitchers == len(new_games) and len(new_games) > 0
    if is_first:
        title, color = "⚾ First Pitchers Announced!", COLOR_FIRST
    elif with_pitchers == total and with_complete == total:
        title, color = "🏆 All Pitchers Complete!", COLOR_COMPLETE
    else:
        title, color = "📊 Pitcher Update", COLOR_UPDATE

    # Description
    dr = dates[0] if len(dates) == 1 else f"{dates[0]} to {dates[-1]}"
    desc = f"**Monitoring:** {dr}\n"
    desc += f"**Overall Progress:** {with_pitchers} of {total} games ({pct:.0f}%)"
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
    if with_pitchers == total and with_complete == total:
        fields.append({
            "name": "✅ All Set!",
            "value": f"All {total} games have probable pitchers!",
            "inline": False,
        })
    else:
        remaining = total - with_pitchers
        fields.append({
            "name": "⏳ Status",
            "value": (f"Waiting for {remaining} more announcements\n"
                      f"**Next check:** {next_interval // 60} minutes\n"
                      f"**ML:** {ml_info}"),
            "inline": False,
        })

    footer = (f"MLB Pitcher Monitor | {len(new_games)} new | "
              f"Last check: {now_local():%H:%M}")

    return title, desc, color, fields, footer


def build_date_detail_embeds(new_games: list):
    """Build per-date detail embeds for newly discovered pitchers."""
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
            p = g["pitchers"]
            away_p = p["away"]["name"] if p.get("away") else "TBD"
            home_p = p["home"]["name"] if p.get("home") else "TBD"
            gt = fmt_time(g.get("time"))

            if p.get("away") and p.get("home"):
                status = "✅"
            elif p.get("away") or p.get("home"):
                status = "⚠️"
            else:
                status = "❌"

            aa, ha = g.get("away_abbr", "?"), g.get("home_abbr", "?")
            all_fields.append({
                "name": f"{status} {gt} — {aa} @ {ha}",
                "value": f"**{aa}:** {away_p}\n**{ha}:** {home_p}",
                "inline": True,
            })

        # Pagination (Discord max 25 fields, use 24 to be safe)
        chunks = [all_fields[i:i + 24] for i in range(0, len(all_fields), 24)]
        for idx, chunk in enumerate(chunks):
            if idx == 0:
                title = f"📅 {fdate} — Pitcher Announcements"
                desc = f"**{len(dg)}** new pitcher announcement(s)"
            else:
                title = f"📅 {fdate} — Continued (Part {idx + 1})"
                desc = ""
            footer = f"Page {idx + 1} of {len(chunks)} | {fdate}"
            embeds.append((title, desc, COLOR_DATE, chunk, footer))

    return embeds


def send_pitcher_updates(tracker: PitcherTracker, dates: list,
                         new_games: list, all_games: list,
                         next_interval: int, ml_info: str) -> bool:
    """Send summary + detail embeds to Discord."""
    # Summary
    title, desc, color, fields, footer = build_summary_embed(
        tracker, dates, new_games, all_games, next_interval, ml_info
    )
    ok = post_discord_embed(title, desc, color, fields, footer)
    if not ok:
        log_err("Failed to send summary embed")
        return False

    # Detail embeds per date
    if new_games:
        detail_embeds = build_date_detail_embeds(new_games)
        for i, (t, d, c, f, ft) in enumerate(detail_embeds):
            if i > 0:
                time.sleep(0.5)
            if not post_discord_embed(t, d, c, f, ft):
                log_err(f"Failed to send detail embed {i + 1}")
                ok = False
            time.sleep(0.5)

    # Pitcher matchup card graphics (one per game)
    if HAS_GRAPHIC and new_games:
        for g in sort_games(new_games):
            pitchers = g.get("pitchers", {})
            if not (pitchers.get("away") or pitchers.get("home")):
                continue
            try:
                game_time = g.get("time")
                if game_time:
                    time_str = fmt_game_time(game_time)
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
                    "pitchers": pitchers,
                }
                png_path = generate_pitcher_card(card_info)
                if png_path:
                    post_pitcher_graphic(png_path, card_info)
                    log_ok(f"[GFX] Pitcher card posted: "
                           f"{g.get('away_abbr')} @ {g.get('home_abbr')}")
                time.sleep(1)
            except Exception as e:
                log_err(f"[GFX] Pitcher card failed: {e}")

    return ok


# ═══════════════════════════════════════════════════════════════════
#  BATCH PROCESSING
# ═══════════════════════════════════════════════════════════════════

def process_games_batch(tracker: PitcherTracker, games: list,
                        learn: dict) -> list:
    """Process all games, return list of newly discovered pitcher details."""
    new_found = []
    now = now_local()

    for g in sort_games(games):
        pitchers = extract_pitchers(g["raw"])
        if not (pitchers.get("away") or pitchers.get("home")):
            continue

        if not tracker.is_new_pitchers(g["pk"], pitchers):
            continue

        details = {
            "pk": g["pk"],
            "matchup": g["matchup"],
            "away_team": g["away"],
            "home_team": g["home"],
            "away_abbr": g["away_abbr"],
            "home_abbr": g["home_abbr"],
            # ASSET PREFLIGHT FIX 2026-08-13 (part 2 of 2 — the one that matters).
            # This dict, not all_games, is what reaches the graphic. new_found ->
            # new_games -> line 618's card_info, which reads g.get("away_team_id", 0).
            # `details` dropped the ids, so card_info got 0 and the preflight blocked
            # every pitcher card. Adding the ids to all_games (line 825) was necessary
            # but not sufficient: it puts them into `g`, and this line carries them
            # through. Miss either one and the graphic is blocked with missing_team_id.
            "away_team_id": g.get("away_team_id", 0),
            "home_team_id": g.get("home_team_id", 0),
            "time": g["time"],
            "pitchers": pitchers,
            "date_str": g["date_str"],
        }
        tracker.record_pitchers(g["pk"], pitchers, details)
        new_found.append(details)

        # Snapshot
        save_snapshot(g["pk"], g["matchup"], g["time"], pitchers)

        # ML learning
        if g["time"]:
            hrs = (g["time"] - now).total_seconds() / 3600.0
            if hrs > 0:
                record_local_discovery(learn, hrs, g["time"].weekday())

                # Supabase ML sample
                if HAS_SUPABASE and _db:
                    try:
                        _db.record_sample(
                            "pitcher", str(g["pk"]),
                            g["away_abbr"], hours_before=hrs,
                            game_date=g["date_str"],
                        )
                    except Exception:
                        pass

                # Supabase live pitcher data
                if HAS_SUPABASE and _db:
                    try:
                        away_name = pitchers["away"]["name"] if pitchers.get("away") else "TBD"
                        home_name = pitchers["home"]["name"] if pitchers.get("home") else "TBD"
                        _db.upsert_live_pitcher(
                            str(g["pk"]), home_name, away_name
                        )
                    except Exception:
                        pass

        # Console log
        away_n = pitchers["away"]["name"] if pitchers.get("away") else "TBD"
        home_n = pitchers["home"]["name"] if pitchers.get("home") else "TBD"
        emoji = "✓" if pitchers.get("away") and pitchers.get("home") else "⚠"
        log_ok(f"{emoji} {g['date_str']} {g['away_abbr']} @ {g['home_abbr']}: "
               f"{away_n} vs {home_n}")

    return new_found


# ═══════════════════════════════════════════════════════════════════
#  MAIN LOOP
# ═══════════════════════════════════════════════════════════════════

def main():
    print(f"\n{C.HEADER}{'=' * 60}{C.RESET}")
    print(f"{C.HEADER}  {SCRIPT_NAME} v{SCRIPT_VERSION}{C.RESET}")
    print(f"{C.HEADER}  Supabase: {'Connected' if HAS_SUPABASE else 'Unavailable (local fallback)'}{C.RESET}")
    print(f"{C.HEADER}  Graphics: {'Enabled' if HAS_GRAPHIC else 'Disabled (mlb_pitcher_daily not found)'}{C.RESET}")
    print(f"{C.HEADER}{'=' * 60}{C.RESET}\n")

    tracker = PitcherTracker()
    learn = load_learning()
    update_local_stats(learn)

    gstats = learn["stats"].get("global", {})
    log_info(f"Local ML: median={gstats.get('median', 36.0):.1f}h, n={gstats.get('n', 0)}")

    # Startup embed
    fields = [
        {"name": "📊 ML Learning",
         "value": (f"**Median:** {gstats.get('median', 36.0):.1f}h before games\n"
                   f"**Samples:** {gstats.get('n', 0)}\n"
                   f"**Supabase:** {'✅ Connected' if HAS_SUPABASE else '❌ Local only'}"),
         "inline": True},
        {"name": "⚙️ Strategy",
         "value": (f"Scanning up to {MAX_DAYS_AHEAD} days ahead\n"
                   "Adaptive ML polling\n"
                   "Per-matchup embeds"),
         "inline": True},
    ]
    post_discord_embed(
        "🚀 MLB Pitcher Monitor Started",
        f"Version {SCRIPT_VERSION} — Tracking probable pitcher announcements",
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
                    _db.refresh_stats("pitcher")
                except Exception:
                    pass

            # ── Scan dates ──
            dates_checked = []
            all_games = []
            consecutive_empty = 0
            total_pitchers_found = 0

            log_info("Scanning future dates for probable pitchers...")

            for days_ahead in range(MAX_DAYS_AHEAD):
                check_date = now + dt.timedelta(days=days_ahead)
                date_str = check_date.strftime("%Y-%m-%d")

                sched = api_get(
                    f"https://statsapi.mlb.com/api/v1/schedule"
                    f"?sportId=1&date={date_str}&hydrate=probablePitcher"
                )
                if not sched:
                    consecutive_empty += 1
                    if consecutive_empty >= 3:
                        log_info("No data for 3 consecutive days, stopping scan")
                        break
                    continue

                has_games = False
                has_pitchers = False
                date_pitcher_count = 0

                for d in sched.get("dates", []):
                    for g in d.get("games", []):
                        pk = g.get("gamePk")
                        if not isinstance(pk, int):
                            continue

                        has_games = True
                        teams = g.get("teams", {})

                        # Check for pitchers
                        has_a = teams.get("away", {}).get("probablePitcher") is not None
                        has_h = teams.get("home", {}).get("probablePitcher") is not None
                        if has_a or has_h:
                            has_pitchers = True
                            date_pitcher_count += 1
                            total_pitchers_found += 1

                        away = teams.get("away", {}).get("team", {}).get("name", "Away")
                        home = teams.get("home", {}).get("team", {}).get("name", "Home")
                        game_time = parse_game_time(g.get("gameDate", ""))

                        all_games.append({
                            "pk": pk,
                            "away": away,
                            "home": home,
                            "away_abbr": get_abbr(away),
                            "home_abbr": get_abbr(home),
                            # ASSET PREFLIGHT FIX 2026-08-13.
                            # These were never set here, so build_date_detail_embeds'
                            # `g.get("away_team_id", 0)` read a key that did not exist and
                            # defaulted to 0. The preflight then correctly refused to post
                            # (missing_team_id -> unknown_team_id -> asset_receipt_not_pass)
                            # and alerted Discord on every single game, every run.
                            # The ids were always present in this very response — the same
                            # `teams` dict two lines above supplies the names. This is the
                            # idiom already used correctly in
                            # mlb_umpire_monitor_v003.py:1029.
                            "away_team_id": teams.get("away", {}).get("team", {}).get("id", 0),
                            "home_team_id": teams.get("home", {}).get("team", {}).get("id", 0),
                            "time": game_time,
                            "matchup": f"{away} @ {home}",
                            "date_str": date_str,
                            "raw": g,
                        })

                if has_games:
                    dates_checked.append(date_str)
                    consecutive_empty = 0
                    log_info(f"  {date_str}: {date_pitcher_count} pitcher(s)")
                else:
                    consecutive_empty += 1

                # Stop if no pitchers for 2+ consecutive days (after finding some)
                if not has_pitchers and days_ahead > 2 and total_pitchers_found > 0:
                    consecutive_empty += 1
                    if consecutive_empty >= 2:
                        log_info(f"No pitchers for 2 consecutive days, stopping at {date_str}")
                        break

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
                log_ok(f"Found {len(new_found)} new pitcher announcement(s)!")

                # Determine next interval for display in embed
                future = [g for g in all_games if g["time"] and g["time"] > now]
                if future:
                    nxt = min(future, key=lambda x: x["time"])
                    hrs = (nxt["time"] - now).total_seconds() / 3600.0
                    if HAS_SUPABASE and _db:
                        display_interval = _db.get_adaptive_interval("pitcher", hrs)
                        ml_info_str = f"Supabase ML ({hrs:.1f}h until game)"
                    else:
                        display_interval, ml_info_str = choose_local_interval(
                            hrs, learn, nxt["time"].weekday()
                        )
                else:
                    display_interval = DEFAULT_IDLE
                    ml_info_str = "No future games"

                if send_pitcher_updates(tracker, dates_checked, new_found,
                                        all_games, display_interval, ml_info_str):
                    log_ok(f"Discord: {len(new_found)} new pitcher(s) posted")
                else:
                    log_err("Some Discord posts failed")
            else:
                log_info("No new pitcher announcements")

            # ── Compute sleep interval ──
            future = [g for g in all_games if g["time"] and g["time"] > now]
            incomplete = []
            for g in future:
                if g["pk"] not in tracker.posted:
                    incomplete.append(g)
                else:
                    det = tracker.game_details.get(g["pk"])
                    if det and not (det["pitchers"].get("away") and
                                    det["pitchers"].get("home")):
                        incomplete.append(g)

            if not incomplete:
                interval = DEFAULT_IDLE
                log_info("All games have complete pitchers (or no future games)")
            else:
                nxt = min(incomplete, key=lambda x: x["time"])
                hrs = (nxt["time"] - now).total_seconds() / 3600.0

                if HAS_SUPABASE and _db:
                    interval = _db.get_adaptive_interval("pitcher", hrs)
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
                    p = tracker.game_details[g["pk"]]["pitchers"]
                    if p.get("away") and p.get("home"):
                        comp += 1
                    elif p.get("away") or p.get("home"):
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
                "🛑 MLB Pitcher Monitor Stopped",
                "Monitoring stopped by user",
                COLOR_ERROR, footer="Manual shutdown"
            )
            break
        except Exception as e:
            log_err(f"Main loop error: {e}")
            import traceback
            traceback.print_exc()
            post_discord_embed(
                "💥 MLB Pitcher Monitor Error",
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
        print(f"\n[{ts}] [FATAL] Pitcher Monitor crashed during startup: {e}", flush=True)
        traceback.print_exc()
        try:
            post_discord_embed(
                "🚨 Pitcher Monitor FATAL CRASH",
                f"Process crashed during startup/initialization:\n```{str(e)[:300]}```",
                COLOR_ERROR, footer="Process will be restarted by coordinator"
            )
        except Exception:
            pass
        sys.exit(1)
