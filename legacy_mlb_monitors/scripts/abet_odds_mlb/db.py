"""SQLite schema plus durable odds-history snapshot/restore."""

import os
import sqlite3
from datetime import datetime, timezone, timedelta

from .config import DB_GZIP_KEY, DB_PATH, LEGACY_DB_PATH, LEGACY_GZIP_KEY, SPORT_KEY, _HAS_DURABLE, durable_state
from abet_sport_db import backfill_created_at, ensure_sport_database, norm_ct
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

HISTORY_SNAPSHOT = "mlb_odds_history_snapshot.json.gz"
LEGACY_HISTORY_SNAPSHOT = "odds_history_snapshot.json.gz"
HISTORY_RETAIN_DAYS = int(os.getenv("ODDS_HISTORY_RETAIN_DAYS", "3"))


def snapshot_odds_history() -> bool:
    """Push games + recent odds_history to durable storage. Never raises."""
    if not _HAS_DURABLE or not durable_state.enabled():
        return False
    try:
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(days=HISTORY_RETAIN_DAYS)).isoformat()
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        games = c.execute(
            "SELECT game_id, sport_key, commence_time, home_team, away_team, "
            "last_update FROM games WHERE sport_key='baseball_mlb'").fetchall()
        # Sport-scoped: odds_v3.db is SHARED by MLB/NBA/NHL, so an unfiltered
        # history dump used to upload other sports into this league's snapshot
        # (96.7% of the "MLB" snapshot was NBA rows). Join through games.
        hist = c.execute(
            "SELECT oh.game_id, oh.fetch_timestamp, oh.bookmaker_key, "
            "oh.bookmaker_title, oh.market_key, oh.outcome_name, "
            "oh.price_decimal, oh.price_american, oh.point, oh.bet_limit, "
            "oh.is_live_game, oh.created_at "
            "FROM odds_history oh JOIN games g ON g.game_id = oh.game_id "
            "WHERE oh.fetch_timestamp >= ? AND g.sport_key='baseball_mlb'",
            (cutoff,)).fetchall()
        conn.close()
        if not hist:
            log_warn("Odds history snapshot skipped: no history rows to persist")
            return False
        ok = durable_state.save_gz_json(HISTORY_SNAPSHOT, {
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "retain_days": HISTORY_RETAIN_DAYS,
            "games": games,
            "odds_history": hist,
        })
        if ok:
            log_info(f"Odds history snapshot: {len(games)} games, "
                     f"{len(hist)} history rows")
        return ok
    except Exception as e:
        log_warn(f"Odds history snapshot failed: {e}")
        return False


# Set once the snapshot has been replayed into this process's database. The
# whole point of restore is to repopulate after an EPHEMERAL WIPE, which can
# only happen at container start - so it must run at most once per process.
_RESTORED = False


def restore_odds_history() -> int:
    """Repopulate games + odds_history after an ephemeral wipe. Never raises.

    RUNS AT MOST ONCE PER PROCESS.

    THE BUG THIS FIXES (live from 057a5c1 until 2026-08-19): this function is
    called by setup_database(), which runs at the top of every run_iteration(),
    which main() calls inside `while not shutdown_requested`. On the Space the
    process lives for hours, so restore fired on EVERY cycle against a database
    that already held those rows. The odds_history statement was a plain
    `INSERT` - the OR IGNORE was written for `games` and omitted here - and
    odds_history has no uniqueness constraint for OR IGNORE to act against
    anyway. So every cycle appended the entire snapshot again and the following
    snapshot persisted the inflated set: N(k+1) = 2*N(k) + rows_per_cycle.
    Simulated at the real 484 rows/cycle, six cycles produced 30,514 rows where
    2,904 is correct - a 10.5x over-count that doubles every hour.

    The previous docstring asserted "INSERT OR IGNORE ... can never duplicate",
    which was false twice over. It is corrected here rather than deleted, so the
    failure mode stays legible.

    Two independent guards now, because one is not enough:
      1. _RESTORED - restore replays once per process. Fixes loop mode, which is
         where the doubling actually happened.
      2. INSERT OR IGNORE on odds_history - harmless today (no constraint to act
         on) but correct the moment a uniqueness index is added, and it removes
         the contradiction between the code and its documentation.
    """
    global _RESTORED
    if _RESTORED:
        return 0
    if not _HAS_DURABLE or not durable_state.enabled():
        return 0
    conn = None
    try:
        snap = durable_state.load_gz_json(HISTORY_SNAPSHOT, None)
        if not snap:
            snap = durable_state.load_gz_json(LEGACY_HISTORY_SNAPSHOT, None)
        if not snap:
            _RESTORED = True          # nothing to replay; do not retry each cycle
            return 0
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.executemany(
            "INSERT OR IGNORE INTO games (game_id, sport_key, commence_time, "
            "home_team, away_team, last_update) VALUES (?,?,?,?,?,?)",
            snap.get("games", []))
        # Only replay rows that belong to THIS league. A contaminated snapshot
        # (the shared odds_v3.db produced one for every sport) must never inject
        # another league's games on restore.
        allowed = {g[0] for g in snap.get("games", [])}
        _rows = []
        for _r in snap.get("odds_history", []):
            _r = tuple(_r)
            if allowed and _r[0] not in allowed:
                continue
            # v009: created_at := the row's OWN fetch time (normalized). This
            # HEALS historical restart-collapse (all rows re-stamped at the
            # restore minute by pre-v009 code) and guarantees ONE format.
            if len(_r) >= 12:
                _rows.append((_r[0], _r[1], _r[2], _r[3], _r[4], _r[5],
                              _r[6], _r[7], _r[8], _r[9], _r[10],
                              norm_ct(_r[1])))
            else:
                _rows.append((_r[0], _r[1], _r[2], _r[3], _r[4], _r[5],
                              _r[6], _r[7], _r[8], None, _r[9],
                              norm_ct(_r[1])))
        # Idempotent without relying on a UNIQUE index: odds_history has none,
        # and a live database may already hold duplicate keys, so a unique index
        # cannot be guaranteed to build. Never delete rows to make one fit.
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
        _RESTORED = True
        log_info(f"Restored odds history: {len(snap.get('odds_history', []))} rows "
                 f"(db now holds {n})")
        return n
    except Exception as e:
        log_warn(f"Odds history restore failed: {e}")
        return 0
    finally:
        # try/finally, matching store_odds(). Without it an exception mid-restore
        # skips conn.close() and leaves an uncommitted RESERVED write lock on an
        # unclosed connection - the "database is locked" hazard.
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
        # Own-DB load/migration: load odds_mlb.db.gz, else copy MLB rows out of
        # the legacy shared odds_v3.db (or its gzip backup).
        ensure_sport_database(DB_PATH, DB_GZIP_KEY, LEGACY_DB_PATH, SPORT_KEY,
                              durable_state, _HAS_DURABLE, log_info, log_warn,
                              legacy_gzip_key=LEGACY_GZIP_KEY)
        backfill_created_at(DB_PATH)
        restore_odds_history()
        log_ok("Database ready")
        return True
    except Exception as e:
        log_error("Database setup failed", e)
        return False
