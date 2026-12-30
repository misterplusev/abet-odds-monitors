"""SQLite schema plus durable odds-history snapshot/restore."""

import os
import sqlite3
from datetime import datetime, timezone, timedelta

from .config import DB_PATH, _HAS_DURABLE, durable_state
from abet_sport_db import norm_ct
from .log import log_error, log_info, log_ok, log_warn


# ═══════════════════════════════════════════════════════════════════════════
#  DURABLE ODDS HISTORY
#
#  odds_v3.db lives under BASE_DIR (/home/user/app), which is the EPHEMERAL
#  HuggingFace Space filesystem. Every deploy, sleep/wake and crash-restart
#  deletes it, so odds_history restarts empty and the very next cycle writes
#  exactly ONE row per game/book/market — which is why the posted movement
#  charts render with a single data point. The chart is not broken; there is
#  genuinely only one point to plot.
#
#  The Supabase mirror that was supposed to cover this is down (measured:
#  503 PGRST002 continuously), so nothing survives today.
#
#  Snapshot the two tables the charts actually read (games + odds_history) to
#  the durable HF Dataset repo, bounded to a rolling window, and restore them
#  on boot. Measured volume: 484 rows/cycle, so 3 days is ~35k rows / ~0.7 MB
#  gzipped.
# ═══════════════════════════════════════════════════════════════════════════

HISTORY_SNAPSHOT = "nfl_odds_history_snapshot.json.gz"
HISTORY_RETAIN_DAYS = int(os.getenv("ODDS_HISTORY_RETAIN_DAYS", "7"))


def snapshot_odds_history() -> bool:
    """Push games + recent odds_history to the shared HF Dataset. Never raises.

    Ported from mlb_unified_odds_monitor.snapshot_odds_history(); the only
    differences are the NFL-labelled HISTORY_SNAPSHOT key and a longer default
    retention, because NFL polls far less often than MLB and so needs a wider
    window to hold the same number of points per game.
    """
    if not _HAS_DURABLE or not durable_state.enabled():
        return False
    conn = None
    try:
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(days=HISTORY_RETAIN_DAYS)).isoformat()
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        games = c.execute(
            "SELECT game_id, sport_key, commence_time, home_team, away_team, "
            "last_update FROM games WHERE sport_key='americanfootball_nfl'").fetchall()
        hist = c.execute(
            "SELECT oh.game_id, oh.fetch_timestamp, oh.bookmaker_key, "
            "oh.bookmaker_title, oh.market_key, oh.outcome_name, "
            "oh.price_decimal, oh.price_american, oh.point, oh.bet_limit, "
            "oh.is_live_game, oh.created_at "
            "FROM odds_history oh JOIN games g ON g.game_id = oh.game_id "
            "WHERE oh.fetch_timestamp >= ? AND g.sport_key='americanfootball_nfl'",
            (cutoff,)).fetchall()
        if not hist:
            log_warn("Odds history snapshot skipped: no history rows to persist")
            return False
        ok = durable_state.save_gz_json(HISTORY_SNAPSHOT, {
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "sport": "nfl",
            "retain_days": HISTORY_RETAIN_DAYS,
            "games": games,
            "odds_history": hist,
        })
        if ok:
            log_info(f"NFL odds history snapshot: {len(games)} games, "
                     f"{len(hist)} history rows -> {HISTORY_SNAPSHOT}")
        return ok
    except Exception as e:
        log_warn(f"NFL odds history snapshot failed: {e}")
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# Set once the snapshot has been replayed into this process's database. The
# whole point of restore is to repopulate after an EPHEMERAL WIPE, which can
# only happen at container start - so it must run at most once per process.
_RESTORED = False


def restore_odds_history() -> int:
    """Repopulate games + odds_history from the snapshot. Never raises.

    INSERT OR IGNORE on both tables. MLB carries a _RESTORED module guard
    because its process loops for hours and replaying every cycle doubled the
    table (10.5x over-count, fixed 2026-08-19). That guard is unnecessary here
    while the entry point is `--once` — one process, one restore — but the
    OR IGNORE is kept for the loop-mode path in main(), and because the guard
    costs nothing if this ever becomes long-lived.
    """
    if not _HAS_DURABLE or not durable_state.enabled():
        return 0
    conn = None
    try:
        snap = durable_state.load_gz_json(HISTORY_SNAPSHOT, None)
        if not snap:
            log_info("No NFL odds history snapshot yet — first run seeds it")
            return 0
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.executemany(
            "INSERT OR IGNORE INTO games (game_id, sport_key, commence_time, "
            "home_team, away_team, last_update) VALUES (?,?,?,?,?,?)",
            snap.get("games", []))
        allowed = {g[0] for g in snap.get("games", [])}
        _rows = []
        for _r in snap.get("odds_history", []):
            _r = tuple(_r)
            if allowed and _r[0] not in allowed:
                continue
            # v004: created_at := the row's OWN fetch time (normalized). Heals any
            # historical collapse and guarantees ONE uniform format.
            if len(_r) >= 12:
                _rows.append((_r[0], _r[1], _r[2], _r[3], _r[4], _r[5],
                              _r[6], _r[7], _r[8], _r[9], _r[10],
                              norm_ct(_r[1])))
            else:
                _rows.append((_r[0], _r[1], _r[2], _r[3], _r[4], _r[5],
                              _r[6], _r[7], _r[8], None, _r[9],
                              norm_ct(_r[1])))
        existing = set(c.execute(
            "SELECT game_id, fetch_timestamp, bookmaker_key, market_key, "
            "outcome_name, IFNULL(point, -999999) FROM odds_history").fetchall())
        _rows = [r for r in _rows
                 if (r[0], r[1], r[2], r[4], r[5],
                     r[8] if r[8] is not None else -999999) not in existing]
        c.executemany(
            "INSERT OR IGNORE INTO odds_history (game_id, fetch_timestamp, "
            "bookmaker_key, bookmaker_title, market_key, outcome_name, "
            "price_decimal, price_american, point, bet_limit, is_live_game, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            _rows)
        conn.commit()
        n = c.execute("SELECT COUNT(*) FROM odds_history").fetchone()[0]
        log_info(f"Restored NFL odds history: "
                 f"{len(snap.get('odds_history', []))} rows (db now holds {n})")
        return n
    except Exception as e:
        log_warn(f"NFL odds history restore failed: {e}")
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def setup_database() -> bool:
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()

        c.execute("""CREATE TABLE IF NOT EXISTS games (
            game_id TEXT PRIMARY KEY, sport_key TEXT, commence_time TEXT,
            home_team TEXT, away_team TEXT, last_update TEXT
        )""")

        c.execute("""CREATE TABLE IF NOT EXISTS odds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id TEXT, timestamp TEXT, bookmaker_key TEXT, bookmaker_title TEXT,
            market_key TEXT, outcome_name TEXT, price_decimal REAL,
            price_american INTEGER, point REAL,
            point_key REAL DEFAULT -999999,
            UNIQUE(game_id, bookmaker_key, market_key, outcome_name, point_key)
        )""")

        c.execute("""CREATE TABLE IF NOT EXISTS odds_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id TEXT, fetch_timestamp TEXT, bookmaker_key TEXT, bookmaker_title TEXT,
            market_key TEXT, outcome_name TEXT, price_decimal REAL,
            price_american INTEGER, point REAL, bet_limit REAL, is_live_game BOOLEAN,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # Migrate: add bet_limit column if missing (existing DBs)
        for _tbl in ("odds", "odds_history"):
            try:
                c.execute("ALTER TABLE " + _tbl + " ADD COLUMN bet_limit REAL")
            except Exception:
                pass
        # Migrate: add created_at column if missing (existing DBs)
        try:
            c.execute("ALTER TABLE odds_history ADD COLUMN created_at TEXT DEFAULT (datetime('now'))")
        except Exception:
            pass
        # Backfill created_at for existing rows where it is NULL
        try:
            c.execute("UPDATE odds_history SET created_at = fetch_timestamp WHERE created_at IS NULL")
        except Exception:
            pass

        c.execute("""CREATE TABLE IF NOT EXISTS api_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT, credits_used INTEGER, credits_remaining INTEGER,
            api_key_used TEXT, games_count INTEGER
        )""")

        c.execute("CREATE INDEX IF NOT EXISTS idx_oh_game ON odds_history(game_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_oh_ts ON odds_history(fetch_timestamp)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_oh_mkt ON odds_history(market_key)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_odds_game ON odds(game_id)")

        conn.commit()
        conn.close()
        log_ok("Database ready")
        return True
    except Exception as e:
        log_error("Database setup failed", e)
        return False


