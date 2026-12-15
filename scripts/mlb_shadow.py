"""Bounded, non-posting MLB shadow. No application imports or production handoff."""
import base64
from collections import Counter
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
HF = "https://huggingface.co"
DATASET = "abetco/mlb-monitors-state"
API = f"{HF}/api/datasets/{DATASET}"
ROOT = "mlb-v2"
PREFIX = ROOT + "/shadow/v1/"
CLOCK = PREFIX + "clock.json"
WRITER = "misterplusev/abet-odds-monitors/.github/workflows/mlb-shadow.yml@refs/heads/main"
GROUPS = {f"{s}/{g}" for s in ("team", "player") for g in ("hitting", "pitching", "fielding")}
LIMIT = 32 * 1024 * 1024
STAGE = "start"


def require(ok, cause):
    if not ok:
        raise ValueError(cause)


def packed(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(obj):
    return hashlib.sha256(packed(obj)).hexdigest()


def stamp(s):
    result = datetime.fromisoformat(s.replace("Z", "+00:00"))
    require(result.tzinfo, "timestamp")
    return result.astimezone(UTC)


class SameHost(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        a, b = urlsplit(req.full_url), urlsplit(newurl)
        require(a.netloc == b.netloc and b.scheme == "https" and req.method == "GET", "redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(url, data=None, missing=False):
    headers = {"User-Agent": "MLB-shadow-audit/1.0"}
    if url.startswith(HF + "/"):
        headers["Authorization"] = "Bearer " + os.environ["HF_TOKEN"]
    else:
        require(url.startswith("https://statsapi.mlb.com/api/v1/schedule?") and data is None, "origin")
    if data is not None:
        require(url == API + "/commit/main", "destination")
        headers["Content-Type"] = "application/x-ndjson"
    try:
        with build_opener(SameHost).open(Request(url, data=data, headers=headers), timeout=25) as r:
            require("/tree/" not in url or not r.headers.get("Link"), "incomplete tree")
            raw = r.read(LIMIT + 1)
            require(len(raw) <= LIMIT, "size")
            return json.loads(raw)
    except HTTPError as err:
        if missing and err.code == 404:
            return None
        raise


def revision():
    m = request(API)
    require(m["private"] is True and re.fullmatch("[0-9a-f]{40}", m["sha"]), "private dataset")
    return m["sha"]


def read(pin, name, missing=False):
    return request(f"{HF}/datasets/{DATASET}/resolve/{pin}/{name}", missing=missing)


def tree(pin, path=""):
    return {x["path"]: x["oid"] for x in request(API + "/tree/" + pin + path)}


def protected(pin):
    # Directory object IDs cover every descendant, including all NFL credit receipts.
    files = tree(pin)
    if files.pop(ROOT, None) is not None:
        v2 = tree(pin, "/" + ROOT)
        v2.pop(ROOT + "/shadow", None)
        files.update(v2)
    require({"credit_receipts", "nfl_odds_history_snapshot.json.gz", "odds_nfl.db.gz.json"} <= files.keys(),
            "shared objects")
    return files


def schedule(day):
    body = request("https://statsapi.mlb.com/api/v1/schedule?"
                   f"sportId=1&date={day}&hydrate=team,probablePitcher")
    ids = [int(g["gamePk"]) for d in body["dates"] for g in d["games"]]
    require(len(set(ids)) == len(ids) == body["totalGames"], "schedule IDs")
    return sorted(ids)


def unpack(obj):
    require(obj["encoding"] == "base64", "encoding")
    with gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(obj["data"], validate=True))) as f:
        raw = f.read(LIMIT + 1)
    require(len(raw) <= LIMIT, "inflated size")
    return raw


def odds(snapshot, binary):
    snap = json.loads(unpack(snapshot))
    games = set(map(tuple, snap["games"]))
    rows = Counter(tuple(x) for x in snap["odds_history"])
    require(games and rows and all(len(r) == 12 for r in rows), "odds schema")
    db = sqlite3.connect(":memory:")
    try:
        db.deserialize(unpack(binary))
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "MLB db")
        source = set(db.execute("SELECT game_id,sport_key,commence_time,home_team,away_team,last_update FROM games"))
        require(games == source, "fixture mismatch")
        stored = Counter(db.execute("SELECT game_id,fetch_timestamp,bookmaker_key,bookmaker_title,"
                                    "market_key,outcome_name,price_decimal,price_american,point,bet_limit,"
                                    "is_live_game,created_at FROM odds_history"))
        first = min(row[1] for row in rows)
        require(Counter({r: n for r, n in stored.items() if r[1] >= first}) == rows, "odds mismatch")
    finally:
        db.close()
    return {"through": snap["saved_at"], "games": len(games), "matched": sum(rows.values()),
            "database_rows": sum(stored.values()), "retained_sha256": digest(sorted(map(str, rows.items())))}


def leader_checks(events, leaders, daily, local):
    today = local.date()
    leader_day = leaders["day"]
    daily_day = daily["last_successful_date"]
    previous = today - timedelta(days=1)
    require(leader_day in ({str(today)} if local.hour >= 10 else {str(today), str(previous)}), "leaders stale")
    require(daily_day in ({str(previous)} if local.hour >= 9 else
                          {str(previous), str(previous - timedelta(days=1))}), "daily stale")
    require(sorted(leaders["completed_groups"]) == sorted(GROUPS), "leader state")
    found, counts, saved = [], {}, {}
    for event in events:
        if event["type"] != "POST":
            continue
        day = str(stamp(event["timestamp"]).astimezone(ET).date())
        d = event["details"]
        if event["source"] == "daily_leaders" and d["date"] == daily_day:
            found.append(d["status"])
        if event["source"] == "mlb_leaders" and day == leader_day:
            group = d["scope"] + "/" + d["group"]
            require(group not in counts and not d["failed"] and not d["post_errors"], "delivery")
            require(0 < d["categories"] == d["rendered"] == d["delivered"], "leader counts")
            counts[group] = d["delivered"]
            require(0 <= d["saved"] <= d["rendered"], "image metric")
            saved[group] = d["saved"]
    require(set(counts) == GROUPS and found == [daily["status"]], "POST reconciliation")
    no_games = not schedule(daily_day)
    require(no_games == (daily["status"] == "no_data"), "daily schedule")
    return {"day": leader_day, "groups": counts, "daily_day": daily_day, "daily_no_games": no_games,
            "reported_saved": saved, "image_parity_verified": False}


def observe(pin, now):
    global STAGE
    STAGE = "heartbeat"
    events = []
    for ago in (0, 1, 2):
        day = now.date() - timedelta(days=ago)
        events += read(pin, f"events_{day:%Y%m%d}.json", True) or []
    hb = max((e for e in events if e["source"] == "coordinator" and e["type"] == "HEARTBEAT"),
             key=lambda e: stamp(e["timestamp"]))
    details = hb["details"]
    require(0 <= (now - stamp(hb["timestamp"])).total_seconds() <= 5400, "heartbeat age")
    require(details["alive"] == details["total"] > 0 and not details["abandoned"], "heartbeat health")
    local = now.astimezone(ET)
    STAGE = "schedule"
    ids = schedule(local.date())
    STAGE = "trackers"
    trackers = {}
    for subject in ("lineup", "umpire", "pitcher"):
        data = read(pin, subject + "_tracker.json")
        indexed = data if subject == "lineup" else data["game_details"]
        require(isinstance(indexed, dict) and indexed, "empty tracker")
        trackers[subject] = {"existing": len(indexed), "matching_today": sum(str(i) in indexed for i in ids),
                             "sha256": digest(data)}
    STAGE = "leaders"
    checks = leader_checks(events, read(pin, "mlb_leaders_monitor_state.json"),
                           read(pin, "mlb_daily_leaders_monitor_state.json"), local)
    STAGE = "historical-odds"
    match = odds(read(pin, "mlb_odds_history_snapshot.json.gz"), read(pin, "odds_mlb.db.gz.json"))
    return {"heartbeat": hb["timestamp"], "alive": details["alive"], "leaders": checks,
            "schedule": {"et_date": str(local.date()), "games": len(ids), "ids_sha256": digest(ids)},
            "trackers": trackers, "odds": match, "in_season_certified": False}


def receipt(slot):
    require(re.fullmatch("[0-9]{10}", slot), "slot")
    return PREFIX + "hours/" + slot + ".json"


def fence(pin):
    # The live owner remains untouched. Never compete after a production handoff.
    current = tree(pin)
    if ROOT not in current:
        return None
    children = tree(pin, "/" + ROOT)
    owner_path = ROOT + "/owner.json"
    if owner_path in children:
        owner = read(pin, owner_path)
        require(owner["actions"] == [] and owner["pending"] is None, "production owner")
    if ROOT + "/shadow" not in children:
        return None
    clock = read(pin, CLOCK)
    require(clock["writer"] == WRITER and clock["mode"] == "shadow" and not clock["pending"], "shadow owner")
    latest = read(pin, receipt(clock["slot"]))
    require(digest(latest) == clock["receipt_sha256"], "previous receipt")
    return clock


def plan(now, previous, event):
    if not previous:
        require(event == "workflow_dispatch", "manual start required")
    start = stamp(previous["started_at"]) if previous else now
    end = start + timedelta(days=7)
    slot = now.strftime("%Y%m%d%H")
    if previous:
        require(start <= stamp(previous["observed_at"]) <= now, "order")
        if previous["slot"] == slot or previous["closed"]:
            return None
    return {"writer": WRITER, "mode": "shadow", "pending": None, "started_at": start.isoformat(),
            "review_after": end.isoformat(), "slot": slot, "observed_at": now.isoformat(),
            "samples": 1 + (previous["samples"] if previous else 0),
            "max_gap_s": max(previous["max_gap_s"], int((now - stamp(previous["observed_at"])).total_seconds()))
            if previous else 0, "closed": now >= end, "handoff_authorized": False}


def body(pin, clock, report):
    require(re.fullmatch("[0-9a-f]{40}", pin) and pin == report["base"], "parent")
    require(clock["receipt_sha256"] == digest(report) and clock["writer"] == WRITER, "lock")
    ops = [{"key": "header", "value": {"summary": "MLB shadow parity " + clock["slot"], "parentCommit": pin}}]
    for path, value in [(receipt(clock["slot"]), report), (CLOCK, clock)]:
        ops.append({"key": "file", "value": {"path": path, "encoding": "base64",
                                              "content": base64.b64encode(packed(value)).decode()}})
    return b"".join(packed(op) + b"\n" for op in ops)


def verify(pin, clock, report, baseline):
    require(protected(pin) == baseline, "non-shadow diff")
    require(fence(pin) == clock and read(pin, receipt(clock["slot"])) == report, "readback")


def run(now, event, run_id):
    global STAGE
    require(os.environ.get("HF_TOKEN"), "binding")
    require(os.environ.get("GITHUB_WORKFLOW_REF") == WRITER and event in ("schedule", "workflow_dispatch"),
            "untrusted ref")
    require(re.fullmatch("[0-9]+", run_id), "run")
    # Bounded December run, including a final sample after 168 hours.
    if not (datetime(2026, 12, 15, tzinfo=UTC) <= now < datetime(2026, 12, 24, tzinfo=UTC)):
        print("Outside the approved window")
        return
    for attempt in range(3):
        STAGE = "fence"
        pin = revision()
        previous = fence(pin)
        if attempt:
            require(previous == initial, "competing writer")
        initial = previous
        clock = plan(now, previous, event)
        if clock is None:
            print("Closed or already sampled")
            return
        STAGE = "baseline"
        path = receipt(clock["slot"])
        require(read(pin, path, True) is None, "slot collision")
        baseline = protected(pin)
        report = {"base": pin, "run_id": run_id, "protected_sha256": digest(baseline),
                  "observed_at": clock["observed_at"], "checks": observe(pin, now)}
        clock["receipt_sha256"] = digest(report)
        STAGE = "conditional-write"
        try:
            # One conditional commit acquires the slot and publishes both files, or neither.
            oid = request(API + "/commit/main", body(pin, clock, report))["commitOid"]
        except HTTPError as exc:
            if exc.code in (409, 412) and attempt < 2:
                continue
            raise
        STAGE = "readback"
        verify(oid, clock, report, baseline)
        print("Shadow receipt and protected tree verified. No ownership transfer.")
        return


if __name__ == "__main__":
    try:
        run(datetime.now(UTC), os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_RUN_ID"])
    except Exception as error:
        print(f"Shadow stopped at {STAGE} ({type(error).__name__}, HTTP {getattr(error, 'code', '-')})")
        sys.exit(1)
