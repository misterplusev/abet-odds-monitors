"""UmpScorecards accuracy data for the MLB umpire card.

WHAT THIS IS
------------
umpscorecards.com publishes per-umpire strike-zone performance: how accurate a
plate umpire's calls are, how consistent the zone is, and how many runs their
misses move. That last number is directly bet-relevant, which is why it belongs
on the umpire card.

THE JOIN KEY IS THE UMPIRE'S NAME STRING
----------------------------------------
The API returns no id field of any kind — every row is keyed by `umpire` name
only. That sounds fragile, so it was measured before this module was written:

    93 real StatsAPI games across 7 days
    71 distinct home-plate umpires
    71 / 71 matched an UmpScorecards name EXACTLY  (100%)

So plain string equality is correct today. It will not stay correct forever — a
debut umpire, a punctuation change or an accented character will eventually miss.
When that happens the card must render exactly as it does today, minus the
scorecard block. A missing scorecard is NOT an error and must never block a post.

DESIGN RULES
------------
* Never raise. Every failure returns None and the caller degrades silently.
  This integration is strictly additive: it must never be able to take the
  umpire monitor down.
* One fetch per process, cached in memory. The monitor polls every couple of
  minutes; this data changes at most daily. Fetching per game would hammer a
  free third-party service for no benefit.
* A real browser User-Agent. Several hosts in this project reject urllib's
  default with Cloudflare 1010/403 — the same trap already bit the WS publisher.
* Render their numbers ourselves with visible credit. Do not hotlink their
  images.
"""

import os
import time
import urllib.parse
import urllib.request
import json

API_URL = "https://umpscorecards.com/api/umpires"
PROFILE_URL = "https://umpscorecards.com/data/single-umpire/"

# Verified 2026-08-14: /data/single-umpire/<Name> returns HTTP 200 and the page
# resolves that umpire. The /single_umpire/?umpire=<name> query form is WRONG —
# it 303-redirects to /data/single-umpire/null.

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

TIMEOUT = int(os.environ.get("UMPSCORECARD_TIMEOUT", "20"))
TTL_SEC = int(os.environ.get("UMPSCORECARD_TTL_SEC", str(6 * 3600)))
ENABLED = os.environ.get("UMPSCORECARD_ENABLED", "1") != "0"

# Below this many games the sample is too thin to present as fact. The card
# still shows the numbers but flags them, rather than implying a 3-game average
# carries the same weight as a 70-game one.
LOW_SAMPLE_N = 10

_cache = {"fetched_at": 0.0, "rows": None, "error": None}


def _fetch_rows():
    """Fetch and index the full umpire table. Returns {name: row} or None."""
    req = urllib.request.Request(API_URL, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise ValueError("unexpected payload shape: no 'rows' list")
    indexed = {}
    for r in rows:
        name = (r or {}).get("umpire")
        if isinstance(name, str) and name.strip():
            indexed[name.strip()] = r
    if not indexed:
        raise ValueError("payload contained no usable umpire rows")
    return indexed


def load(force: bool = False):
    """Return {name: row}, cached. Returns None if unavailable. Never raises."""
    if not ENABLED:
        return None
    now = time.time()
    if (not force and _cache["rows"] is not None
            and (now - _cache["fetched_at"]) < TTL_SEC):
        return _cache["rows"]
    try:
        indexed = _fetch_rows()
        _cache.update(fetched_at=now, rows=indexed, error=None)
        print(f"[UMPSCORECARD] loaded {len(indexed)} umpires", flush=True)
        return indexed
    except Exception as exc:
        _cache.update(fetched_at=now, error=str(exc))
        print(f"[UMPSCORECARD] unavailable ({exc}) — cards render without it",
              flush=True)
        # Keep any previously good data rather than discarding it on one blip.
        return _cache["rows"]


def _num(value):
    """Coerce to float, or None. Never raises."""
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def profile_url(name: str) -> str:
    """Public scorecard page for this umpire."""
    return PROFILE_URL + urllib.parse.quote(str(name).strip())


def lookup(name: str):
    """Scorecard summary for one umpire, or None.

    None means "no data" and the caller must render the card unchanged. It is
    not an error condition and must never be surfaced as one.
    """
    if not name or not isinstance(name, str):
        return None
    name = name.strip()
    if not name or name.upper() == "TBD":
        return None

    rows = load()
    if not rows:
        return None

    row = rows.get(name)
    if row is None:
        print(f"[UMPSCORECARD] no entry for {name!r} — rendering without it",
              flush=True)
        return None

    games = _num(row.get("n"))
    return {
        "umpire": name,
        "games": int(games) if games is not None else None,
        # percentages
        "accuracy": _num(row.get("overall_accuracy_wmean")),
        "expected_accuracy": _num(row.get("x_overall_accuracy_wmean")),
        "consistency": _num(row.get("consistency_wmean")),
        # accuracy relative to expected for the pitches actually faced;
        # a better signal than raw accuracy because it adjusts for difficulty
        "accuracy_above_expected": _num(row.get("accuracy_above_x_wmean")),
        # runs, not a percentage — must be labelled as such on the card
        "run_impact": _num(row.get("total_run_impact_mean")),
        "favor_abs": _num(row.get("favor_abs_mean")),
        "called_pitches": _num(row.get("called_pitches_sum")),
        "called_wrong": _num(row.get("called_wrong_sum")),
        "low_sample": (games is not None and games < LOW_SAMPLE_N),
        "url": profile_url(name),
    }


def status() -> dict:
    """Diagnostic snapshot for health surfaces. Never raises."""
    return {
        "enabled": ENABLED,
        "loaded": _cache["rows"] is not None,
        "umpire_count": len(_cache["rows"]) if _cache["rows"] else 0,
        "fetched_at": _cache["fetched_at"],
        "error": _cache["error"],
        "source": API_URL,
    }
