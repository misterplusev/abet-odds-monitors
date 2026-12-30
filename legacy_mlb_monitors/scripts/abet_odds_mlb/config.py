"""Shared configuration and process-wide dependencies for the MLB monitor."""

import logging as _logging
import os
import sys
from datetime import datetime
from pathlib import Path

import requests

SCRIPT_VERSION = "009"  # 2026-10-15 1530 MDT — v008 + format normalization (healing restore, SQL strftime, pandas hardening) + output guards
SCRIPT_NAME = "MLB Unified Odds Monitor"

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = SCRIPTS_DIR.parent

BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
LOG_DIR = BASE_DIR / "data" / "logs"           # Same dir as other monitors
DB_PATH = BASE_DIR / "data" / "database" / "odds_mlb.db"
LEGACY_DB_PATH = BASE_DIR / "data" / "database" / "odds_v3.db"
DB_GZIP_KEY = "odds_mlb.db.gz"
LEGACY_GZIP_KEY = "odds_v3.db.gz"
RAW_DIR = BASE_DIR / "data" / "runtime" / "mlb" / "raw_odds"
RUNTIME_DIR = BASE_DIR / "data" / "runtime" / "mlb"
CHARTS_DIR = RUNTIME_DIR / "charts"
API_STATE_FILE = RUNTIME_DIR / "api_state.json"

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

# File logger — writes to data/logs/ so the launcher dashboard picks it up
_file_logger = _logging.getLogger("odds_monitor")
_file_logger.setLevel(_logging.DEBUG)
_fh = _logging.FileHandler(LOG_DIR / "mlb_odds_monitor.log", encoding="utf-8")
_fh.setFormatter(_logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s",
                                    datefmt="%Y-%m-%d %H:%M:%S"))
_file_logger.addHandler(_fh)

# Discord Webhooks — from environment (discordapp.com domain for HF compatibility)
DISCORD_WEBHOOK_MONEYLINE = os.environ.get("DISCORD_WEBHOOK_MLB_ODDS_MONEYLINES", "")
DISCORD_WEBHOOK_SPREADS = os.environ.get("DISCORD_WEBHOOK_MLB_ODDS_SPREADS", "")
DISCORD_WEBHOOK_TOTALS = os.environ.get("DISCORD_WEBHOOK_MLB_ODDS_TOTALS", "")

# TheOddsAPI — 10 keys loaded from environment for rotation
API_KEYS = []
for _i in (1, 2, 3, 4, 5, 6, 8, 9, 10):
    _k = os.environ.get(f"ODDS_API_KEY_{_i}", "")
    if _k:
        API_KEYS.append((_k, f"API_{_i}"))

# Sport keys to try (in order of priority). Preseason is explicit opt-in.
_MONTH = datetime.now().month
if _MONTH in (2, 3) and os.getenv("ODDS_INCLUDE_PRESEASON", "0") == "1":
    SPORT_KEYS = ["baseball_mlb_preseason", "baseball_mlb"]
else:
    SPORT_KEYS = ["baseball_mlb"]
SPORT_KEY = SPORT_KEYS[0]
API_URL_BASE = "https://api.the-odds-api.com/v4/sports"
REGIONS = "us"

# STANDARD 9 BOOKMAKERS (BetRivers removed 2026-10-21).
BOOKMAKERS = ("draftkings,fanduel,betmgm,pinnacle,"
              "novig,kalshi,polymarket_us,prophetx,betopenly,lowvig")

MARKETS = "h2h,spreads,totals"
SPORTSBOOK_LIMIT_KEYS = ("draftkings", "fanduel", "betmgm", "pinnacle", "lowvig")

# Feature flags
VERBOSE_LOGGING = True
SEND_DISCORD = True
GENERATE_CHARTS = True

RUN_INTERVAL = 7200  # Three active sports; the UTC scheduler uses 9000 for four.

CHART_GATE_FILE = "chart_quality_gate_v1.0.0_20261014_0111.py"

# Team abbreviations
TEAM_ABBR = {
    "Arizona Diamondbacks": "AZ", "Atlanta Braves": "ATL", "Baltimore Orioles": "BAL",
    "Boston Red Sox": "BOS", "Chicago Cubs": "CHC", "Chicago White Sox": "CWS",
    "Cincinnati Reds": "CIN", "Cleveland Guardians": "CLE", "Colorado Rockies": "COL",
    "Detroit Tigers": "DET", "Houston Astros": "HOU", "Kansas City Royals": "KC",
    "Los Angeles Angels": "LAA", "Los Angeles Dodgers": "LAD", "Miami Marlins": "MIA",
    "Milwaukee Brewers": "MIL", "Minnesota Twins": "MIN", "New York Mets": "NYM",
    "New York Yankees": "NYY", "Oakland Athletics": "ATH", "Athletics": "ATH",
    "Philadelphia Phillies": "PHI",
    "Pittsburgh Pirates": "PIT", "San Diego Padres": "SD", "San Francisco Giants": "SF",
    "Seattle Mariners": "SEA", "St. Louis Cardinals": "STL", "Tampa Bay Rays": "TB",
    "Texas Rangers": "TEX", "Toronto Blue Jays": "TOR", "Washington Nationals": "WSH",
}

# Bookmaker colors for charts (keyed by bookmaker_key from API)
BOOKMAKER_COLORS = {
    "draftkings": "#2ECC71", "fanduel": "#3498DB", "betmgm": "#F1C40F",
    "caesars": "#522398", "pointsbetau": "#00B5E2",
    "bovada": "#CC0000", "betonlineag": "#FF4500", "mybookieag": "#800080",
    "betus": "#006400", "lowvig": "#9B59B6",
    "pinnacle": "#E67E22", "novig": "#1ABC9C", "kalshi": "#E84393",
    "polymarket_us": "#6C5CE7", "prophetx": "#E74C3C", "betopenly": "#F5F5F5",
}

# Configure requests session with User-Agent (required for Discord from HF)
_session = requests.Session()
_session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; ABETMonitor/1.0)"})

# The package lives one level below scripts/; sibling production modules are
# imported by their stable top-level names, exactly as the monolith did.
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# Durable state — the Space filesystem is EPHEMERAL, so odds_v3.db does not
# survive a restart. Guarded so a missing module degrades to today's behaviour.
_HAS_DURABLE = False
durable_state = None
try:
    import durable_state
    _HAS_DURABLE = True
except Exception as _e:                                   # pragma: no cover
    print(f"[WARN] durable_state unavailable: {_e} — odds history is in-memory only")


_sb_client = None
try:
    from supabase_client import SupabaseClient
    _sb_client = SupabaseClient()
    if not _sb_client.connected:
        _sb_client = None
except Exception:
    pass


class Colors:
    RESET = "\033[0m"; RED = "\033[91m"; GREEN = "\033[92m"; YELLOW = "\033[93m"
    BLUE = "\033[94m"; MAGENTA = "\033[95m"; CYAN = "\033[96m"; GRAY = "\033[90m"
    BOLD = "\033[1m"; DIM = "\033[2m"


SYM = {"ok": "✓", "err": "✗", "warn": "⚠", "info": "ℹ", "chart": "📊"}
