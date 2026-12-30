"""Shared, guarded Supabase odds-history restore for all odds monitors."""
import sqlite3
from datetime import datetime, timedelta, timezone


def restore(db_path, retain_days, sb_client, norm_ct, log_info, log_warn) -> int:
    """Replay odds history from Supabase when available. Never raises.

    Supabase is paused and the client may not expose get_odds_history; this
    degrades to a warning and returns 0 without touching the local DB.
    """
    if not sb_client:
        return 0
    getter = getattr(sb_client, "get_odds_history", None)
    if getter is None:
        log_warn("Supabase client has no get_odds_history(); restore skipped")
        return 0
    conn = None
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retain_days)).isoformat()
        rows = getter(cutoff)
        if not rows:
            return 0

        def to_decimal(am):
            try:
                a = float(am)
            except (TypeError, ValueError):
                return None
            if a == 0:
                return None
            return a / 100.0 + 1.0 if a > 0 else 100.0 / abs(a) + 1.0

        payload = []
        for r in rows:
            am = r.get("price")
            payload.append((
                r.get("game_id"),
                r.get("fetched_at_pt") or r.get("created_at"),
                r.get("bookmaker"), r.get("bookmaker"),
                r.get("market"), r.get("outcome"),
                to_decimal(am), am, r.get("point"), 0,
                norm_ct(r.get("fetched_at_pt") or r.get("created_at")),
            ))
        conn = sqlite3.connect(db_path)
        c = conn.cursor()
        c.executemany(
            "INSERT OR IGNORE INTO odds_history (game_id, fetch_timestamp, "
            "bookmaker_key, bookmaker_title, market_key, outcome_name, "
            "price_decimal, price_american, point, is_live_game, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)", payload)
        conn.commit()
        n = c.execute("SELECT COUNT(*) FROM odds_history").fetchone()[0]
        log_info(f"Restored {len(payload)} rows from Supabase "
                 f"(odds_history now holds {n})")
        return n
    except Exception as e:
        log_warn(f"Supabase odds history restore failed: {e}")
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
