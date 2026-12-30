"""Shared data, formatting and conference logic for the NFL season-leader graphics.

Reads exactly the artifacts the dashboard reads, so a graphic and the NFL stats
module can never disagree: `nfl-stats/data/catalog.json` (labels, groups, agg,
fmt, qualifiers, team_meta) and `nfl-stats/data/season_<season>.json`
(`team_stats` / `player_stats` weekly arrays + `players` metadata).

Pure data + formatting; no drawing.
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import time
import urllib.request
from functools import lru_cache
from pathlib import Path

DATA_BASE = os.environ.get(
    "ABET_STATS_DATA_BASE",
    "https://huggingface.co/datasets/abetco/abet-stats-data/resolve/main/nfl-stats/data",
).rstrip("/")
SEASON = int(os.environ.get("NFL_SEASON", "2026"))
UA = {"User-Agent": "Mozilla/5.0 (compatible; ABETMonitor/1.0)"}

IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    FONT_DIR = "C:/Windows/Fonts/"
    F_BLACK = FONT_DIR + "ariblk.ttf"
    F_BOLD = FONT_DIR + "arialbd.ttf"
else:
    FONT_DIR = "/usr/share/fonts/truetype/liberation/"
    F_BLACK = FONT_DIR + "LiberationSans-Bold.ttf"
    F_BOLD = FONT_DIR + "LiberationSans-Bold.ttf"

GOLD = (255, 215, 0)
WHITE = (255, 255, 255)
GROUND = (8, 12, 22)
CARD_RGB = (84, 110, 154)
BAND_BG = (12, 18, 32)

# Conferoconference membership is stable; the catalog carries no AFC/NFC field.
AFC = {"BUF", "MIA", "NE", "NYJ", "BAL", "CIN", "CLE", "PIT",
       "HOU", "IND", "JAX", "TEN", "DEN", "KC", "LAC", "LV"}
NFC = {"DAL", "NYG", "PHI", "WAS", "CHI", "DET", "GB", "MIN",
       "ATL", "CAR", "NO", "TB", "ARI", "LA", "SEA", "SF"}
CONFERENCE = {team: "AFC" for team in AFC}
CONFERENCE.update({team: "NFC" for team in NFC})
# Colours follow the conference marks: AFC is red, NFC is blue. The first
# build had them the other way round, which read as "backwards" on every chart.
CONF_FILL = {"AFC": (244, 114, 92), "NFC": (34, 197, 214)}
CONF_ORDER = ("AFC", "NFC")
TEAMS_PER_CONF = 16

# Lower-is-better is a property of the STAT, not of the league. Mirrors
# LOWER_BETTER in the dashboard's src/lib/nflStats.js so rank 1 means the same
# thing in the graphic and on the board.
LOWER_IS_BETTER = {
    "points_against", "turnovers", "sacks_allowed", "qb_hits_allowed", "penalties",
    "penalty_yards", "fumbles_total", "fumbles_lost_total", "fg_missed", "fg_blocked",
    "def_missed_tackles", "passing_interceptions", "passing_bad_throws",
    "sacks_suffered", "rushing_fumbles", "receiving_fumbles", "fumbles_lost",
    "total_yards_allowed", "passing_yards_allowed", "rushing_yards_allowed",
    "passing_tds_allowed", "rushing_tds_allowed", "completions_allowed",
    "attempts_allowed", "carries_allowed", "passing_first_downs_allowed",
    "rushing_first_downs_allowed",
}

_CACHE_DIR = Path(os.environ.get("ABET_NFL_CACHE", Path(__file__).resolve().parent.parent / "data" / "cache"))
_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _fetch_json(name: str) -> dict:
    cached = _CACHE_DIR / f"{name}.json"
    if cached.exists() and (time.time() - cached.stat().st_mtime) < 3600:
        return json.loads(cached.read_text(encoding="utf-8"))
    url = f"{DATA_BASE}/{name}.json"
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as response:
        payload = response.read()
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(payload)
    return json.loads(payload.decode("utf-8"))


@lru_cache(maxsize=1)
def catalog() -> dict:
    return _fetch_json("catalog")


@lru_cache(maxsize=1)
def season_data() -> dict:
    return _fetch_json(f"season_{SEASON}")


@lru_cache(maxsize=1)
def team_meta() -> dict:
    """team id -> [full name, primary colour, secondary colour, logo url]."""
    return catalog().get("team_meta", {}) or {}


@lru_cache(maxsize=1)
def players() -> dict:
    """player id -> [name, team, position, headshot url, position group]."""
    return season_data().get("players", {}) or {}


def groups(scope: str) -> list[tuple[str, list[dict]]]:
    key = "team_groups" if scope == "team" else "player_groups"
    return [(g["group"], g["stats"]) for g in catalog().get(key, [])]


def stat_meta(scope: str, category: str) -> dict | None:
    for group, stats in groups(scope):
        for stat in stats:
            if stat["key"] == category:
                return {**stat, "group": group}
    return None


def fmt_val(value: float, fmt: str = "i0") -> str:
    """Format like the dashboard: i0 = integer, f2 = two decimals."""
    if value is None:
        return "—"
    if fmt == "f2":
        return f"{value:.2f}"
    try:
        return str(int(round(value)))
    except (TypeError, ValueError):
        return f"{value:.2f}"


def aggregate(series: dict, agg: str = "sum") -> float | None:
    values = [v for v in (series.get("v") or []) if v is not None]
    if not values:
        return None
    return statistics.fmean(values) if agg == "mean" else float(sum(values))


def series_for(scope: str, category: str) -> list[dict]:
    pool = season_data().get("team_stats" if scope == "team" else "player_stats", {}) or {}
    return pool.get(category, []) or []


def qualifying_total(scope: str, player_id: str, by_key: str) -> float:
    meta = stat_meta(scope, by_key) or {"agg": "sum"}
    for series in series_for(scope, by_key):
        if series.get("id") == player_id:
            return aggregate(series, meta.get("agg", "sum")) or 0.0
    return 0.0


def entries(scope: str, category: str) -> list[dict]:
    """Every entity with a value for this stat, ranked (rank 1 = best).

    Each entry: {id, name, conference, team, position, headshot, value}.
    Player qualification follows the catalog (`qualifiers[category]`), the same
    rule the dashboard applies; teams are never qualified out (all 32 rank).
    """
    meta = stat_meta(scope, category)
    if not meta:
        return []
    agg = meta.get("agg", "sum")
    declared = catalog().get("qualifiers", {}).get(category)
    rows: list[dict] = []
    for series in series_for(scope, category):
        entity = series.get("id")
        value = aggregate(series, agg)
        if value is None:
            continue
        if scope == "team":
            info = team_meta().get(entity) or [entity]
            name = info[0]
            team = entity
            conference = CONFERENCE.get(entity)
            position = ""
            headshot = ""
        else:
            info = players().get(entity) or [entity, "", "", "", ""]
            name = info[0]
            team = info[1]
            position = info[2]
            headshot = info[3]
            conference = CONFERENCE.get(team)
        if declared and scope == "player":
            if qualifying_total(scope, entity, declared["by"]) < declared["min"]:
                continue
        rows.append({
            "id": entity,
            "name": name,
            "team": team,
            "conference": conference,
            "position": position,
            "headshot": headshot,
            "value": value,
        })
    rows.sort(key=lambda row: row["value"], reverse=category not in LOWER_IS_BETTER)
    for index, row in enumerate(rows, 1):
        row["rank"] = index
    return rows


def split_conferences(rows: list[dict]) -> dict[str, list[dict]]:
    return {conf: [row for row in rows if row["conference"] == conf] for conf in CONF_ORDER}


def describe(scope: str, rows: list[dict], limit: int) -> str:
    """Header description derived from what was actually drawn, never from LIMIT."""
    drawn = len(rows)
    if scope == "team":
        scope_text = f"ALL {drawn} TEAMS RANKED" if drawn >= 32 else f"TOP {drawn} TEAMS RANKED"
    else:
        scope_text = f"TOP {min(drawn, limit * 2)} PLAYERS RANKED"
    return f"SEASON {SEASON} • {scope_text} • AFC / NFC"
