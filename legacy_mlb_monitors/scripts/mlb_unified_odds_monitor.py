#!/usr/bin/env python3
"""MLB Unified Odds Monitor v009 — thin entrypoint.

The implementation lives in scripts/abet_odds_mlb/. This file keeps the production
filename and command-line behaviour stable for the coordinator and launcher.
"""

import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from abet_odds_mlb import config
from abet_odds_mlb.charts import (
    generate_moneyline_charts, generate_spread_charts, generate_totals_charts,
)
from abet_odds_mlb.db import (
    HISTORY_RETAIN_DAYS, HISTORY_SNAPSHOT, restore_odds_history, setup_database,
    snapshot_odds_history,
)
from abet_odds_mlb.discord import send_discord_alert
from abet_odds_mlb.log import log_info, log_warn
from abet_odds_mlb.odds_math import (
    abbreviate_team, american_to_decimal, calculate_average_odds,
    decimal_to_american, is_game_live,
)
from abet_odds_mlb.runtime import main, run_iteration, shutdown_requested
from abet_odds_mlb.sources import theoddsapi
from abet_odds_mlb.sources.theoddsapi import APIKeyManager
from abet_odds_mlb.store import store_odds as _store_odds

SPORT_KEYS = config.SPORT_KEYS
SPORT_KEY = config.SPORT_KEY
API_KEYS = config.API_KEYS
MARKETS = config.MARKETS
REGIONS = config.REGIONS
RUN_INTERVAL = config.RUN_INTERVAL
DB_PATH = config.DB_PATH
_HAS_DURABLE = config._HAS_DURABLE
_session = config._session


def fetch_odds(api_mgr):
    global SPORT_KEY
    result = theoddsapi.fetch_odds(api_mgr)
    SPORT_KEY = theoddsapi.SPORT_KEY
    return result


def store_odds(data: list) -> int:
    return _store_odds(data, SPORT_KEY)


if __name__ == "__main__":
    try:
        if len(sys.argv) > 1 and sys.argv[1] == "--once":
            print(f"{config.Colors.YELLOW}Single iteration mode (--once){config.Colors.RESET}\n")
            sys.exit(run_iteration())
        else:
            main()
    except Exception as e:
        # Module-level crash protection — catches errors during startup/init
        import traceback as _tb
        import datetime as _dt
        ts = _dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n[{ts}] [FATAL] Odds Monitor crashed during startup: {e}", flush=True)
        _tb.print_exc()
        try:
            if config.SEND_DISCORD:
                send_discord_alert(
                    f"🚨 **Odds Monitor FATAL CRASH**\n"
                    f"Process crashed during startup/initialization:\n```{str(e)[:300]}```"
                )
        except Exception:
            pass
        sys.exit(1)
