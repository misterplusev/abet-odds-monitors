"""Shared SQLite odds storage for the unified odds monitors."""

import sqlite3
from datetime import datetime, timezone

from .config import DB_PATH, _sb_client
from .log import log_error, log_ok, log_warn
from .odds_math import (
    american_to_decimal, american_to_probability, calculate_average_odds,
    decimal_to_american, is_game_live, probability_to_american,
)

SPORT_KEY = None
SUPABASE_GUARD = False


def store_odds(data: list, sport_key: str = None) -> int:
    """Store all odds with calculated averages per market."""
    global SPORT_KEY
    if sport_key is not None:
        SPORT_KEY = sport_key
    if not data:
        return 0
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    ts = datetime.now(timezone.utc).isoformat()
    records = 0

    # Collectors for averages
    ml_coll = {}      # (game_id, team) -> [american_odds]
    sp_coll = {}      # (game_id, team, point) -> [american_odds]
    to_coll = {}      # (game_id, point) -> {'Over': [], 'Under': []}
    fair_markets = {} # (game_id, market, points) -> {book: {outcome: (american, point)}}
    live_map = {}      # game_id -> bool

    try:
        for game in data:
            gid = game.get('id')
            commence = game.get('commence_time', '')
            is_live = is_game_live(commence)
            live_map[gid] = is_live
            home = game.get('home_team')
            away = game.get('away_team')

            c.execute("""INSERT OR REPLACE INTO games
                (game_id, sport_key, commence_time, home_team, away_team, last_update)
                VALUES (?,?,?,?,?,?)""",
                (gid, game.get('sport_key', SPORT_KEY), commence, home, away, ts))

            for bm in game.get('bookmakers', []):
                bk = bm.get('key')
                bt = bm.get('title')
                for mkt in bm.get('markets', []):
                    mk = mkt.get('key')
                    for out in mkt.get('outcomes', []):
                        pd_val = out.get('price', 1.0)
                        pa = decimal_to_american(pd_val)
                        pt = out.get('point')
                        bl = out.get('bet_limit')
                        on = out.get('name')

                        # Collect complete per-book markets for the no-vig FAIR consensus.
                        _pts = tuple(sorted({o.get('point') for o in mkt.get('outcomes', [])
                                             if o.get('point') is not None}))
                        if mk == 'h2h':
                            _fkey = None
                        elif mk in ('spreads', 'totals'):
                            _fkey = _pts
                        else:
                            _fkey = None
                        if mk in ('h2h', 'spreads', 'totals'):
                            fair_markets.setdefault((gid, mk, _fkey), {}).setdefault(bk, {})[on] = (pa, pt)

                        # Collect for averages
                        if mk == 'h2h':
                            ml_coll.setdefault((gid, on), []).append(pa)
                        elif mk == 'spreads' and pt is not None:
                            sp_coll.setdefault((gid, on, pt), []).append(pa)
                        elif mk == 'totals' and pt is not None:
                            to_coll.setdefault((gid, pt), {'Over': [], 'Under': []})
                            if on in ('Over', 'Under'):
                                to_coll[(gid, pt)][on].append(pa)

                        # History
                        c.execute("""INSERT INTO odds_history
                            (game_id,fetch_timestamp,bookmaker_key,bookmaker_title,
                             market_key,outcome_name,price_decimal,price_american,point,bet_limit,is_live_game,created_at)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (gid, ts, bk, bt, mk, on, pd_val, pa, pt, bl, is_live, ts))

                        # Upsert current odds (use point_key for UNIQUE constraint)
                        pt_key = pt if pt is not None else -999999
                        c.execute("""UPDATE odds SET price_decimal=?, price_american=?, timestamp=?, point=?, bet_limit=?
                            WHERE game_id=? AND bookmaker_key=? AND market_key=?
                            AND outcome_name=? AND point_key=?""",
                            (pd_val, pa, ts, pt, bl, gid, bk, mk, on, pt_key))

                        if c.rowcount == 0:
                            try:
                                c.execute("""INSERT INTO odds
                                    (game_id,timestamp,bookmaker_key,bookmaker_title,
                                     market_key,outcome_name,price_decimal,price_american,point,point_key,bet_limit)
                                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                                    (gid, ts, bk, bt, mk, on, pd_val, pa, pt, pt_key, bl))
                            except sqlite3.IntegrityError:
                                pass
                        records += 1

        # Store averages as '_average' bookmaker in history
        avg_count = 0
        fair_count = 0

        for (gid, team), odds_list in ml_coll.items():
            if odds_list:
                avg_am = calculate_average_odds(odds_list)
                avg_dec = american_to_decimal(avg_am)
                c.execute("""INSERT INTO odds_history
                    (game_id,fetch_timestamp,bookmaker_key,bookmaker_title,
                     market_key,outcome_name,price_decimal,price_american,point,is_live_game,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (gid, ts, '_average', f'AVERAGE ({len(odds_list)}/10 books)',
                     'h2h', team, avg_dec, avg_am, None, live_map.get(gid, False), ts))
                avg_count += 1

        for (gid, team, pt), odds_list in sp_coll.items():
            if odds_list:
                avg_am = calculate_average_odds(odds_list)
                avg_dec = american_to_decimal(avg_am)
                c.execute("""INSERT INTO odds_history
                    (game_id,fetch_timestamp,bookmaker_key,bookmaker_title,
                     market_key,outcome_name,price_decimal,price_american,point,is_live_game,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (gid, ts, '_average', f'AVERAGE ({len(odds_list)}/10 books)',
                     'spreads', team, avg_dec, avg_am, pt, live_map.get(gid, False), ts))
                avg_count += 1

        for (gid, pt), sides in to_coll.items():
            for side_name in ('Over', 'Under'):
                odds_list = sides[side_name]
                if odds_list:
                    avg_am = calculate_average_odds(odds_list)
                    avg_dec = american_to_decimal(avg_am)
                    c.execute("""INSERT INTO odds_history
                        (game_id,fetch_timestamp,bookmaker_key,bookmaker_title,
                         market_key,outcome_name,price_decimal,price_american,point,bet_limit,is_live_game,created_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (gid, ts, '_average', f'AVERAGE ({len(odds_list)}/10 books)',
                         'totals', side_name, avg_dec, avg_am, pt, None, live_map.get(gid, False), ts))
                    avg_count += 1

        for (gid, mk, _fkey), books in fair_markets.items():
            if not books:
                continue
            outcome_sets = [set(v) for v in books.values()]
            reference = max(outcome_sets, key=len)
            complete = {bk: v for bk, v in books.items() if set(v) == reference and len(v) >= 2}
            if len(complete) < 2:
                continue
            fair_probs = {}
            for on in reference:
                vals = []
                for outcomes in complete.values():
                    total = sum(american_to_probability(v[0]) for v in outcomes.values())
                    if total <= 0:
                        continue
                    vals.append(american_to_probability(outcomes[on][0]) / total)
                if vals:
                    fair_probs[on] = sum(vals) / len(vals)
            for on, prob in fair_probs.items():
                pt = next(iter(complete.values()))[on][1]
                fair_am = probability_to_american(prob * 100)
                fair_dec = american_to_decimal(fair_am)
                c.execute('''INSERT INTO odds_history
                    (game_id,fetch_timestamp,bookmaker_key,bookmaker_title,
                     market_key,outcome_name,price_decimal,price_american,point,bet_limit,is_live_game,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (gid, ts, '_fair', f'FAIR ({len(complete)}/10 books)',
                     mk, on, fair_dec, fair_am, pt, None, live_map.get(gid, False), ts))
                fair_count += 1

        conn.commit()
        log_ok(f"Stored {records} records + {avg_count} averages + {fair_count} fair (SQLite)")

        # ── Push to Supabase mlb_odds_history (persistent) ──
        if _sb_client:
            sb_records = []
            for game in data:
                gid = game.get('id')
                for bm in game.get('bookmakers', []):
                    bk = bm.get('key')
                    for mkt in bm.get('markets', []):
                        mk = mkt.get('key')
                        for out in mkt.get('outcomes', []):
                            pa = decimal_to_american(out.get('price', 1.0))
                            sb_records.append({
                                "game_id": gid,
                                "bookmaker": bk,
                                "market": mk,
                                "outcome": out.get('name'),
                                "price": pa,
                                "point": out.get('point'),
                            })
            # Also store averages
            for (gid, team), odds_list in ml_coll.items():
                if odds_list:
                    sb_records.append({
                        "game_id": gid, "bookmaker": "_average",
                        "market": "h2h", "outcome": team,
                        "price": calculate_average_odds(odds_list), "point": None,
                    })
            for (gid, team, pt), odds_list in sp_coll.items():
                if odds_list:
                    sb_records.append({
                        "game_id": gid, "bookmaker": "_average",
                        "market": "spreads", "outcome": team,
                        "price": calculate_average_odds(odds_list), "point": pt,
                    })
            for (gid, pt), sides in to_coll.items():
                for side_name in ('Over', 'Under'):
                    if sides[side_name]:
                        sb_records.append({
                            "game_id": gid, "bookmaker": "_average",
                            "market": "totals", "outcome": side_name,
                            "price": calculate_average_odds(sides[side_name]),
                            "point": pt,
                        })
            if SUPABASE_GUARD:
                try:
                    _sb_client.append_odds_history(sb_records)
                except Exception as e:
                    log_warn(f"Supabase odds history push failed: {e}")
            else:
                _sb_client.append_odds_history(sb_records)

    except Exception as e:
        log_error("Store failed", e)
        conn.rollback()
        records = 0
    finally:
        conn.close()
    return records
