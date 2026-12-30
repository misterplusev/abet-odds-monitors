"""Append-only public odds archive.

Every odds cycle appends the rows it just stored to a daily
`odds_<sport>_YYYYMMDD.jsonl.gz` file in a public HF Dataset. The archive is
independent of the 3/7-day SQLite snapshots, so historical rows are not lost
when the Space restarts.
"""
import gzip
import hashlib
import json
import os
from datetime import datetime, timezone

import requests

REPO = os.getenv("ABET_ARCHIVE_REPO", "abetco/odds-history-archive")
HF_TOKEN = os.getenv("HF_TOKEN", "")
RAW = f"https://huggingface.co/datasets/{REPO}/resolve/main/"
CURRENT_BOOKS = {"draftkings", "fanduel", "betmgm", "pinnacle", "novig",
                 "kalshi", "polymarket_us", "prophetx", "betopenly", "lowvig"}
EXCHANGES = {"novig", "kalshi", "polymarket_us", "prophetx", "betopenly"}
RETIRED = {"circa", "betrivers"}


def _limit_class(book):
    if book == "_average":
        return "average"
    if book in EXCHANGES:
        return "exchange"
    if book in CURRENT_BOOKS:
        return "sportsbook"
    return "other"


def _book_status(book):
    if book in RETIRED:
        return "retired"
    if book in CURRENT_BOOKS:
        return "active"
    return "other"


def _make_id(row):
    raw = "|".join(str(row.get(k) or "") for k in (
        "sport", "game_id", "fetch_timestamp", "bookmaker_key", "market_key",
        "outcome_name", "point", "price_decimal", "price_american", "bet_limit"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _load_day(name):
    r = requests.get(RAW + name, timeout=30)
    if r.status_code == 404:
        return []
    r.raise_for_status()
    text = gzip.decompress(r.content).decode("utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _upload_day(name, rows):
    from huggingface_hub import HfApi
    data = gzip.compress(
        "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows).encode("utf-8"),
        compresslevel=9)
    HfApi(token=HF_TOKEN).upload_file(
        path_or_fileobj=data, path_in_repo=name, repo_id=REPO, repo_type="dataset",
        commit_message=f"Append odds archive {name}")


def archive_cycle(db_path, sport):
    """Append the latest cycle in `db_path` to the public archive. Never raises."""
    try:
        import sqlite3
        con = sqlite3.connect(db_path)
        con.row_factory = sqlite3.Row
        ts = con.execute("SELECT MAX(fetch_timestamp) FROM odds_history").fetchone()[0]
        if not ts:
            con.close()
            return 0
        rows = con.execute("""
            SELECT oh.game_id, g.sport_key, g.commence_time, g.home_team, g.away_team,
                   oh.fetch_timestamp, oh.bookmaker_key, oh.bookmaker_title,
                   oh.market_key, oh.outcome_name, oh.price_decimal, oh.price_american,
                   oh.point, oh.bet_limit, oh.is_live_game
            FROM odds_history oh JOIN games g ON g.game_id = oh.game_id
            WHERE oh.fetch_timestamp=? AND oh.bookmaker_key != 'circa'
        """, (ts,)).fetchall()
        con.close()
        if not rows:
            return 0
        out = []
        for r in rows:
            row = {
                "sport": sport, "game_id": r["game_id"], "sport_key": r["sport_key"],
                "commence_time": r["commence_time"], "home_team": r["home_team"],
                "away_team": r["away_team"], "fetch_timestamp": r["fetch_timestamp"],
                "bookmaker_key": r["bookmaker_key"], "bookmaker_title": r["bookmaker_title"],
                "market_key": r["market_key"], "outcome_name": r["outcome_name"],
                "price_decimal": r["price_decimal"], "price_american": r["price_american"],
                "point": r["point"], "bet_limit": r["bet_limit"],
                "is_live_game": int(r["is_live_game"] or 0),
                "limit_class": _limit_class(r["bookmaker_key"]),
                "book_status": _book_status(r["bookmaker_key"]),
            }
            row["archive_id"] = _make_id(row)
            out.append(row)
        day = str(ts)[:10].replace("-", "")
        name = f"odds_{sport}_{day}.jsonl.gz"
        existing = _load_day(name)
        seen = {r.get("archive_id") for r in existing}
        merged = existing + [r for r in out if r["archive_id"] not in seen]
        _upload_day(name, merged)
        return len(out)
    except Exception as e:
        print(f"[archive] append failed: {e}", flush=True)
        return 0
