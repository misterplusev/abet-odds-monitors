import importlib
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import abet_odds_cadence as cadence

DEC1 = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
SPORTS = ("mlb", "nfl", "nba", "nhl")


@pytest.mark.parametrize("sport", SPORTS)
def test_rollover_and_paid_wire(sport, tmp_path, monkeypatch):
    monkeypatch.setenv("ABET_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("ODDS_API_KEY_7", "fixture-dead")
    monkeypatch.setenv("ODDS_API_KEY_1", "fixture-one")
    mod = importlib.import_module(f"abet_odds_{sport}.sources.theoddsapi")
    monkeypatch.setattr(mod,"API_KEYS",[("fixture-one","API_1")])
    assert all(label != "API_7" for _, label in importlib.import_module(f"abet_odds_{sport}.config").API_KEYS)
    mgr = object.__new__(mod.APIKeyManager)
    mgr.state = {"period":"2026-11","keys":[{"id":"API_1","key":"fixture","active":False,"credits_remaining":0}]}
    mgr.state_file = tmp_path / "state.json"
    clock = [DEC1+300]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(clock[0], tz or timezone.utc)
    monkeypatch.setattr(mod,"datetime",Clock)
    monkeypatch.setattr(cadence.time,"time",lambda:clock[0])
    monkeypatch.setattr(cadence,"_probe_day",None)
    monkeypatch.setattr(cadence,"_catalog",{})
    monkeypatch.setattr(mod.abet_credit_receipts,"flush_consumer", lambda *_:None)
    listing = [{"active":True,"key":keys[0]} for keys in cadence.SPORT_KEYS.values()]
    free = Mock(status_code=200,ok=True,headers={"x-requests-remaining":"500","x-requests-used":"0"})
    free.json.return_value=listing
    monkeypatch.setattr(mod,"probe_credit",Mock(return_value=free))
    cadence.refresh(mgr,clock[0])
    assert mgr.state["period"] == "2026-12"
    assert mgr.get_key()[1] == "API_1"
    assert cadence.probe_day(DEC1+299) != cadence.probe_day(DEC1+300)
    assert "hf-mlb" not in cadence._catalog
    clock[0]=int(datetime(2027,2,19,0,15,tzinfo=timezone.utc).timestamp())
    cadence.refresh(mgr,clock[0])
    monkeypatch.setattr(cadence,"_slot",clock[0])
    send=Mock(side_effect=TimeoutError("fixture"))
    monkeypatch.setattr(mod.abet_credit_receipts,"get",send)
    mod.fetch_odds(mgr)
    mod.fetch_odds(mgr)
    assert send.call_count == 1
    params=send.call_args.kwargs["params"]
    assert params["regions"]=="us" and params["markets"]=="h2h,spreads,totals" and "bookmakers" not in params


@pytest.mark.parametrize("sport", SPORTS)
def test_fixed_grid(sport):
    others = [s for s in SPORTS if s != sport]
    active = [sport,*others[:2]]
    for group,spacing in [(active,7200),(SPORTS,9000)]:
        now = DEC1+300
        for _ in range(60):
            slot = cadence.next_slot(now,group)
            assert cadence.next_slot(slot+317,group)-slot == spacing
            now=slot


def test_runaway_and_concurrent_daily_cap(tmp_path):
    path=tmp_path/"budget.db"
    start=DEC1+900
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(lambda _:cadence.reserve(path,"hf-nfl",start,start),range(24))) == 1
    accepted=sum(cadence.reserve(path,"hf-nfl",start+i,start+i) for i in range(1,100))
    assert accepted==11
    assert cadence.reserve(path,"hf-nfl",start+86400,start+86400)
    assert cadence.reserve(path,"hf-nba",start+86400,start+86400)


def test_daemon_self_starts_december_first_and_never_drifts(monkeypatch):
    clock = [DEC1-10]
    probes, polls = [], []
    manager = Mock()
    manager.state = {"period":"2026-11","keys":[]}
    def probe():
        probes.append(clock[0])
        cadence.update_catalog([{"key":"basketball_nba","active":True}],clock[0])
        return 1
    def poll():
        polls.append(clock[0])
        clock[0] += 317  # Chart and Discord work take time after each poll.
    manager.probe_balances.side_effect = probe
    monkeypatch.setattr(cadence,"_catalog",{})
    monkeypatch.setattr(cadence,"_probe_day",None)
    monkeypatch.setattr(cadence,"_slot",None)
    monkeypatch.setattr(cadence.time,"time",lambda:clock[0])
    monkeypatch.setattr(cadence.time,"sleep",lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    cadence.run("hf-nba",lambda:manager,poll,lambda:len(polls)==3,pytest.fail)
    assert probes == [DEC1+300]
    assert polls == [DEC1+900,DEC1+8100,DEC1+15300]
