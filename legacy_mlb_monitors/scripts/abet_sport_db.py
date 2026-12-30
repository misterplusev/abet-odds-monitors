"""Shared per-sport DB ownership, backup and legacy migration helpers."""
import sqlite3
from pathlib import Path


def norm_ct(v) -> str:
    """Normalize any timestamp-ish value to 'YYYY-MM-DD HH:MM:SS' (UTC)."""
    return str(v).strip().replace("T", " ")[:19]


def count_history(db_path) -> int:
    """Rows currently in odds_history. Never raises."""
    try:
        conn = sqlite3.connect(db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM odds_history").fetchone()[0]
        finally:
            conn.close()
    except Exception:
        return 0


def backfill_created_at(db_path) -> None:
    """Normalize created_at on rows that still carry NULL. Never raises."""
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE odds_history SET created_at = fetch_timestamp "
                     "WHERE created_at IS NULL")
        conn.commit()
        conn.close()
    except Exception:
        pass


def migrate_legacy_shared(db_path, legacy_path, sport_key, log_info, log_warn) -> int:
    """Copy THIS sport's rows out of a legacy shared DB. Never deletes.

    One transaction. A non-empty target is left alone.
    """
    if Path(legacy_path) == Path(db_path) or not Path(legacy_path).exists():
        return 0
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        if conn.execute("SELECT COUNT(*) FROM odds_history").fetchone()[0]:
            return 0
        conn.execute("ATTACH DATABASE ? AS legacy", (str(legacy_path),))
        conn.execute("BEGIN")
        games = conn.execute(
            "INSERT OR IGNORE INTO games "
            "(game_id, sport_key, commence_time, home_team, away_team, last_update) "
            "SELECT game_id, sport_key, commence_time, home_team, away_team, last_update "
            "FROM legacy.games WHERE sport_key=?", (sport_key,)).rowcount
        hist = conn.execute(
            "INSERT OR IGNORE INTO odds_history "
            "(game_id, fetch_timestamp, bookmaker_key, bookmaker_title, market_key, "
            "outcome_name, price_decimal, price_american, point, bet_limit, "
            "is_live_game, created_at) "
            "SELECT oh.game_id, oh.fetch_timestamp, oh.bookmaker_key, oh.bookmaker_title, "
            "oh.market_key, oh.outcome_name, oh.price_decimal, oh.price_american, oh.point, "
            "oh.bet_limit, oh.is_live_game, oh.created_at "
            "FROM legacy.odds_history oh JOIN legacy.games g ON g.game_id = oh.game_id "
            "WHERE g.sport_key=?", (sport_key,)).rowcount
        current = conn.execute(
            "INSERT OR IGNORE INTO odds "
            "(game_id, timestamp, bookmaker_key, bookmaker_title, market_key, outcome_name, "
            "price_decimal, price_american, point, point_key, bet_limit) "
            "SELECT o.game_id, o.timestamp, o.bookmaker_key, o.bookmaker_title, o.market_key, "
            "o.outcome_name, o.price_decimal, o.price_american, o.point, o.point_key, o.bet_limit "
            "FROM legacy.odds o JOIN legacy.games g ON g.game_id = o.game_id "
            "WHERE g.sport_key=?", (sport_key,)).rowcount
        conn.commit()
        log_info(f"Migrated from shared DB: {games} games, {hist} history rows, "
                 f"{current} current rows")
        return games + hist + current
    except Exception as e:
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
        log_warn(f"Legacy shared-DB migration failed: {e}")
        return 0
    finally:
        if conn is not None:
            try:
                conn.execute("DETACH DATABASE legacy")
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass


def ensure_sport_database(db_path, gzip_key, legacy_path, sport_key,
                          durable_state, has_durable, log_info, log_warn,
                          legacy_gzip_key=None) -> None:
    """Load this sport's own backup, else migrate its legacy rows once."""
    if count_history(db_path) > 0:
        return
    if has_durable and durable_state is not None and durable_state.enabled():
        try:
            if durable_state.load_gzipped_db(gzip_key, str(db_path)):
                log_info(f"Loaded {gzip_key} into {db_path}")
        except Exception as e:
            log_warn(f"DB backup load failed ({gzip_key}): {e}")
    if count_history(db_path) > 0:
        return
    if legacy_path and Path(legacy_path).exists():
        migrate_legacy_shared(db_path, legacy_path, sport_key, log_info, log_warn)
        return
    if legacy_gzip_key and has_durable and durable_state is not None and durable_state.enabled():
        tmp = str(Path(db_path).with_name("_legacy_restore.db"))
        try:
            if durable_state.load_gzipped_db(legacy_gzip_key, tmp):
                migrate_legacy_shared(db_path, tmp, sport_key, log_info, log_warn)
        except Exception as e:
            log_warn(f"Legacy backup load failed ({legacy_gzip_key}): {e}")
