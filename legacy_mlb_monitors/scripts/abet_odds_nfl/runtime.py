"""One-cycle orchestration and the continuous monitor loop."""

import signal
import time
import traceback
from datetime import datetime, timedelta

import pytz

from . import config
from .charts import (
    generate_moneyline_charts, generate_spread_charts, generate_totals_charts,
)
from .config import (
    API_KEYS, Colors, DB_PATH, DISCORD_WEBHOOK_MONEYLINE, DISCORD_WEBHOOK_SPREADS,
    DISCORD_WEBHOOK_TOTALS, GENERATE_CHARTS, MARKETS, REGIONS, RUN_INTERVAL,
    SCRIPT_NAME, SCRIPT_VERSION, SEND_DISCORD, SIGNATURE, SOURCE_ID, SOURCE_SHA,
    SPORT_KEYS, SPORT_KEY, _sb_client, CHART_GATE_FILE, LOG_DIR,
    SCRIPTS_DIR, durable_state,
)
from .db import (HISTORY_RETAIN_DAYS, setup_database, snapshot_odds_history,
                  restore_odds_history)
from abet_chart_gate import append_log as append_gate_log, evaluate as chart_gate_evaluate
from abet_run_manifest import write as write_posted_manifest
from abet_supabase_restore import restore as supabase_restore
from abet_sport_db import norm_ct
from .discord import post_chart_to_discord, send_discord_alert
from .log import log_error, log_info, log_ok, log_warn
from .odds_math import abbreviate_team, is_game_live
from .sources import theoddsapi
from .store import store_odds

shutdown_requested = False


# ==========================================================================
# MAIN ITERATION
# ==========================================================================

def run_iteration() -> int:
    """Run one complete restore→fetch→store→chart→post→snapshot cycle."""
    try:
        if not setup_database():
            return 1

        # The runner is empty. Replay what previous runs collected BEFORE any
        # chart is drawn, or every chart shows exactly one point.
        # Supabase first — its credentials already exist on this repo. The HF
        # Dataset snapshot is additive and only fires if HF_TOKEN is present;
        # both use INSERT OR IGNORE so running both cannot double-count.
        restored = supabase_restore(DB_PATH, HISTORY_RETAIN_DAYS, _sb_client, norm_ct,
                                    log_info, log_warn)
        # Load the whole-file backup only into an EMPTY database. Reloading it
        # every cycle replaced the live file with the previous push and discarded
        # anything written since (this is how a restart could lose a cycle).
        try:
            _n = sqlite3.connect(DB_PATH).execute(
                "SELECT COUNT(*) FROM odds_history").fetchone()[0]
        except Exception:
            _n = 0
        if _n == 0:
            try:
                if durable_state.load_gzipped_db("odds_nfl.db.gz", str(DB_PATH)):
                    restored += 1
            except Exception:
                pass
        # Re-backfill created_at after durable load (durable DB may have NULL created_at)
        try:
            _c = sqlite3.connect(DB_PATH)
            _c.execute("UPDATE odds_history SET created_at = fetch_timestamp WHERE created_at IS NULL")
            _c.commit()
            _c.close()
        except Exception:
            pass
        restored += restore_odds_history()
        if not restored:
            log_warn("No prior odds history restored — charts this run will show "
                     "only the points collected in this cycle. Check SUPABASE_KEY "
                     "and HF_TOKEN are set on the repo.")

        api_mgr = theoddsapi.APIKeyManager()
        # Correct the fabricated 500/0 that seed_api_state() writes on every
        # boot, using TheOddsAPI's free /v4/sports endpoint. Costs 0 credits.
        api_mgr.probe_if_due()
        t0 = time.time()

        # Fetch
        data, credits = theoddsapi.fetch_odds(api_mgr)
        if data is None:
            log_error("No odds data", critical=True)
            return 1

        # Store
        records = store_odds(data, theoddsapi.SPORT_KEY)

        # Movement charts (works with 1+ data points — single points render as dots)
        ml_charts = sp_charts = to_charts = []
        _gate = None
        _posted = 0
        _rendered = 0
        if GENERATE_CHARTS and records > 0:
            ml_charts = generate_moneyline_charts()
            sp_charts = generate_spread_charts()
            to_charts = generate_totals_charts()
            _rendered = len(ml_charts) + len(sp_charts) + len(to_charts)

            # ---- CHART QUALITY GATE (2026-10-14 0111 MDT) ------------------
            # Suppress posts when the charts cannot show movement (single
            # snapshot / collapsed x-axis). Snapshot + run still complete.
            _gate = chart_gate_evaluate(SCRIPTS_DIR, CHART_GATE_FILE, DB_PATH,
                                        charts_rendered=len(ml_charts) + len(sp_charts) + len(to_charts))
            append_gate_log(LOG_DIR, SOURCE_ID, SOURCE_SHA, _gate)
            if _gate and _gate.get("verdict") == "FAIL":
                _n_suppressed = len(ml_charts) + len(sp_charts) + len(to_charts)
                log_warn(f"CHART QUALITY GATE FAIL: {'; '.join(_gate.get('reasons', []))} "
                         f"(series={_gate.get('series')} max_x={_gate.get('max_cx')} "
                         f"max_ts={_gate.get('max_ftx')}) - suppressing {_n_suppressed} chart posts")
                if SEND_DISCORD:
                    send_discord_alert(
                        f"CHART QUALITY GATE FAILED - {_n_suppressed} chart posts suppressed\n"
                        f"{'; '.join(_gate.get('reasons', []))}\n"
                        f"series={_gate.get('series')} max_x={_gate.get('max_cx')} "
                        f"max_ts={_gate.get('max_ftx')}")
                ml_charts = sp_charts = to_charts = []

            for ch_path, gi in ml_charts:
                if post_chart_to_discord(ch_path, "NFL Moneyline Movement", DISCORD_WEBHOOK_MONEYLINE, game_info=gi):
                    _posted += 1
                time.sleep(0.8)
            for ch_path, gi in sp_charts:
                if post_chart_to_discord(ch_path, "NFL Spread Movement", DISCORD_WEBHOOK_SPREADS, game_info=gi):
                    _posted += 1
                time.sleep(0.8)
            for ch_path, gi in to_charts:
                if post_chart_to_discord(ch_path, "NFL Totals Movement", DISCORD_WEBHOOK_TOTALS, game_info=gi):
                    _posted += 1
                time.sleep(0.8)

        # Push API key state to Supabase (persistent across restarts + dashboard)
        api_mgr.push_to_supabase()

        elapsed = time.time() - t0
        total_charts = len(ml_charts) + len(sp_charts) + len(to_charts)

        # ---- OUTPUT GUARD (v004, 2026-10-16): silence is how these failures
        # survived weeks. Shout when render or delivery fails. ----
        if records > 0 and GENERATE_CHARTS:
            if _rendered == 0:
                log_error(f"OUTPUT GUARD: 0 charts rendered from {records} records "
                          f"(chart generation failed silently?)", critical=True)
            elif _posted < total_charts:
                log_warn(f"OUTPUT GUARD: {_posted}/{total_charts} charts posted "
                         f"({total_charts - _posted} lost after retries)")
                if SEND_DISCORD:
                    send_discord_alert(
                        f"⚠ CHART DELIVERY SHORTFALL: {_posted}/{total_charts} charts "
                        f"posted this cycle - {total_charts - _posted} lost")
        log_ok(f"Iteration complete: {len(data)} games, {records} records, "
               f"{total_charts} charts in {elapsed:.1f}s")

        if SEND_DISCORD and records > 0:
            # Build matchup listing with start times
            matchup_lines = []
            for g in sorted(data, key=lambda x: x.get('commence_time', '')):
                away = g.get('away_team', '?')
                home = g.get('home_team', '?')
                aa = abbreviate_team(away)
                ha = abbreviate_team(home)
                ct = g.get('commence_time', '')
                try:
                    t = datetime.fromisoformat(ct.replace('Z', '+00:00'))
                    et = t.astimezone(pytz.timezone('US/Eastern'))
                    ts_str = et.strftime('%I:%M %p').lstrip('0')
                    date_str = et.strftime('%a %m/%d')
                except Exception:
                    ts_str = 'TBD'
                    date_str = ''
                live = " 🔴" if is_game_live(ct) else ""
                matchup_lines.append(f"🏈 `{date_str} {ts_str}` **{aa} @ {ha}**{live}")

            matchup_text = "\n".join(matchup_lines) if matchup_lines else "No games"

            send_discord_alert(
                f"✅ **Odds Update Complete**\n"
                f"{datetime.now(pytz.timezone('US/Eastern')).strftime('%a %m/%d %I:%M %p ET')}\n"
                f"**{len(data)} Games** | {records} records | {elapsed:.1f}s\n"
                f"Charts: ML={len(ml_charts)} SP={len(sp_charts)} TO={len(to_charts)}\n"
                f"Credits remaining: {credits}\n"
                f"Source: {SIGNATURE}\n\n"
                f"{matchup_text}")

        # PUBLISHED MANIFEST (2026-10-14 1345 MDT): per-run JSON of what was
        # posted + gate verdict; uploaded with the charts as a workflow artifact.
        write_posted_manifest(LOG_DIR, SIGNATURE, SCRIPT_VERSION, ml_charts, sp_charts,
                              to_charts, len(data), records, elapsed, _gate)

        # LAST ACT OF THE RUN. The runner is about to be destroyed; everything
        # this cycle collected exists only in a file that is about to vanish.
        snapshot_odds_history()
        # Append-only public archive: independent of the 3/7-day DB snapshot.
        try:
            from abet_odds_archive import archive_cycle
            archive_cycle(DB_PATH, "nfl")
        except Exception as e:
            log_warn(f"Archive append failed: {e}")
        try:
            durable_state.save_gzipped_db(str(DB_PATH), "odds_nfl.db.gz")
        except Exception:
            pass
        return 0

    except KeyboardInterrupt:
        raise
    except Exception as e:
        log_error(f"Iteration failed: {e}", e, critical=True)
        traceback.print_exc()
        return 1


# ==========================================================================
# CONTINUOUS LOOP
# ==========================================================================

def signal_handler(signum, frame):
    global shutdown_requested
    shutdown_requested = True
    log_warn(f"Shutdown signal received ({signum})")


def main():
    global shutdown_requested
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    import abet_odds_cadence as cadence
    print("UTC odds grid: every 2h, or 2.5h with four active sports; daily cap 36 credits.", flush=True)
    if SEND_DISCORD:
        send_discord_alert("Odds monitor started on the fixed UTC grid")
    cadence.run(theoddsapi.CONSUMER, theoddsapi.APIKeyManager, run_iteration,
                lambda: shutdown_requested, log_error)

    # Shutdown
    print(f"\n{Colors.YELLOW}Shutting down...{Colors.RESET}")
    if SEND_DISCORD:
        send_discord_alert(f"🛑 **Odds Monitor Stopped**")
    print(f"{Colors.GREEN}Shutdown complete{Colors.RESET}")
