"""TheOddsAPI key rotation, fetching and usage logging."""

import json
import random
import sqlite3
from datetime import datetime, timezone
from typing import Optional, Tuple

from ..config import (
    API_KEYS, API_STATE_FILE, API_URL_BASE, DB_PATH, MARKETS,
    RAW_DIR, REGIONS, SCRIPT_VERSION, SPORT_KEYS, SPORT_KEY as _CONFIG_SPORT_KEY,
    _sb_client, _session,
)
from ..log import log_error, log_info, log_ok, log_warn
from ..odds_math import is_game_live

import abet_credit_receipts
import abet_odds_cadence as cadence

CONSUMER = "hf-mlb"


def probe_credit(slot, key):
    """Free provider balance check, using the same receipt sink as paid fetches."""
    return abet_credit_receipts.get(_session, CONSUMER, slot, "sports",
                                    "https://api.the-odds-api.com/v4/sports",
                                    params={"apiKey": key}, timeout=20)


SPORT_KEY = _CONFIG_SPORT_KEY


# ==========================================================================
# API KEY MANAGER — matches v006 algorithm
# ==========================================================================

class APIKeyManager:
    """Smart API key rotation with actual credit tracking from API response headers.
    Algorithm (v006): sort by credits_remaining descending, pick randomly from
    keys with >= 80% of average credits remaining."""

    def __init__(self):
        self.env_keys = API_KEYS          # [(key_str, "API_N"), ...] from env
        self.state_file = API_STATE_FILE
        self.selected_key = None
        self.selected_id = None
        self.state = self._load_state()

    def _load_state(self) -> dict:
        """Build state from env vars, merge with persisted credit data.
        Priority: local file > Supabase > fresh defaults."""
        # Build base from env vars
        keys_list = []
        for key_val, kid in self.env_keys:
            keys_list.append({
                "id": kid,
                "key": key_val,
                "active": True,
                "credits_remaining": 500,
                "credits_used": 0,
                "total_requests": 0,
                "last_used": None,
            })

        # Try to merge persisted credit data
        persisted = None

        # Local file first (fastest)
        if self.state_file.exists():
            try:
                persisted = json.loads(self.state_file.read_text())
            except Exception:
                pass

        # Supabase fallback (persistent across container restarts)
        if not persisted and _sb_client:
            try:
                persisted = _sb_client.get_api_key_state()
            except Exception:
                pass

        if persisted:
            # Handle both list and dict formats for keys
            p_keys = persisted.get("keys", [])
            if isinstance(p_keys, list):
                credit_map = {k["id"]: k for k in p_keys if isinstance(k, dict)}
            elif isinstance(p_keys, dict):
                credit_map = p_keys
            else:
                credit_map = {}

            merged = 0
            for key_data in keys_list:
                kid = key_data["id"]
                if kid in credit_map:
                    p = credit_map[kid]
                    key_data["credits_remaining"] = p.get(
                        "credits_remaining", p.get("requests_remaining", 500))
                    key_data["credits_used"] = p.get("credits_used", 0)
                    key_data["total_requests"] = p.get("total_requests", 0)
                    key_data["last_used"] = p.get("last_used")
                    key_data["active"] = p.get("active", True)
                    merged += 1

            if merged > 0:
                src = "file" if self.state_file.exists() else "Supabase"
                log_info(f"Merged persisted credit data from {src} for {merged} keys")

        state = {
            "keys": keys_list,
            # Quota period this state belongs to. get_key() resets credits ONLY
            # when this changes, never because the pool ran dry.
            "period": (persisted or {}).get(
                "period", datetime.now(timezone.utc).strftime("%Y-%m")),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self._save_state(state)
        return state

    def _save_state(self, state=None):
        """Save state to local JSON file."""
        if state is None:
            state = self.state
        try:
            state["updated_at"] = datetime.now(timezone.utc).isoformat()
            self.state_file.write_text(json.dumps(state, indent=2, default=str))
        except Exception:
            pass

    def probe_balances(self) -> int:
        """Seed TRUE per-key balances from TheOddsAPI at ZERO credit cost.

        TheOddsAPI documents /v4/sports as free:
            "Calls to the /sports endpoint will not affect the quota usage."
            "This endpoint does not count against the usage quota."
        and it still returns the same usage headers as the billed endpoints:
            x-requests-remaining  credits left until the quota resets
            x-requests-used       credits used since the last quota reset

        This matters because the HuggingFace Space filesystem is EPHEMERAL: any
        credit figure we persist locally is destroyed on the next restart, and
        launcher.seed_api_state() rewrites every key to a fabricated 500/0 on
        boot. Rather than trying to REMEMBER usage across restarts, we ASK the
        authority that owns the number — for free, as often as we like.

        Best-effort by design: a probe failure leaves that key's prior values
        untouched rather than raising, so a network blip can never halt the
        monitor. Returns the number of keys successfully probed.
        """
        probed = 0
        try:
            for k in self.state.get("keys", []):
                try:
                    r = probe_credit(k["id"], k["key"])
                    if r.status_code == 401:
                        k["active"] = False
                        log_warn(f"{k['id']} rejected by TheOddsAPI (401) — marked inactive")
                        continue
                    if not r.ok:
                        continue
                    try:
                        cadence.update_catalog(r.json(), datetime.now(timezone.utc).timestamp())
                    except ValueError:
                        pass  # Usage headers remain valid without a catalog body.
                    rem = r.headers.get("x-requests-remaining")
                    used = r.headers.get("x-requests-used")
                    if rem is None and used is None:
                        log_warn(f"{k['id']} probe returned no usage headers "
                                 f"(HTTP {r.status_code}) — keeping prior values")
                        continue
                    if rem is not None:
                        k["credits_remaining"] = int(float(rem))
                        k["active"] = True
                    if used is not None:
                        k["credits_used"] = int(float(used))
                    probed += 1
                    log_info(f"{k['id']}: {k.get('credits_remaining')} remaining / "
                             f"{k.get('credits_used')} used  (free probe, 0 credits)")
                except Exception as e:
                    log_warn(f"{k['id']} probe failed ({e}) — keeping prior values")
        finally:
            abet_credit_receipts.flush_consumer(CONSUMER)
        if probed:
            self.state["period"] = self._current_period()
            self.state["probed_at"] = datetime.now(timezone.utc).isoformat()
            self._save_state()
        pool = sum(k.get("credits_remaining", 0)
                   for k in self.state.get("keys", []) if k.get("active", True))
        log_info(f"Balance probe complete: {probed} keys, {pool} credits available "
                 f"(cost: 0 credits)")
        return probed

    def probe_if_due(self) -> bool:
        """Probe balances once per process start, then once per calendar day.

        APIKeyManager is constructed once per cycle, so an unconditional probe
        would issue 9 (free) requests every cycle. Gating on a module-level
        marker means: every container restart re-learns the true balances
        immediately — which is the whole point, since the Space filesystem is
        ephemeral and launcher.seed_api_state() fabricates 500/0 on boot — and
        then refreshes daily to catch drift from any out-of-band usage.
        """
        cadence.refresh(self, datetime.now(timezone.utc).timestamp())
        return cadence.paid_key(CONSUMER) is not None

    def _current_period(self) -> str:
        """Quota period identifier. TheOddsAPI quotas reset monthly."""
        return datetime.now(timezone.utc).strftime("%Y-%m")

    def get_key(self) -> Tuple[str, str]:
        """Select best key: most credits remaining, random from top pool.
        Matches v006 algorithm."""
        all_keys = self.state.get("keys", [])

        # Filter to active keys with credits
        available = [k for k in all_keys
                     if k.get("active", True) and k.get("credits_remaining", 0) >= cadence.POLL_COST]

        if not available:
            # LEGITIMATE rollover only: the quota genuinely resets on a calendar
            # boundary. Re-enable the keys and re-probe for the TRUE balances.
            #
            # This replaces a block that, when the pool emptied, simply wrote
            # credits_remaining=500 / credits_used=0 onto every key and carried
            # on requesting. That converted "we are out of budget" into "we have
            # full budget" — a fabricated green that hid depletion completely and
            # kept hammering the API until the 401s started.
            period = self._current_period()
            if self.state.get("period") != period:
                log_info(f"Quota period rolled over -> {period}; re-probing balances")
                self.state["period"] = period
                for k in all_keys:
                    k["active"] = True
                self._save_state()
                self.probe_balances()          # free, authoritative
                available = [k for k in self.state.get("keys", [])
                             if k.get("active", True)
                             and k.get("credits_remaining", 0) >= cadence.POLL_COST]

        if not available:
            log_error(
                "All TheOddsAPI keys are depleted or inactive — odds fetching is "
                "HALTED until the quota period rolls over. No further credits "
                "will be spent. Credits are NOT being reset: the previous "
                "behaviour fabricated 500 credits per key and kept requesting.",
                critical=True)
            return "", ""

        # Sort by credits_remaining descending (most credits first)
        available.sort(key=lambda x: x.get("credits_remaining", 0), reverse=True)

        # Pool: keys with >= 80% of average credits remaining
        total_credits = sum(k["credits_remaining"] for k in available)
        avg_credits = total_credits / len(available)
        good_keys = [k for k in available
                     if k["credits_remaining"] >= avg_credits * 0.8]
        if not good_keys:
            good_keys = available

        selected = random.choice(good_keys)
        self.selected_key = selected["key"]
        self.selected_id = selected["id"]

        log_info(f"API Key: {selected['id']} — "
                 f"{selected['credits_remaining']} credits remaining "
                 f"(pool: {total_credits} across {len(available)} active keys)")
        return self.selected_key, self.selected_id

    def update_credits(self, credits_remaining: int, credits_used: int = None):
        """Update selected key with ACTUAL credits from x-requests-remaining header."""
        if not self.selected_id:
            return
        for key_data in self.state.get("keys", []):
            if key_data["id"] == self.selected_id:
                old_remaining = key_data.get("credits_remaining", 500)
                key_data["credits_remaining"] = credits_remaining
                if credits_used is not None:
                    key_data["credits_used"] = credits_used
                else:
                    key_data["credits_used"] = 500 - credits_remaining
                key_data["last_used"] = datetime.now(timezone.utc).isoformat()
                key_data["total_requests"] = key_data.get("total_requests", 0) + 1

                delta = old_remaining - credits_remaining
                if delta > 0:
                    log_info(f"Credits consumed: {delta} "
                             f"({old_remaining} → {credits_remaining})")
                break
        self._save_state()

    def mark_dead(self, key_id: str = None):
        """Mark a key as inactive (e.g., 401 unauthorized)."""
        kid = key_id or self.selected_id
        if not kid:
            return
        for key_data in self.state.get("keys", []):
            if key_data["id"] == kid:
                key_data["active"] = False
                key_data["credits_remaining"] = 0
                log_warn(f"Marked {kid} as INACTIVE (dead key)")
                break
        self._save_state()

    def push_to_supabase(self):
        """Push full key state to Supabase for persistence + dashboard."""
        if not _sb_client:
            return
        try:
            keys_info = []
            for key_data in self.state.get("keys", []):
                keys_info.append({
                    "id": key_data["id"],
                    "active": key_data.get("active", True),
                    "credits_remaining": key_data.get("credits_remaining", 0),
                    "credits_used": key_data.get("credits_used", 0),
                    "total_requests": key_data.get("total_requests", 0),
                    "last_used": key_data.get("last_used"),
                })
            active_keys = [k for k in keys_info if k["active"]]
            state = {
                "keys": keys_info,
                "total_keys": len(keys_info),
                "active_keys": len(active_keys),
                "total_credits": sum(k["credits_remaining"] for k in active_keys),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            _sb_client.push_api_key_state(state)
            log_info("API key state pushed to Supabase")
        except Exception as e:
            log_warn(f"Supabase key push failed: {e}")


# ==========================================================================
# FETCH AND STORE ODDS
# ==========================================================================

def _log_api_usage(key_id: str, credits_used: int, credits_remaining: int,
                   games_count: int, bookmakers_count: int, sport_key: str):
    """Log API usage to BOTH SQLite (ephemeral cache) and Supabase (persistent)."""
    ts = datetime.now(timezone.utc).isoformat()

    # SQLite (ephemeral in-container cache)
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("""INSERT INTO api_usage
            (timestamp, credits_used, credits_remaining, api_key_used, games_count)
            VALUES (?,?,?,?,?)""",
            (ts, credits_used, credits_remaining, key_id, games_count))
        conn.commit()
        conn.close()
    except Exception as e:
        log_warn(f"SQLite api_usage write failed: {e}")

    # Supabase (persistent across restarts)
    if _sb_client:
        _sb_client.record_api_usage(
            api_key_id=key_id,
            credits_used=credits_used,
            credits_remaining=credits_remaining,
            games_count=games_count,
            bookmakers_count=bookmakers_count,
            regions=REGIONS,
            sport_key=sport_key,
        )


def fetch_odds(api_mgr: APIKeyManager) -> Tuple[Optional[list], Optional[int]]:
    """Fetch odds and flush all queued credit receipts in one batched commit."""
    try:
        return _fetch_odds_impl(api_mgr)
    finally:
        abet_credit_receipts.flush_consumer(CONSUMER)


def _fetch_odds_impl(api_mgr: APIKeyManager) -> Tuple[Optional[list], Optional[int]]:
    """Fetch ALL odds from TheOddsAPI — single call for h2h/spreads/totals.
    Reads actual x-requests-remaining from headers (v006 parity).
    Handles dead/depleted keys (401) by marking inactive and cycling through
    ALL available keys until one works."""
    global SPORT_KEY

    # Try each sport key until we get games
    sport_key = cadence.paid_key(CONSUMER)
    if sport_key:
        # Retry loop: cycle through keys on 401 (dead/depleted)
        max_retries = len(API_KEYS)
        for attempt in range(max_retries):
            api_key, key_id = api_mgr.get_key()
            if not api_key:
                log_error("No active API keys remaining", critical=True)
                return None, None

            try:
                url = f"{API_URL_BASE}/{sport_key}/odds"
                params = {
                    'apiKey': api_key,
                    'regions': REGIONS,
                    'markets': MARKETS,
                    'oddsFormat': 'decimal',
                    'dateFormat': 'iso',
                    'includeBetLimits': 'true'
                }
                log_info(f"Fetching odds ({sport_key}) with {key_id} "
                         f"(attempt {attempt + 1}/{max_retries})...")
                if not cadence.allow_paid(CONSUMER):
                    log_warn("Paid poll skipped by UTC slot or daily credit cap")
                    return None, None
                resp = abet_credit_receipts.get(
                    _session, CONSUMER, key_id, "odds", url, params=params, timeout=30,
                    sport=sport_key, attempt=attempt + 1)

                # 401 = dead key or depleted credits — mark inactive, try next
                if resp.status_code == 401:
                    log_warn(f"{key_id} returned 401 — marking as inactive")
                    api_mgr.mark_dead(key_id)
                    if resp.headers.get("x-requests-last") != "0":
                        return None, None
                    cadence.release_uncharged(CONSUMER)
                    continue  # Try next key

                # Read ACTUAL credit info from API response headers
                credits_remaining = int(resp.headers.get('x-requests-remaining', 0))
                credits_used = int(resp.headers.get('x-requests-used', 0))

                # Update key state with real header values
                api_mgr.update_credits(credits_remaining, credits_used)

                if resp.status_code == 200:
                    data = resp.json()
                    if not data and len(SPORT_KEYS) > 1 and sport_key != SPORT_KEYS[-1]:
                        log_warn(f"{sport_key} returned 0 games — trying next sport key...")
                        break  # Break retry loop, continue sport key loop

                    # Count stats
                    ml = sp = to = 0
                    bookmaker_set = set()
                    live_games = 0
                    for g in data:
                        if is_game_live(g.get('commence_time', '')):
                            live_games += 1
                        for bm in g.get('bookmakers', []):
                            bookmaker_set.add(bm['key'])
                            for mkt in bm.get('markets', []):
                                n = len(mkt.get('outcomes', []))
                                if mkt['key'] == 'h2h': ml += n
                                elif mkt['key'] == 'spreads': sp += n
                                elif mkt['key'] == 'totals': to += n

                    SPORT_KEY = sport_key
                    log_ok(f"Fetched {len(data)} games from {sport_key} — "
                           f"ML:{ml} SP:{sp} TO:{to} — "
                           f"{credits_remaining} credits left ({key_id})")

                    # Save raw JSON with enriched metadata (v006 format)
                    ts_str = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
                    raw_file = RAW_DIR / f"raw_odds_unified_{ts_str}.json"
                    save_data = {
                        'fetch_timestamp': datetime.now(timezone.utc).isoformat(),
                        'script_version': SCRIPT_VERSION,
                        'sport_key': sport_key,
                        'credits_remaining': credits_remaining,
                        'credits_used': credits_used,
                        'regions': REGIONS,
                        'total_games': len(data),
                        'live_games': live_games,
                        'unique_bookmakers': sorted(list(bookmaker_set)),
                        'bookmakers_count': len(bookmaker_set),
                        'moneyline_count': ml,
                        'spread_count': sp,
                        'total_count': to,
                        'api_key_used': key_id,
                        'games': data,
                    }
                    with open(raw_file, 'w') as f:
                        json.dump(save_data, f, indent=2)
                    log_ok(f"Raw data saved: {raw_file.name}")

                    # Log API usage to BOTH SQLite and Supabase
                    _log_api_usage(key_id, credits_used, credits_remaining,
                                   len(data), len(bookmaker_set), sport_key)

                    return data, credits_remaining

                elif resp.status_code == 422:
                    log_warn(f"{sport_key} not available (422) — trying next...")
                    break  # Break retry loop, continue sport key loop
                else:
                    log_error(f"API error for {sport_key}: {resp.status_code} — "
                              f"{resp.text[:200]}")
                    return None, None

            except Exception as e:
                log_error(f"Fetch failed for {sport_key} with {key_id}", e)
                return None, None
        else:
            # All retries exhausted for this sport key
            log_error(f"All {max_retries} API keys returned 401 for {sport_key}",
                      critical=True)
            return None, None

    log_warn("All sport keys returned 0 games")
    return [], 0
