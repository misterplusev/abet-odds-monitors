"""NFL configuration, paths, branding helpers and process-wide dependencies."""

import json
import logging as _logging
import os
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = SCRIPTS_DIR.parent

SCRIPT_VERSION = "004"  # 2026-10-16 2250 MDT - v003 + format heal (strftime + T-replace) + stale-connection retry + output guards (OUTPUT GUARD / CHART DELIVERY SHORTFALL) + chart_quality_gate extension to assert charts_rendered>0. Mirrors MLB v009. Tested: real render from mixed-format DB + guard-path tests.
SCRIPT_NAME = "NFL Unified Odds Monitor"

# ==========================================================================
# CONFIGURATION
# ==========================================================================

# Local standalone default: run from the script's own directory.
# In HF Space deployments, set ABET_BASE_DIR explicitly.
BASE_DIR = Path(os.environ.get("ABET_BASE_DIR") or SCRIPTS_DIR)
LOG_DIR = BASE_DIR / "data" / "logs"
DB_PATH = BASE_DIR / "data" / "database" / "odds_nfl.db"
DB_GZIP_KEY = "odds_nfl.db.gz"
RAW_DIR = BASE_DIR / "data" / "runtime" / "nfl" / "raw_odds"
RUNTIME_DIR = BASE_DIR / "data" / "runtime" / "nfl"
CHARTS_DIR = RUNTIME_DIR / "charts"
API_STATE_FILE = RUNTIME_DIR / "api_state.json"

# Create directories
for _d in [DB_PATH.parent, RAW_DIR, RUNTIME_DIR, CHARTS_DIR, LOG_DIR]:
    _d.mkdir(parents=True, exist_ok=True)

# Shared provenance branding: signed posts, receipts, covert marker.
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import abet_branding as branding
branding.configure(SCRIPT_NAME, LOG_DIR, SCRIPTS_DIR)
SOURCE_ID = branding.SOURCE_ID
SOURCE_SHA = branding.SOURCE_SHA
SIGNATURE = branding.SIGNATURE
covert_signature = branding.covert_signature
decode_covert_signature = branding.decode_covert_signature
signed_author = branding.signed_author
signed_footer = branding.signed_footer
_post_receipt = branding._post_receipt

# ==========================================================================



# ==========================================================================
# DURABLE ODDS HISTORY
# ==========================================================================
# WHY THIS EXISTS. odds_nfl.db is written to the GitHub Actions runner's disk,
# and that runner is DESTROYED when the job ends. Every hour this monitor
# therefore started from an empty database, stored one snapshot, drew a chart
# from a single point in time, and threw the database away. That is the whole
# explanation for the one-datapoint NFL charts.
#
# MLB does not have this problem because its Space process lives for hours, and
# because mlb_unified_odds_monitor snapshots to a HuggingFace Dataset and
# replays it after an ephemeral wipe. We use the SAME mechanism and the SAME
# dataset here — only the snapshot key differs, so NFL history is identifiable
# and can never collide with MLB's.
#
# CRITICAL DIFFERENCE FROM MLB. MLB restores ONCE per process because its
# process is long-lived. This monitor is invoked as `--once` from CI, so the
# process IS the cycle: it must restore at the START and snapshot at the END of
# every single run, or nothing ever accumulates.
_HAS_DURABLE = False
try:
    sys.path.insert(0, str(SCRIPTS_DIR))
    import durable_state
    _HAS_DURABLE = True
except Exception as _e:                                    # pragma: no cover
    print(f"[WARN] durable_state unavailable: {_e} — NFL odds history is "
          f"EPHEMERAL and charts will show a single point", flush=True)

# Same dataset as MLB (ABET_STATE_REPO), NFL-labelled key.
HISTORY_SNAPSHOT = "nfl_odds_history_snapshot.json.gz"
HISTORY_RETAIN_DAYS = int(os.getenv("ODDS_HISTORY_RETAIN_DAYS", "7"))

# -- CHART QUALITY GATE (v1.0.0, 2026-10-14 0111 MDT) ------------------------
# Never post "movement" charts that cannot show movement. Proven in
# NFL_ODDS_FIX_PROOF_20261013_1455: live lane fails R1 (no history),
# created_at-collapse fails R2 (history stacked on one x-position),
# created_at-preserving build passes. A missing/broken gate never blocks.
CHART_GATE_FILE = "chart_quality_gate_v1.0.0_20261014_0111.py"





# File logger — writes to data/logs/ so the launcher dashboard picks it up
import logging as _logging
_file_logger = _logging.getLogger("nfl_odds_monitor")
_file_logger.setLevel(_logging.DEBUG)
_fh = _logging.FileHandler(LOG_DIR / "nfl_odds_monitor.log", encoding='utf-8')
_fh.setFormatter(_logging.Formatter('[%(asctime)s] %(levelname)s: %(message)s',
                                     datefmt='%Y-%m-%d %H:%M:%S'))
_file_logger.addHandler(_fh)

# Discord Webhooks — from environment (discordapp.com domain for HF compatibility)
DISCORD_WEBHOOK_MONEYLINE = os.environ.get("DISCORD_WEBHOOK_NFL_ODDS_MONEYLINES", "")
DISCORD_WEBHOOK_SPREADS   = os.environ.get("DISCORD_WEBHOOK_NFL_ODDS_SPREADS", "")
DISCORD_WEBHOOK_TOTALS    = os.environ.get("DISCORD_WEBHOOK_NFL_ODDS_TOTALS", "")

# TheOddsAPI — 9 keys loaded from environment for rotation.
# NOTE: shares the SAME key pool as the MLB suite (ODDS_API_KEY_1..9, MLB
# v006/v007 rotation algorithm). NFL-dedicated keys can be swapped in later
# by replacing the values — no code change needed.
API_KEYS = []
for _i in (1, 2, 3, 4, 5, 6, 8, 9, 10):
    _k = os.environ.get(f"ODDS_API_KEY_{_i}", "")
    if _k:
        API_KEYS.append((_k, f"API_{_i}"))

# Sport keys to try (in order of priority)
# Preseason runs Aug-Sep (HOF game + 4 weeks); books carry both sets of lines
# while preseason is underway, so try preseason key first, then regular season.
#
# CALENDAR TRIGGERS SILENTLY DOUBLE THE BILL. fetch_odds() returns on the FIRST
# sport key that yields data, so two keys cost 3 credits while the first still
# has games — and 6 the moment it goes empty. Preseason ends in late August but
# `_MONTH in (8, 9)` kept asking for it all through September: an empty 3-credit
# call, then 3 more for the real key. That flips NFL from 2,160 to 4,320
# credits/month with no code change and no alert, and takes the shared 9-key
# pool from 96% to 144% of its 4,500 allowance.
#
# PRESEASON STAYS IN. It is currently returning real games (17 on 2026-08-25),
# and dropping it would lose live coverage — so unlike MLB, the default here is
# ON. The doubling it can cause is affordable at the 2-hourly cadence: the
# worst case (preseason empty, so 2 calls x 3 credits x 12 cycles = 72/day for
# NFL, plus MLB's 36) is 3,348 per 31 days = 84% of the 4,000-credit live pool.
# The switch exists so it can be turned OFF deliberately once preseason ends,
# rather than a calendar silently changing the bill.
_MONTH = datetime.now().month
if _MONTH in (8, 9) and os.getenv("ODDS_INCLUDE_NFL_PRESEASON", "1") == "1":
    SPORT_KEYS = ["americanfootball_nfl_preseason", "americanfootball_nfl"]
else:
    SPORT_KEYS = ["americanfootball_nfl"]
SPORT_KEY = SPORT_KEYS[0]  # Primary (used for logging)
API_URL_BASE = "https://api.the-odds-api.com/v4/sports"
REGIONS = 'us'

# STANDARD 9 BOOKMAKERS (BetRivers removed 2026-10-21).
# 3 US softbooks for movement + Pinnacle (sharp) + 5 US exchanges (kalshi/novig/
# polymarket_us/prophetx/betopenly) which are the ONLY US-source carriers of bet_limit.
# Every 10 bookmakers = 1 region equivalent, so this costs the same as regions='us'.
BOOKMAKERS = ('draftkings,fanduel,betmgm,pinnacle,'
              'novig,kalshi,polymarket_us,prophetx,betopenly,lowvig')

MARKETS = 'h2h,spreads,totals'
SPORTSBOOK_LIMIT_KEYS = ('draftkings', 'fanduel', 'betmgm', 'pinnacle', 'lowvig')

# Feature flags
VERBOSE_LOGGING = True
SEND_DISCORD = True
GENERATE_CHARTS = True

# Continuous running.
#
# CREDIT-AWARE CADENCE. TheOddsAPI bills per call as:
#     cost = [unique markets returned] x [regions specified]
# Our call is markets=h2h,spreads,totals (3) x regions=us (1) = 3 credits.
# ODDS_API_KEY_1..9 x 500 = 4,500 credits/month, and this pool is SHARED with
# the MLB suite, which spends 2,160/month at its own hourly cadence.
#
#     1800s (30m) -> 48 cycles/day -> 144 credits/day -> 4,320/mo   <- was
#     3600s (60m) -> 24 cycles/day ->  72 credits/day -> 2,160/mo   <- now
#
# At 30 minutes, NFL alone took 96% of the shared pool and MLB's 2,160 put the
# pair at 144% — over budget every month. Both hourly is 4,320/mo, inside 4,500.
# Overridable from the Space settings without a redeploy, like the MLB monitor.
RUN_INTERVAL = 7200  # Three active sports; the UTC scheduler uses 9000 for four.

# Team abbreviations (all 32 NFL teams)
TEAM_ABBR = {
    "Arizona Cardinals": "ARI", "Atlanta Falcons": "ATL", "Baltimore Ravens": "BAL",
    "Buffalo Bills": "BUF", "Carolina Panthers": "CAR", "Chicago Bears": "CHI",
    "Cincinnati Bengals": "CIN", "Cleveland Browns": "CLE", "Dallas Cowboys": "DAL",
    "Denver Broncos": "DEN", "Detroit Lions": "DET", "Green Bay Packers": "GB",
    "Houston Texans": "HOU", "Indianapolis Colts": "IND", "Jacksonville Jaguars": "JAX",
    "Kansas City Chiefs": "KC", "Las Vegas Raiders": "LV", "Los Angeles Chargers": "LAC",
    "Los Angeles Rams": "LAR", "Miami Dolphins": "MIA", "Minnesota Vikings": "MIN",
    "New England Patriots": "NE", "New Orleans Saints": "NO", "New York Giants": "NYG",
    "New York Jets": "NYJ", "Philadelphia Eagles": "PHI", "Pittsburgh Steelers": "PIT",
    "San Francisco 49ers": "SF", "Seattle Seahawks": "SEA",
    "Tampa Bay Buccaneers": "TB", "Tennessee Titans": "TEN",
    "Washington Commanders": "WAS",
}

# Bookmaker colors for charts (keyed by bookmaker_key from API)
BOOKMAKER_COLORS = {
    'draftkings': '#2ECC71', 'fanduel': '#3498DB', 'betmgm': '#F1C40F',
    'caesars': '#522398', 'pointsbet': '#00B5E2',
    'pointsbetau': '#00B5E2', 'pinnacle': '#E67E22', 'bovada': '#CC0000',
    'betonlineag': '#FF4500', 'mybookieag': '#800080', 'bet365': '#00A783',
    'espnbet': '#F5342E', 'hardrockbet': '#C7A86B', 'betus': '#006400',
    'lowvig': '#9B59B6', 'fliff': '#00C4FF', 'windcreek': '#7CB342',
    'underdog': '#FF9800',
    'novig': '#1ABC9C', 'kalshi': '#E84393',
    'polymarket_us': '#6C5CE7', 'prophetx': '#E74C3C', 'betopenly': '#F5F5F5',
}

# Configure requests session with User-Agent (required for Discord from HF)
_session = requests.Session()
_session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; ABETMonitor/1.0)"})

# Global shutdown flag
shutdown_requested = False

# ==========================================================================
# LOGGING
# ==========================================================================

class Colors:
    RESET = '\033[0m'; RED = '\033[91m'; GREEN = '\033[92m'; YELLOW = '\033[93m'
    BLUE = '\033[94m'; MAGENTA = '\033[95m'; CYAN = '\033[96m'; GRAY = '\033[90m'
    BOLD = '\033[1m'; DIM = '\033[2m'

SYM = {'ok': '✓', 'err': '✗', 'warn': '⚠', 'info': 'ℹ', 'chart': '📊'}

# Supabase client (same optional dependency the monolith used)
_sb_client = None
try:
    from supabase_client import SupabaseClient
    _sb_client = SupabaseClient()
    if not _sb_client.connected:
        _sb_client = None
except Exception:
    pass
