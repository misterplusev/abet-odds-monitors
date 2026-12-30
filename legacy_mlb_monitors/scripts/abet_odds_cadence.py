"""UTC odds sampling and the per-sport paid request budget."""
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

START = 1796083200  # 2026-12-01 00:00 UTC
GRID_ORIGIN = START + 15 * 60
DAILY_CREDIT_CAP = 36
POLL_COST = 3
SPORT_KEYS = {
    "hf-mlb": ("baseball_mlb_preseason", "baseball_mlb"),
    "hf-nfl": ("americanfootball_nfl", "americanfootball_nfl_preseason"),
    "hf-nba": ("basketball_nba",),
    "hf-nhl": ("icehockey_nhl",),
}
_catalog = {}
_probe_day = None
_slot = None


def update_catalog(rows, now):
    global _catalog
    listed = {r["key"] for r in rows if r.get("active") and not r.get("has_outrights")}
    _catalog = {sport: next(k for k in keys if k in listed)
                for sport, keys in SPORT_KEYS.items() if listed.intersection(keys)}
    if datetime.fromtimestamp(now, timezone.utc).date().isoformat() < "2027-02-19":
        _catalog.pop("hf-mlb", None)


def probe_day(now):
    return datetime.fromtimestamp(now - 300, timezone.utc).date()


def refresh(manager, now):
    global _probe_day
    if _probe_day == probe_day(now):
        return
    # Do not infer a new month's balance from stale local state.
    period = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m")
    if manager.state.get("period") != period:
        for key in manager.state["keys"]:
            key.update(active=False, credits_remaining=0)
    _catalog.clear()
    if manager.probe_balances() and _catalog:
        _probe_day = probe_day(now)


def next_slot(now, sports):
    interval = 9000 if len(sports) == 4 else 7200
    return GRID_ORIGIN + (int((now - GRID_ORIGIN) // interval) + 1) * interval


def reserve(path, sport, slot, now):
    """Reserve the full charge atomically before any outbound paid attempt."""
    if slot is None or now < slot or now - slot >= 600 or slot < GRID_ORIGIN:
        return False
    day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS paid(sport TEXT, slot INTEGER, day TEXT, PRIMARY KEY(sport,slot))")
        db.execute("DELETE FROM paid WHERE day < ?", (day,))
        count = db.execute("SELECT count(*) FROM paid WHERE sport=? AND day=?", (sport,day)).fetchone()[0]
        if (count + 1) * POLL_COST > DAILY_CREDIT_CAP:
            return False
        return db.execute("INSERT OR IGNORE INTO paid VALUES (?,?,?)", (sport,slot,day)).rowcount == 1


def paid_key(sport):
    return _catalog.get(sport) if _probe_day == probe_day(time.time()) else None


def budget_path():
    return Path(os.environ.get("ABET_BASE_DIR", "/home/user/app")) / "data/database/odds_poll_budget.sqlite"


def allow_paid(sport):
    return paid_key(sport) and reserve(budget_path(), sport, _slot, time.time())


def release_uncharged(sport):
    """Only a provider-confirmed zero-cost rejection permits another key in this slot."""
    with closing(sqlite3.connect(budget_path(), timeout=5)) as db, db:
        db.execute("DELETE FROM paid WHERE sport=? AND slot=?", (sport, _slot))


def run(sport, manager_factory, iteration, stopped, log_error):
    """Start at the next grid boundary. Never replay a missed or cold-start slot."""
    global _slot
    due = None
    interval = None
    retry = 0
    while not stopped():
        now = time.time()
        if now >= START + 300 and _probe_day != probe_day(now) and now >= retry:
            retry = now + 300
            try:
                refresh(manager_factory(), now)
            except Exception as exc:
                log_error(f"Balance probe failed ({type(exc).__name__})")
        spacing = 9000 if len(_catalog) == 4 else 7200
        if interval != spacing or due is None:
            due = next_slot(now, _catalog)
            interval = spacing
        if now >= due:
            _slot = due
            due = next_slot(now, _catalog)
            try:
                if now - _slot < 60 and paid_key(sport):
                    iteration()
            except Exception as exc:
                log_error(f"Odds cycle failed ({type(exc).__name__})")
            finally:
                _slot = None
        # Wake on absolute boundaries, including the free 00:05 UTC refresh.
        time.sleep(max(0.1, min(10, due - time.time(), 86400 - (time.time() - 300) % 86400)))
