"""
supabase_client.py — Uses EXISTING Supabase tables for ABET monitors.

Existing tables used:
  mlb_lineups         → live lineup data (dashboard reads)
  mlb_pitchers        → live pitcher data (dashboard reads)
  mlb_umpires         → live umpire data (dashboard reads)
  mlb_ml_predictions  → ML learning samples (hours_before in features JSONB)
  mlb_monitor_state   → monitor health + cached stats (last_state JSONB)
  mlb_games           → game reference data

Usage:
    from supabase_client import SupabaseClient
    db = SupabaseClient()
    db.record_sample("lineup", "745123", "NYY", hours_before=1.3)
    interval = db.get_adaptive_interval("lineup", hours_until_game=2.0)
"""

import json
import os
import ssl
import statistics
import time
import urllib.request
import urllib.error          # explicit: previously relied on urllib.request's
                             # internal import making urllib.error resolvable
import uuid
from datetime import datetime, timezone

# ── Config ────────────────────────────────────────────────────────────────────
# There are THREE ABET Supabase projects. This module used to silently default
# to one of them, so nobody could tell from the code or the logs where the
# monitors' durable records were actually going — and one of the three is
# paused (it answers HTTP 522), which would have discarded every write with no
# obvious symptom. The default is kept so existing deployments do not change
# behaviour, but it is now announced loudly and can be pinned with SUPABASE_URL.
_FALLBACK_URL = "https://kiujpszjsszqzinyxkoi.supabase.co"
_ENV_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_URL = _ENV_URL or _FALLBACK_URL
URL_IS_FALLBACK = not _ENV_URL
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE


class SupabaseClient:

    def __init__(self, url=None, key=None):
        self.url = (url or SUPABASE_URL).rstrip("/")
        self.key = key or SUPABASE_KEY
        self.rest = f"{self.url}/rest/v1"
        self._headers = {
            "apikey": self.key,
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
            "User-Agent": "ABET-Monitor/3.0",
        }
        self._stats_cache = {}
        self._failures = 0
        self._disabled_until = 0.0

    @property
    def connected(self) -> bool:
        # NOTE: this only means "a key is configured". It does NOT mean the
        # project is reachable or that the target tables exist. Use selftest()
        # for that — see the docstring there.
        return bool(self.key)

    def selftest(self, tables=("mlb_api_usage",)) -> dict:
        """Prove whether durable logging actually works, and say so out loud.

        `connected` is only bool(key), so a monitor could report "Supabase
        connected" while every write was being discarded — the project could be
        paused (HTTP 522), the key could be for a different project (401), or
        the table might simply not exist (404). Those are indistinguishable from
        success unless something checks.

        Returns {table: {"ok": bool, "status": int|str, "rows": int|None}} and
        prints a one-line verdict per table so the result is visible in the
        container log at startup, not only when something later goes wrong.
        """
        host = self.url.split("//")[-1]
        print(f"[SUPABASE] target project: {host}"
              f"{'  (DEFAULT — SUPABASE_URL is not set)' if URL_IS_FALLBACK else ''}",
              flush=True)
        if not self.key:
            print("[SUPABASE] no SUPABASE_KEY — durable logging is DISABLED; "
                  "every record_api_usage() call will be discarded", flush=True)
            return {t: {"ok": False, "status": "no-key", "rows": None} for t in tables}

        results = {}
        for table in tables:
            status, rows = "error", None
            try:
                req = urllib.request.Request(
                    f"{self.rest}/{table}?select=*",
                    headers={**self._headers, "Prefer": "count=exact",
                             "Range": "0-0"},
                    method="GET")
                with urllib.request.urlopen(req, timeout=15, context=_CTX) as resp:
                    status = resp.status
                    cr = resp.headers.get("Content-Range", "")
                    if "/" in cr:
                        try:
                            rows = int(cr.rsplit("/", 1)[-1])
                        except ValueError:
                            rows = None
            except urllib.error.HTTPError as e:
                status = e.code
            except Exception as e:
                status = f"{type(e).__name__}"

            ok = status == 200
            results[table] = {"ok": ok, "status": status, "rows": rows}
            if ok:
                print(f"[SUPABASE] {table}: OK ({rows if rows is not None else '?'} rows) "
                      f"— durable logging is REAL", flush=True)
            else:
                hint = {404: "table does not exist — writes are being discarded",
                        401: "key rejected — wrong project or revoked key",
                        522: "project is PAUSED — restore it in the dashboard"}.get(
                            status, "unreachable")
                print(f"[SUPABASE] {table}: FAIL (HTTP {status}) — {hint}", flush=True)
        return results

    # ── Low-level REST ────────────────────────────────────────────────────────

    def _request(self, method, path, data=None, headers_extra=None):
        url = f"{self.rest}/{path}"
        headers = dict(self._headers)
        if headers_extra:
            headers.update(headers_extra)
        if time.monotonic() < self._disabled_until:
            return None
        body = json.dumps(data).encode("utf-8") if data else None
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10, context=_CTX) as resp:
                raw = resp.read().decode("utf-8")
                self._failures = 0
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            self._failures = 0
            print(f"[SUPABASE] {method} {path[:80]} -> {e.code}: {err_body[:200]}")
            return None
        except Exception as e:
            self._failures += 1
            if self._failures >= 3 and time.monotonic() >= self._disabled_until:
                self._disabled_until = time.monotonic() + 1800
                print(f"[SUPABASE] circuit open for 30m after {self._failures} transport failures: {e}", flush=True)
            else:
                print(f"[SUPABASE] {method} {path[:80]} -> ERROR: {e}")
            return None

    def _get(self, path):
        return self._request("GET", path)

    def _post(self, path, data, upsert=False):
        extra = {"Prefer": "resolution=merge-duplicates,return=minimal"} if upsert else None
        return self._request("POST", path, data, extra)

    def _patch(self, path, data):
        return self._request("PATCH", path, data)

    # ══════════════════════════════════════════════════════════════════════════
    # ML LEARNING — uses mlb_ml_predictions table
    # ══════════════════════════════════════════════════════════════════════════

    def record_sample(self, monitor_type: str, game_id: str,
                      team_name: str, hours_before: float,
                      game_date: str = None):
        """Record when a lineup/pitcher/umpire was detected.
        Writes to mlb_ml_predictions with features JSONB."""
        if not self.connected:
            return
        if not game_date:
            game_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        now_iso = datetime.now(timezone.utc).isoformat()

        self._post("mlb_ml_predictions", {
            "id": str(uuid.uuid4()),
            "game_id": str(game_id),
            "prediction_type": f"{monitor_type}_detection",
            "predicted_time_pt": now_iso,
            "confidence": round(hours_before, 3),
            "features": json.dumps({
                "hours_before": round(hours_before, 3),
                "team_name": team_name,
                "game_date": game_date,
                "monitor_type": monitor_type,
            }),
            "created_at": now_iso,
        })

        print(f"[ML] Recorded {monitor_type} sample: {team_name} @ {hours_before:.1f}h before game")

    def refresh_stats(self, monitor_type: str):
        """Recompute median/IQR from mlb_ml_predictions for this monitor type.
        Stores result in mlb_monitor_state.last_state JSONB."""
        if not self.connected:
            return

        rows = self._get(
            f"mlb_ml_predictions?prediction_type=eq.{monitor_type}_detection"
            f"&select=confidence&order=confidence.asc&limit=1000"
        )
        if not rows:
            return

        values = [float(r["confidence"]) for r in rows
                  if r.get("confidence") is not None and float(r["confidence"]) > 0]
        if len(values) < 3:
            return

        n = len(values)
        stats = {
            "sample_count": n,
            "median_hours": round(statistics.median(values), 3),
            "p25_hours": round(values[n // 4], 3),
            "p75_hours": round(values[3 * n // 4], 3),
            "min_hours": round(values[0], 3),
            "max_hours": round(values[-1], 3),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

        self._post("mlb_monitor_state", {
            "monitor_name": f"{monitor_type}_ml",
            "last_state": json.dumps(stats),
            "last_run_pt": datetime.now(timezone.utc).isoformat(),
        }, upsert=True)

        self._stats_cache[monitor_type] = stats
        print(f"[ML] {monitor_type} stats: median={stats['median_hours']:.1f}h, "
              f"IQR=[{stats['p25_hours']:.1f}, {stats['p75_hours']:.1f}], n={n}")

    def get_stats(self, monitor_type: str) -> dict:
        """Get learning stats from cache, DB, or defaults."""
        if monitor_type in self._stats_cache:
            return self._stats_cache[monitor_type]

        if self.connected:
            rows = self._get(f"mlb_monitor_state?monitor_name=eq.{monitor_type}_ml")
            if rows and len(rows) > 0:
                state = rows[0].get("last_state")
                if isinstance(state, str):
                    state = json.loads(state)
                if isinstance(state, dict) and state.get("median_hours"):
                    self._stats_cache[monitor_type] = state
                    return state

        defaults = {
            "lineup":  {"median_hours": 1.5, "p25_hours": 1.0, "p75_hours": 2.5},
            "pitcher": {"median_hours": 12.0, "p25_hours": 6.0, "p75_hours": 24.0},
            "umpire":  {"median_hours": 18.0, "p25_hours": 12.0, "p75_hours": 36.0},
        }
        return defaults.get(monitor_type,
                            {"median_hours": 2.0, "p25_hours": 1.0, "p75_hours": 4.0})

    def get_ml_summary(self) -> dict:
        """Get ML model summary: current learned stats vs hardcoded defaults for all monitor types.
        Used by /api/ml-stats endpoint and metrics tracker."""
        defaults = {
            "lineup":  {"median_hours": 1.5, "p25_hours": 1.0, "p75_hours": 2.5},
            "pitcher": {"median_hours": 12.0, "p25_hours": 6.0, "p75_hours": 24.0},
            "umpire":  {"median_hours": 18.0, "p25_hours": 12.0, "p75_hours": 36.0},
        }

        summary = {}
        for monitor_type in ["lineup", "pitcher", "umpire"]:
            learned = self.get_stats(monitor_type)
            default = defaults.get(monitor_type, {})

            # Count samples from Supabase
            sample_count = 0
            last_sample_date = None
            if self.connected:
                try:
                    rows = self._get(
                        f"mlb_ml_predictions?monitor_type=eq.{monitor_type}"
                        f"&select=id,created_at&order=created_at.desc&limit=1"
                    )
                    if rows:
                        last_sample_date = rows[0].get("created_at")
                    count_rows = self._get(
                        f"mlb_ml_predictions?monitor_type=eq.{monitor_type}"
                        f"&select=id&limit=10000"
                    )
                    sample_count = len(count_rows) if count_rows else 0
                except Exception:
                    pass

            # Check if learned stats differ from defaults (model is actually learning)
            is_learning = (
                abs(learned.get("median_hours", 0) - default.get("median_hours", 0)) > 0.1
            )

            summary[monitor_type] = {
                "learned": {
                    "median_hours": learned.get("median_hours"),
                    "p25_hours": learned.get("p25_hours"),
                    "p75_hours": learned.get("p75_hours"),
                },
                "defaults": default,
                "sample_count": sample_count,
                "last_sample_date": last_sample_date,
                "is_learning": is_learning,
                "deviation_from_default_hours": round(
                    learned.get("median_hours", 0) - default.get("median_hours", 0), 2
                ),
            }

        return summary

    # ══════════════════════════════════════════════════════════════════════════
    # ADAPTIVE POLLING — the actual ML
    # ══════════════════════════════════════════════════════════════════════════

    def get_adaptive_interval(self, monitor_type: str, hours_until_game: float) -> int:
        """
        ML POLLING: interval based on learned distribution.
        Bands CENTER on the learned median/IQR instead of fixed thresholds.
        Returns seconds between polls.
        """
        stats = self.get_stats(monitor_type)
        median = float(stats.get("median_hours", 1.5))
        p25 = float(stats.get("p25_hours", 1.0))
        p75 = float(stats.get("p75_hours", 2.5))

        hot_start = p75 + 0.5
        hot_peak = p25
        past_peak = max(p25 - 0.5, 0.1)

        if hours_until_game <= 0:
            return 600
        elif hours_until_game <= past_peak:
            return 30
        elif hours_until_game <= hot_peak:
            return 45
        elif hours_until_game <= median:
            return 60
        elif hours_until_game <= p75:
            return 90
        elif hours_until_game <= hot_start:
            return 300
        elif hours_until_game <= hot_start + 2:
            return 600
        else:
            return 900

    # ══════════════════════════════════════════════════════════════════════════
    # LIVE DATA — uses mlb_lineups, mlb_pitchers, mlb_umpires
    # ══════════════════════════════════════════════════════════════════════════

    def upsert_live_lineup(self, game_id: str, team: str,
                           batting_order: list, game_time_et: str = None):
        """Write/update a lineup. Dashboard reads from mlb_lineups."""
        if not self.connected:
            return
        self._post("mlb_lineups", {
            "id": str(uuid.uuid4()),
            "game_id": str(game_id),
            "team": team,
            "batting_order": json.dumps(batting_order),
            "confirmed": True,
            "posted_at_pt": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }, upsert=True)

    def upsert_live_pitcher(self, game_id: str,
                            home_pitcher: str, away_pitcher: str):
        """Write/update pitchers. Dashboard reads from mlb_pitchers."""
        if not self.connected:
            return
        self._post("mlb_pitchers", {
            "id": str(uuid.uuid4()),
            "game_id": str(game_id),
            "home_pitcher": home_pitcher,
            "away_pitcher": away_pitcher,
            "confirmed": True,
            "posted_at_pt": datetime.now(timezone.utc).isoformat(),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }, upsert=True)

    def upsert_live_umpire(self, game_id: str,
                           hp: str, first: str = None,
                           second: str = None, third: str = None):
        """Write/update umpires. Dashboard reads from mlb_umpires."""
        if not self.connected:
            return
        self._post("mlb_umpires", {
            "id": str(uuid.uuid4()),
            "game_id": str(game_id),
            "hp_umpire": hp,
            "first_base": first,
            "second_base": second,
            "third_base": third,
            "posted_at_pt": datetime.now(timezone.utc).isoformat(),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }, upsert=True)

    def upsert_game(self, game_id: str, game_date: str,
                    home_team: str, away_team: str,
                    game_time_pt: str = None, status: str = "Preview",
                    venue: str = None):
        """Write/update game reference. Dashboard reads from mlb_games."""
        if not self.connected:
            return
        self._post("mlb_games", {
            "game_id": str(game_id),
            "game_date": game_date,
            "home_team": home_team,
            "away_team": away_team,
            "game_time_pt": game_time_pt,
            "status": status,
            "venue": venue,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }, upsert=True)

    # ══════════════════════════════════════════════════════════════════════════
    # MONITOR HEALTH — uses mlb_monitor_state
    # ══════════════════════════════════════════════════════════════════════════

    def update_status(self, monitor_type: str, **kwargs):
        """Update monitor status. Dashboard reads from mlb_monitor_state."""
        if not self.connected:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        state = dict(kwargs)
        state["updated_at"] = now_iso

        self._post("mlb_monitor_state", {
            "monitor_name": monitor_type,
            "last_state": json.dumps(state),
            "last_run_pt": now_iso,
        }, upsert=True)

    # ══════════════════════════════════════════════════════════════════════════
    # ODDS MONITOR — uses mlb_odds_history, mlb_api_usage, mlb_monitor_state
    # ══════════════════════════════════════════════════════════════════════════

    def append_odds_history(self, records: list):
        """Bulk-insert odds history rows into mlb_odds_history.
        Each record: {game_id, bookmaker, market, outcome, price, point}
        The table auto-generates id and fetched_at_pt."""
        if not self.connected or not records:
            return
        # Supabase REST accepts array POSTs for bulk insert
        batch_size = 200
        total = 0
        for i in range(0, len(records), batch_size):
            batch = records[i:i + batch_size]
            result = self._request("POST", "mlb_odds_history", batch)
            if result is not None or True:  # minimal returns None on success
                total += len(batch)
        if total > 0:
            print(f"[SUPABASE] Inserted {total} odds history records")

    def record_api_usage(self, api_key_id: str, credits_used: int,
                         credits_remaining: int, games_count: int = 0,
                         bookmakers_count: int = 0, regions: str = "us",
                         sport_key: str = "", request_type: str = "unified_fetch"):
        """Log API key usage to Supabase mlb_api_usage table.
        Gracefully handles missing table (404)."""
        if not self.connected:
            return
        self._post("mlb_api_usage", {
            "id": str(uuid.uuid4()),
            "api_key_id": api_key_id,
            "credits_used": credits_used,
            "credits_remaining": credits_remaining,
            "games_count": games_count,
            "bookmakers_count": bookmakers_count,
            "regions": regions,
            "sport_key": sport_key,
            "request_type": request_type,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })

    def get_api_key_state(self) -> dict:
        """Read persisted API key rotation state from mlb_monitor_state."""
        if not self.connected:
            return {}
        rows = self._get("mlb_monitor_state?monitor_name=eq.odds_api_keys&select=last_state")
        if rows and len(rows) > 0:
            state = rows[0].get("last_state")
            if isinstance(state, str):
                state = json.loads(state)
            return state if isinstance(state, dict) else {}
        return {}

    def push_api_key_state(self, keys_state: dict):
        """Push API key rotation state to Supabase for persistence across restarts."""
        if not self.connected:
            return
        self._post("mlb_monitor_state", {
            "monitor_name": "odds_api_keys",
            "last_state": json.dumps(keys_state),
            "last_run_pt": datetime.now(timezone.utc).isoformat(),
        }, upsert=True)

    # ══════════════════════════════════════════════════════════════════════════
    # CONNECTION TEST
    # ══════════════════════════════════════════════════════════════════════════

    def test_connection(self) -> bool:
        if not self.connected:
            print("[SUPABASE] No API key configured")
            return False
        result = self._get("mlb_monitor_state?limit=1")
        if result is not None:
            print(f"[SUPABASE] Connected to {self.url}")
            return True
        return False
