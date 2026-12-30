import requests
import os
import base64
import json
import hashlib
from PIL import Image, ImageDraw, ImageFont
from io import BytesIO
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

from mlb_asset_contract_v1 import (
    append_preflight_receipt,
    decode_logo_payload,
    validate_graphic_assets,
)

try:
    import cairosvg
    HAS_CAIROSVG = True
except ImportError:
    HAS_CAIROSVG = False

# --- CONFIG ---
_SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://kiujpszjsszqzinyxkoi.supabase.co")
URL = f"{_SUPABASE_URL}/rest/v1/mlb_team_assets"
KEY = os.environ.get("SUPABASE_KEY", "")
headers = {"apikey": KEY, "Authorization": f"Bearer {KEY}"}

IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    FONT_DIR = "C:/Windows/Fonts/"
    F_BLACK, F_BOLD = FONT_DIR + "ariblk.ttf", FONT_DIR + "arialbd.ttf"
else:
    FONT_DIR = "/usr/share/fonts/truetype/liberation/"
    F_BLACK, F_BOLD = FONT_DIR + "LiberationSans-Bold.ttf", FONT_DIR + "LiberationSans-Bold.ttf"

# MLB logo — bundled in repo assets/, ESPN CDN fallback
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
MLB_LOGO_PATH = os.path.join(_SCRIPT_DIR, "..", "assets", "mlb_logo.png")
MLB_LOGO_URL = "https://a.espncdn.com/i/teamlogos/leagues/500/mlb.png"

SCHEDULE_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_MLB_SCHEDULE", "")

TEAM_THEMES = {
    # MLB uses dedicated team IDs for the annual All-Star Game. Keep these in
    # the canonical resolver so every schedule/lineup/pitcher graphic inherits
    # real abbreviations and logos instead of the unknown-team fallback.
    159: {"circle": "#C8102E", "abbr": "AL"},
    160: {"circle": "#003278", "abbr": "NL"},
    109: {"circle": "#E3D4AD", "abbr": "AZ"}, 144: {"circle": "#EAAA00", "abbr": "ATL"},
    110: {"circle": "#000000", "abbr": "BAL"}, 111: {"circle": "#0C2340", "abbr": "BOS"},
    112: {"circle": "#CC3433", "abbr": "CHC"}, 145: {"circle": "#27251f", "abbr": "CWS"},
    113: {"circle": "#FFFFFF", "abbr": "CIN"}, 114: {"circle": "#0C2340", "abbr": "CLE"},
    115: {"circle": "#333366", "abbr": "COL"}, 116: {"circle": "#FA4616", "abbr": "DET"},
    117: {"circle": "#F4911E", "abbr": "HOU"}, 118: {"circle": "#74B4E7", "abbr": "KC"},
    108: {"circle": "#003263", "abbr": "LAA"}, 119: {"circle": "#A5ACAF", "abbr": "LAD"},
    146: {"circle": "#EF3340", "abbr": "MIA"}, 158: {"circle": "#12284B", "abbr": "MIL"},
    142: {"circle": "#B9975B", "abbr": "MIN"}, 121: {"circle": "#002D72", "abbr": "NYM"},
    147: {"circle": "#FFFFFF", "abbr": "NYY"}, 133: {"circle": "#EFB21E", "abbr": "ATH"},
    143: {"circle": "#002D72", "abbr": "PHI"}, 134: {"circle": "#27251F", "abbr": "PIT"},
    135: {"circle": "#FFC425", "abbr": "SD"}, 137: {"circle": "#27251F", "abbr": "SF"},
    136: {"circle": "#005C5C", "abbr": "SEA"}, 138: {"circle": "#0A2351", "abbr": "STL"},
    139: {"circle": "#8FBCE6", "abbr": "TB"}, 140: {"circle": "#003278", "abbr": "TEX"},
    141: {"circle": "#134A8E", "abbr": "TOR"}, 120: {"circle": "#14225A", "abbr": "WSH"},
    # --- International / WBC Teams ---
    776: {"circle": "#009739", "abbr": "BRA"},  # Brazil
    784: {"circle": "#FF0000", "abbr": "CAN"},  # Canada
    792: {"circle": "#FFE152", "abbr": "COL"},  # Colombia
    798: {"circle": "#002590", "abbr": "CUB"},  # Cuba
    805: {"circle": "#002D62", "abbr": "DOM"},  # Dominican Republic
    821: {"circle": "#012169", "abbr": "GBR"},  # Great Britain
    840: {"circle": "#0038B8", "abbr": "ISR"},  # Israel
    841: {"circle": "#009246", "abbr": "ITA"},  # Italy
    867: {"circle": "#006847", "abbr": "MEX"},  # Mexico
    878: {"circle": "#FF6600", "abbr": "NED"},  # Netherlands
    881: {"circle": "#0067C6", "abbr": "NCA"},  # Nicaragua
    890: {"circle": "#DA121A", "abbr": "PAN"},  # Panama
    897: {"circle": "#3C3B6E", "abbr": "PUR"},  # Puerto Rico
    940: {"circle": "#002868", "abbr": "USA"},  # United States
    944: {"circle": "#FFCC00", "abbr": "VEN"},  # Venezuela
    791: {"circle": "#009B3A", "abbr": "AUS"},  # Australia
    792: {"circle": "#FFE152", "abbr": "COL"},  # Colombia (duplicate safe)
    811: {"circle": "#BC002D", "abbr": "JPN"},  # Japan
    843: {"circle": "#CD2E3A", "abbr": "KOR"},  # South Korea
    895: {"circle": "#0044CC", "abbr": "TPE"},  # Chinese Taipei
}

ESPN_ABBR = {
    159: "al", 160: "nl",
    108: "laa", 109: "ari", 110: "bal", 111: "bos", 112: "chc",
    113: "cin", 114: "cle", 115: "col", 116: "det", 117: "hou",
    118: "kc",  119: "lad", 120: "wsh", 121: "nym", 133: "oak",
    134: "pit", 135: "sd",  136: "sea", 137: "sf",  138: "stl",
    139: "tb",  140: "tex", 141: "tor", 142: "min", 143: "phi",
    144: "atl", 145: "cws", 146: "mia", 147: "nyy", 158: "mil",
}

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0"})

# --- Headshot cache ---
_BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
_HEADSHOT_CACHE_DIR = _BASE_DIR / "data" / "runtime" / "mlb" / "headshots"
_HEADSHOT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
_HEADSHOT_CACHE_MAX_AGE_DAYS = 7

# Hash of the generic MLB silhouette headshot (computed once, used to detect CDN returning generic)
_GENERIC_HEADSHOT_HASH = None


def _compute_image_hash(img):
    """Compute a perceptual hash of a PIL image (simple average hash)."""
    small = img.convert("L").resize((16, 16), Image.LANCZOS)
    pixels = list(small.getdata())
    avg = sum(pixels) / len(pixels)
    return "".join("1" if p > avg else "0" for p in pixels)


def _get_generic_hash():
    """Get the hash of the generic MLB headshot, caching it on first call."""
    global _GENERIC_HEADSHOT_HASH
    if _GENERIC_HEADSHOT_HASH is not None:
        return _GENERIC_HEADSHOT_HASH
    try:
        url = "https://img.mlbstatic.com/mlb-photos/image/upload/d_people:generic:headshot:silo:current.png/v1/people/0/headshot/silo/current"
        r = SESSION.get(url, timeout=5)
        if r.status_code == 200:
            img = Image.open(BytesIO(r.content)).convert("RGBA")
            _GENERIC_HEADSHOT_HASH = _compute_image_hash(img)
    except Exception:
        pass
    return _GENERIC_HEADSHOT_HASH


def _is_generic_headshot(img):
    """Check if an image looks like the generic MLB silhouette."""
    generic_hash = _get_generic_hash()
    if generic_hash is None:
        return False
    img_hash = _compute_image_hash(img)
    # Compare hamming distance — if very similar, it's generic
    diff = sum(a != b for a, b in zip(img_hash, generic_hash))
    return diff < 20  # threshold: fewer than 20 of 256 bits differ


def _cache_headshot(player_id, img):
    """Save a non-generic headshot to the local cache."""
    try:
        path = _HEADSHOT_CACHE_DIR / f"{player_id}.png"
        img.save(str(path), "PNG")
    except Exception as e:
        print(f"[HEADSHOT CACHE] Failed to cache {player_id}: {e}", flush=True)


def _get_cached_headshot(player_id, size=(200, 200)):
    """Load headshot from cache if it exists and isn't too old."""
    path = _HEADSHOT_CACHE_DIR / f"{player_id}.png"
    if not path.exists():
        return None
    # Check age
    age_days = (datetime.now().timestamp() - path.stat().st_mtime) / 86400
    if age_days > _HEADSHOT_CACHE_MAX_AGE_DAYS:
        return None  # Stale, re-fetch
    try:
        img = Image.open(str(path)).convert("RGBA")
        return img.resize(size, Image.LANCZOS)
    except Exception:
        return None


# --- Timezone helper ---
try:
    import pytz
    _ET = pytz.timezone("America/New_York")
    HAS_PYTZ = True
except ImportError:
    HAS_PYTZ = False


def format_game_time_et(iso_string):
    """Convert an ISO 8601 timestamp to 'H:MM PM ET' display format.
    Falls back to UTC display if pytz unavailable."""
    if not iso_string:
        return "TBD"
    try:
        # Parse ISO string
        if isinstance(iso_string, str):
            # Handle various ISO formats
            iso_string = iso_string.replace("Z", "+00:00")
            if "T" in iso_string:
                dt_obj = datetime.fromisoformat(iso_string)
            else:
                return iso_string  # Already a display string
        elif isinstance(iso_string, datetime):
            dt_obj = iso_string
        else:
            return str(iso_string)

        # Ensure timezone-aware (assume UTC if naive)
        if dt_obj.tzinfo is None:
            dt_obj = dt_obj.replace(tzinfo=timezone.utc)

        # Convert to ET
        if HAS_PYTZ:
            et_time = dt_obj.astimezone(_ET)
        else:
            # Manual ET offset (EST = -5, approximate — doesn't handle DST)
            et_time = dt_obj.astimezone(timezone(timedelta(hours=-4)))

        return fmt_game_time(et_time, with_date=False)
    except Exception:
        return str(iso_string)


def fmt_game_time(t, with_date: bool = True) -> str:
    """Portable replacement for strftime("%a %b %-d • %-I:%M %p ET").

    WHY THIS EXISTS
    ---------------
    `%-d` and `%-I` mean "day / 12-hour clock with no leading zero" (8, not 08).
    They are NOT in the C standard and NOT in Python's documentation — they are
    GNU **glibc** extensions. Python's datetime.strftime() hands the format
    string straight to the platform C library, so the result depends entirely on
    which libc the host uses:

        Debian/Ubuntu (the HF Space)  glibc    works
        Windows (dev machines)        MSVCRT   ValueError: Invalid format string
        Alpine (common slim image)    musl     fails
        macOS / BSD                   BSD libc fails

    It worked in production only because the Space happens to run Debian, so it
    never failed where anyone was looking. The two real costs were: the monitors
    could not be run or tested locally on Windows (so they got tested in
    production), and any future base-image change would turn these into hard
    ValueErrors at the moment a graphic is rendered.

    Computing the unpadded values in Python removes the platform dependency
    entirely while producing byte-identical output.
    """
    if not t:
        return "TBD"
    hour12 = t.hour % 12 or 12
    clock = f"{hour12}:{t.minute:02d} {t.strftime('%p')} ET"
    if not with_date:
        return clock
    return f"{t.strftime('%a %b')} {t.day} • {clock}"


def hex_to_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))


# MLB team IDs (30 franchises)
MLB_TEAM_IDS = set(ESPN_ABBR.keys())


_LOGO_CACHE = {}  # {team_id: PIL.Image or None}
_LOGO_RECEIPT_CACHE = {}  # {team_id: machine-auditable receipt}


def get_supabase_logo(team_id):
    """Return a verified team logo while preserving the legacy caller API."""
    if team_id in _LOGO_CACHE:
        cached = _LOGO_CACHE[team_id]
        return cached.copy() if cached else None

    logo, receipt = _fetch_logo_uncached(team_id)
    _LOGO_CACHE[team_id] = logo
    _LOGO_RECEIPT_CACHE[team_id] = receipt
    return logo.copy() if logo else None


def _fetch_logo_uncached(team_id):
    """Fetch by canonical identity first; unverified storage is last-resort only."""
    expected_abbr = TEAM_THEMES.get(team_id, {}).get("abbr", "")

    # ESPN uses an explicit team abbreviation and covers MLB + All-Star IDs.
    if team_id in MLB_TEAM_IDS:
        espn_abbr = ESPN_ABBR[team_id]
        source_url = f"https://a.espncdn.com/i/teamlogos/mlb/500/{espn_abbr}.png"
        try:
            r = SESSION.get(source_url, timeout=8)
            if r.status_code == 200:
                logo, receipt = decode_logo_payload(
                    r.content, team_id=team_id, expected_abbr=expected_abbr,
                    source="espn_canonical", source_url=source_url,
                    identity_verified=True,
                    content_type=r.headers.get("content-type", ""),
                )
                if receipt["status"] == "pass":
                    return logo, receipt
        except Exception:
            pass

    # mlbstatic is keyed by the exact Stats API team ID (including WBC).
    if HAS_CAIROSVG:
        source_url = f"https://www.mlbstatic.com/team-logos/{team_id}.svg"
        try:
            r = SESSION.get(source_url, timeout=8)
            if r.status_code == 200:
                png_data = cairosvg.svg2png(bytestring=r.content, output_height=400)
                logo, receipt = decode_logo_payload(
                    png_data, team_id=team_id, expected_abbr=expected_abbr,
                    source="mlbstatic_team_id", source_url=source_url,
                    identity_verified=bool(expected_abbr), content_type="image/png",
                )
                if receipt["status"] == "pass":
                    return logo, receipt
        except Exception:
            pass

    # Supabase rows currently have no source identity/hash metadata. Decode
    # them for diagnostics, but mark them unverified so the post gate fails.
    try:
        r = SESSION.get(
            f"{URL}?team_id=eq.{team_id}&select=logo_espn_base64",
            headers=headers, timeout=5,
        )
        data = r.json()
        if data and data[0].get("logo_espn_base64"):
            return decode_logo_payload(
                base64.b64decode(data[0]["logo_espn_base64"]),
                team_id=team_id, expected_abbr=expected_abbr,
                source="supabase_unverified",
                source_url=f"supabase:mlb_team_assets:{team_id}",
                identity_verified=False, content_type="image/unknown",
            )
    except Exception:
        pass

    return None, {
        "team_id": team_id,
        "expected_abbr": expected_abbr,
        "status": "fail",
        "decode_ok": False,
        "identity_verified": False,
        "errors": ["no_verified_asset_available"],
    }


def get_team_logo_receipt(team_id):
    """Return the cached receipt, fetching the logo when necessary."""
    if team_id not in _LOGO_RECEIPT_CACHE:
        get_supabase_logo(team_id)
    return dict(_LOGO_RECEIPT_CACHE.get(team_id, {}))


ALERT_COOLDOWN_SEC = 6 * 3600

# ALERT ROUTING FIX 2026-08-13.
# send_discord_system_alert() resolves DISCORD_WEBHOOK_MLB_SYSTEM and falls back to
# DISCORD_WEBHOOK_MLB_SCHEDULE (event_logger.py:39). DISCORD_WEBHOOK_MLB_SYSTEM was
# never created, so EVERY preflight failure — pitcher, lineup, umpire — was announced
# in the schedule channel. That is why "Monitor `lineup` did not post" appeared under
# "mlb schedule", and why the schedule channel looked broken when it was fine.
#
# A monitor's failure belongs in that monitor's own channel, beside the content it
# failed to post. These are the exact webhooks each monitor already publishes to.
MONITOR_ALERT_WEBHOOK = {
    "schedule": "DISCORD_WEBHOOK_MLB_SCHEDULE",
    "lineup": "DISCORD_WEBHOOK_MLB_STARTING_LINEUPS",
    "pitcher": "DISCORD_WEBHOOK_MLB_PROBABLE_PITCHERS",
    "umpire": "DISCORD_WEBHOOK_MLB_UMPIRES",
    "umpire_consolidated": "DISCORD_WEBHOOK_MLB_UMPIRES",
}


def _monitor_alert_webhook(monitor):
    """The monitor's own channel, or None to fall back to the system alert path."""
    env_name = MONITOR_ALERT_WEBHOOK.get(monitor)
    return os.environ.get(env_name, "").strip() if env_name else ""


def _preflight_signature(receipt):
    """The KIND of failure, independent of which game hit it.

    Errors read `game=0:side=away:missing_team_id`. The game and side change every
    row, so keying on the raw string would defeat dedup entirely. Key on the distinct
    error kinds instead, so 'the same thing is still broken' collapses to one alert
    while a genuinely NEW failure still gets through immediately.
    """
    kinds = sorted({str(e).rsplit(":", 1)[-1].split("=")[0] for e in receipt.get("errors", [])})
    return "|".join(kinds) or "unknown"


def _record_preflight_alert(monitor, receipt):
    """Return suppressed-count to send now, or None to stay quiet. Never raises."""
    import time as _time

    key = f"{monitor}:{_preflight_signature(receipt)}"
    path = _BASE_DIR / "data" / "runtime" / "mlb" / "asset_preflight_alerts.json"
    now = _time.time()
    try:
        state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        state = {}
    entry = state.get(key) or {}
    last = float(entry.get("last_sent", 0) or 0)
    pending = int(entry.get("suppressed", 0) or 0)

    if now - last < ALERT_COOLDOWN_SEC:
        state[key] = {"last_sent": last, "suppressed": pending + 1}
        send = None
    else:
        state[key] = {"last_sent": now, "suppressed": 0}
        send = pending

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    except Exception as exc:
        print(f"[ASSET PREFLIGHT] alert-state write failed: {exc}", flush=True)
        # If state cannot persist we must not go silent — fail loud, not quiet.
        return pending if send is None else send
    return send


def preflight_graphic_assets(games, monitor):
    """Fail closed before Discord if any team identity/logo cannot be proven."""
    expected_abbrs = {team_id: theme["abbr"] for team_id, theme in TEAM_THEMES.items()}
    receipt = validate_graphic_assets(
        games, monitor=monitor, expected_abbrs=expected_abbrs,
        receipt_getter=get_team_logo_receipt,
    )
    receipt_path = _BASE_DIR / "data" / "runtime" / "mlb" / "asset_preflight_v1.jsonl"
    try:
        append_preflight_receipt(receipt, receipt_path)
    except Exception as exc:
        print(f"[ASSET PREFLIGHT] receipt write failed: {exc}", flush=True)

    if receipt["status"] == "pass":
        print(
            f"[ASSET PREFLIGHT] PASS monitor={monitor} teams={receipt['teams_checked']}",
            flush=True,
        )
        return True

    print(
        f"[ASSET PREFLIGHT] BLOCKED monitor={monitor} errors={receipt['errors'][:6]}",
        flush=True,
    )
    # ALERT DEDUP 2026-08-13.
    # This alerted on EVERY blocked graphic. One missing field in the pitcher monitor
    # therefore produced an identical message per game, per run, indefinitely — a wall
    # of noise that trains everyone to ignore the channel, which is exactly how a real
    # outage goes unnoticed. Collapse repeats of the same failure to one message per
    # monitor per cooldown, and say how many were folded in.
    suppressed = _record_preflight_alert(monitor, receipt)
    if suppressed is None:
        return False  # identical failure already reported inside the cooldown

    fields = [
        {"name": "Teams checked", "value": str(receipt["teams_checked"]), "inline": True},
        {"name": "Errors", "value": "\n".join(receipt["errors"][:8])[:1000]},
    ]
    if suppressed:
        fields.append({
            "name": "Repeats folded in",
            "value": f"{suppressed} identical alert(s) suppressed since the last message",
            "inline": True,
        })
    embed = {
        "title": "MLB graphic blocked by asset preflight",
        "description": f"Monitor `{monitor}` did not post because team identity/logo proof failed.",
        "color": 0xDC2626,
        "fields": fields,
        "footer": {"text": "Inspect data/runtime/mlb/asset_preflight_v1.jsonl"},
    }

    # Send to the monitor's OWN channel. Only fall back to the system alert path when
    # this monitor has no channel of its own, so an alert can never go missing.
    hook = _monitor_alert_webhook(monitor)
    if hook:
        try:
            resp = SESSION.post(hook, json={"embeds": [embed]}, timeout=15)
            if resp.status_code < 300:
                print(f"[ASSET PREFLIGHT] alert -> {monitor} channel ({resp.status_code})",
                      flush=True)
                return False
            print(f"[ASSET PREFLIGHT] {monitor} channel returned {resp.status_code}; "
                  f"falling back to system alert", flush=True)
        except Exception as exc:
            print(f"[ASSET PREFLIGHT] {monitor} channel post failed: {exc}; "
                  f"falling back to system alert", flush=True)

    try:
        from event_logger import send_discord_system_alert

        send_discord_system_alert(
            "MLB graphic blocked by asset preflight",
            f"Monitor `{monitor}` did not post because team identity/logo proof failed.",
            color=0xDC2626,
            fields=fields,
            footer="Inspect data/runtime/mlb/asset_preflight_v1.jsonl",
        )
    except Exception:
        pass
    return False


def _remove_bg(img):
    """Remove solid-color background from a headshot that lacks transparency.
    Samples the corner color and removes pixels close to it."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    alpha = img.split()[3]
    # Check if image already has meaningful transparency
    transparent = sum(1 for p in alpha.getdata() if p < 128)
    if transparent > img.size[0] * img.size[1] * 0.05:
        return img  # Already has transparency, leave it

    # Sample background color from corners
    px = img.load()
    w, h = img.size
    corners = [px[2, 2], px[w-3, 2], px[2, h-3], px[w-3, h-3]]
    # Average corner color (ignore alpha)
    bg_r = sum(c[0] for c in corners) // 4
    bg_g = sum(c[1] for c in corners) // 4
    bg_b = sum(c[2] for c in corners) // 4

    # Remove pixels close to background color
    threshold = 40
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            dist = abs(r - bg_r) + abs(g - bg_g) + abs(b - bg_b)
            if dist < threshold:
                px[x, y] = (r, g, b, 0)
            elif dist < threshold * 2:
                # Soft edge — partial transparency
                fade = int(255 * (dist - threshold) / threshold)
                px[x, y] = (r, g, b, min(a, fade))
    return img


def fetch_transparent_headshot(player_id, size=(200, 200)):
    """Fetch transparent silo headshot from mlbstatic with local caching.
    Cache prevents intermittent CDN failures from losing known-good headshots."""
    if not player_id:
        return None

    # 1. Check local cache first
    cached = _get_cached_headshot(player_id, size)
    if cached is not None:
        return cached

    # 2. Fetch from CDN
    url = (
        f"https://img.mlbstatic.com/mlb-photos/image/upload/"
        f"d_people:generic:headshot:silo:current.png/"
        f"v1/people/{player_id}/headshot/silo/current"
    )
    try:
        r = SESSION.get(url, timeout=5)
        if r.status_code != 200:
            return None
        img = Image.open(BytesIO(r.content)).convert("RGBA")
        img = _remove_bg(img)

        # 3. Check if CDN returned the generic silhouette
        if _is_generic_headshot(img):
            # CDN returned generic — check if we have a cached real one (even if stale)
            stale_path = _HEADSHOT_CACHE_DIR / f"{player_id}.png"
            if stale_path.exists():
                try:
                    stale_img = Image.open(str(stale_path)).convert("RGBA")
                    print(f"[HEADSHOT CACHE] CDN returned generic for {player_id}, using cached real headshot", flush=True)
                    return stale_img.resize(size, Image.LANCZOS)
                except Exception:
                    pass
            return img.resize(size, Image.LANCZOS)

        # 4. Cache the non-generic headshot
        _cache_headshot(player_id, img)
        return img.resize(size, Image.LANCZOS)
    except Exception:
        # Network failure — try stale cache
        stale_path = _HEADSHOT_CACHE_DIR / f"{player_id}.png"
        if stale_path.exists():
            try:
                stale_img = Image.open(str(stale_path)).convert("RGBA")
                print(f"[HEADSHOT CACHE] CDN failed for {player_id}, using stale cache", flush=True)
                return stale_img.resize(size, Image.LANCZOS)
            except Exception:
                pass
        return None


def fetch_generic_headshot(size=(200, 200)):
    """Fetch the generic MLB silhouette headshot for TBD pitchers."""
    url = "https://img.mlbstatic.com/mlb-photos/image/upload/d_people:generic:headshot:silo:current.png/v1/people/0/headshot/silo/current"
    try:
        r = SESSION.get(url, timeout=5)
        img = Image.open(BytesIO(r.content)).convert("RGBA")
        return img.resize(size, Image.LANCZOS)
    except Exception:
        return None


def paste_c(canvas, img, cx, cy):
    if img:
        canvas.alpha_composite(img, (int(cx - img.width // 2), int(cy - img.height // 2)))


def mkfont(path, size):
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def tw(draw, txt, f):
    bb = draw.textbbox((0, 0), txt, font=f)
    return bb[2] - bb[0]


def fit_font(draw, txt, fpath, start, maxw):
    sz = start
    while sz >= 10:
        f = mkfont(fpath, sz)
        if tw(draw, txt, f) <= maxw:
            return f
        sz -= 1
    return mkfont(fpath, 10)


def draw_header(canvas, draw, W, date_str):
    """MLB logo centered above DAILY SCHEDULE title, then date pill."""
    formatted = datetime.strptime(date_str, "%Y-%m-%d").strftime("%A, %B %d, %Y").upper()
    f_title, f_date = mkfont(F_BLACK, 110), mkfont(F_BOLD, 36)

    # ── MLB logo (centered, above title) ──
    logo_h = 600
    logo_top = 20
    try:
        mlb = None
        if os.path.exists(MLB_LOGO_PATH):
            mlb = Image.open(MLB_LOGO_PATH).convert("RGBA")
        if mlb is None or mlb.size[0] < 200:
            r = SESSION.get(MLB_LOGO_URL, timeout=5)
            if r.status_code == 200:
                mlb = Image.open(BytesIO(r.content)).convert("RGBA")
        if mlb:
            ratio = mlb.width / mlb.height
            mlb = mlb.resize((int(logo_h * ratio), logo_h), Image.LANCZOS)
            canvas.alpha_composite(mlb, ((W - mlb.width) // 2, logo_top))
            logo_bottom = logo_top + logo_h - 80  # overlap text into logo
        else:
            logo_bottom = 30
    except Exception as e:
        print(f"[WARN] MLB logo failed: {e}", flush=True)
        logo_bottom = 30

    # ── "DAILY SCHEDULE" text right below logo ──
    w_daily = tw(draw, "DAILY ", f_title)
    w_sched = tw(draw, "SCHEDULE", f_title)
    tx = (W - (w_daily + w_sched)) // 2
    ty = logo_bottom
    draw.text((tx, ty), "DAILY ", font=f_title, fill=(255, 255, 255), anchor="lt")
    draw.text((tx + w_daily, ty), "SCHEDULE", font=f_title, fill=(37, 99, 235), anchor="lt")

    # ── Date pill ──
    pill_y = ty + 130
    pill_w = tw(draw, formatted, f_date) + 100
    draw.rounded_rectangle(
        [(W - pill_w) // 2, pill_y, (W + pill_w) // 2, pill_y + 60],
        radius=30, fill=(37, 99, 235)
    )
    draw.text((W // 2, pill_y + 30), formatted, font=f_date, fill=(255, 255, 255), anchor="mm")

    return pill_y + 110


def draw_game_card(canvas, draw, game, y, W):
    """300px game card with 200px transparent headshots and Supabase logos."""
    CARD_H, PAD = 300, 50
    mid_y = y + CARD_H // 2
    cx = W // 2

    # Card background
    cl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(cl).rounded_rectangle(
        [PAD, y, W - PAD, y + CARD_H], radius=30,
        fill=(13, 24, 41, 215), outline=(30, 58, 95, 170), width=3
    )
    canvas.alpha_composite(cl)
    draw = ImageDraw.Draw(canvas)

    CIRC_R, HEAD_SZ = 86, (200, 200)
    CIRC_D = CIRC_R * 2  # 172px full circle diameter
    a_logo_x, a_head_x = PAD + 100, PAD + 310
    h_logo_x, h_head_x = W - PAD - 100, W - PAD - 310

    for side in ["away", "home"]:
        team = game["teams"][side]
        tid = team["team"]["id"]
        theme = TEAM_THEMES.get(tid, {"circle": "#1e293b", "abbr": "???"})
        c_x = a_logo_x if side == "away" else h_logo_x

        # Team circle background
        draw.ellipse(
            [c_x - CIRC_R, mid_y - CIRC_R, c_x + CIRC_R, mid_y + CIRC_R],
            fill=hex_to_rgb(theme["circle"])
        )

        # Logo: MLB teams get padding inside circle, international flags fill full circle
        logo = get_supabase_logo(tid)
        if logo:
            is_international = tid not in MLB_TEAM_IDS
            if is_international:
                logo_sz = CIRC_D
            else:
                logo_sz = int(CIRC_D * 0.72)  # ~124px inside 172px circle

            logo = logo.resize((logo_sz, logo_sz), Image.LANCZOS)

            # Build CIRC_D×CIRC_D composite with logo centered, clipped to circle
            composite = Image.new("RGBA", (CIRC_D, CIRC_D), (0, 0, 0, 0))
            offset = (CIRC_D - logo_sz) // 2
            composite.alpha_composite(logo, (offset, offset))

            circ_mask = Image.new("L", (CIRC_D, CIRC_D), 0)
            ImageDraw.Draw(circ_mask).ellipse((0, 0, CIRC_D - 1, CIRC_D - 1), fill=255)

            from PIL import ImageChops
            comp_alpha = composite.split()[3]
            final_mask = ImageChops.darker(comp_alpha, circ_mask)
            composite.putalpha(final_mask)

            paste_c(canvas, composite, c_x, mid_y)

        # Abbreviation badge
        bx, by = c_x - 30, mid_y + CIRC_R + 5
        draw.rounded_rectangle([bx, by, bx + 60, by + 24], radius=3, fill=(255, 255, 255))
        draw.text(
            (c_x, by + 12), theme.get("abbr", "???"),
            font=mkfont(F_BLACK, 15), fill=(10, 10, 10), anchor="mm"
        )

        # Pitcher headshot + name (clipped to available space before time box)
        p_data = team.get("probablePitcher")
        hx = a_head_x if side == "away" else h_head_x

        if p_data:
            hs = fetch_transparent_headshot(p_data["id"], HEAD_SZ)
            if hs:
                paste_c(canvas, hs, hx, mid_y)

            parts = p_data["fullName"].split()
            fn, ln = parts[0].upper(), parts[-1].upper()
        else:
            # TBD pitcher — show generic silhouette + "TBD" label
            hs = fetch_generic_headshot(HEAD_SZ)
            if hs:
                paste_c(canvas, hs, hx, mid_y)
            fn, ln = "", "TBD"

        # Calculate available width: from headshot edge to time box edge
        TIME_BOX_HALF = 100  # cx ± 100 safe zone
        if side == "away":
            tx_offset = hx + 110
            avail_w = max((cx - TIME_BOX_HALF) - tx_offset - 8, 60)
        else:
            tx_offset = hx - 110
            avail_w = max(tx_offset - (cx + TIME_BOX_HALF) - 8, 60)

        anchor = "la" if side == "away" else "ra"
        if fn:
            f_fn = fit_font(draw, fn, F_BOLD, 22, avail_w)
            draw.text((tx_offset, mid_y - 30), fn, font=f_fn, fill=(148, 163, 184), anchor=anchor)
        f_ln = fit_font(draw, ln, F_BLACK, 32, avail_w)
        ln_color = (100, 116, 139) if ln == "TBD" else (255, 255, 255)
        draw.text((tx_offset, mid_y + 2 if fn else mid_y - 14), ln, font=f_ln, fill=ln_color, anchor=anchor)

    # VS text
    draw.text((cx, mid_y - 65), "VS", font=mkfont(F_BLACK, 42), fill=(70, 90, 120, 255), anchor="mm")

    # Time box
    tl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(tl).rounded_rectangle(
        [cx - 90, mid_y - 10, cx + 90, mid_y + 65],
        radius=15, fill=(2, 6, 20, 255), outline=(30, 99, 235, 230), width=2
    )
    canvas.alpha_composite(tl)
    draw = ImageDraw.Draw(canvas)

    t_str = game.get("time_str", "TBD")
    draw.text(
        (cx, mid_y + 25), t_str,
        font=fit_font(draw, t_str, F_BLACK, 36, 160),
        fill=(255, 255, 255), anchor="mm"
    )

    return draw


def build_schedule_embed(games, date_str):
    """Build a Discord embed object with game listing sorted by time."""
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    sorted_games = sorted(games, key=lambda g: g.get("gameDate", ""))

    lines = []
    for g in sorted_games:
        away_name = g["teams"]["away"]["team"].get("name", "???")
        home_name = g["teams"]["home"]["team"].get("name", "???")
        t = g.get("time_str", "TBD")
        lines.append(f"{away_name} @ {home_name} - {t}")

    return {
        "title": f"MLB Schedule - {dt.strftime('%B %d, %Y')}",
        "description": "\n".join(lines),
        "color": 0x1E90FF,
        "timestamp": datetime.utcnow().isoformat(),
    }


def post_to_discord(path, games=None, date_str=None):
    """Post infographic + embed listing to Discord. Called by mlb_schedule_monitor_v003."""
    if not preflight_graphic_assets(games or [], "schedule"):
        return False
    try:
        with open(path, "rb") as f:
            # Build multipart payload with embed + image
            payload = {}
            if games and date_str:
                embed = build_schedule_embed(games, date_str)
                payload["payload_json"] = json.dumps({"embeds": [embed]})

            r = requests.post(
                SCHEDULE_WEBHOOK,
                data=payload,
                files={"file": ("mlb_schedule.png", f, "image/png")},
                timeout=30
            )
        if r.status_code in (200, 204):
            print(f"[DISCORD] OK ({r.status_code})", flush=True)
            try:
                from discord_post_logger import log_post, save_image
                embed = build_schedule_embed(games, date_str) if games and date_str else None
                img_url = save_image("schedule", path, date_str or "schedule")
                log_post("schedule_monitor", "#mlb-schedule", "graphic",
                         title=embed.get("title") if embed else "MLB Schedule Infographic",
                         description=embed.get("description") if embed else None,
                         color=0x1E90FF, has_image=True, image_name="mlb_schedule.png",
                         image_url=img_url)
            except Exception:
                pass
            return True
        print(f"[DISCORD] Error {r.status_code}: {r.text[:200]}", flush=True)
        return False
    except Exception as e:
        print(f"[DISCORD] {e}", flush=True)
        return False


def generate_infographic(date_str=None, output="mlb_infographic.png"):
    """Generate the daily schedule infographic. Called by mlb_schedule_monitor_v003."""
    if not date_str:
        date_str = datetime.now().strftime("%Y-%m-%d")

    print(f"[+] Fetching schedule for {date_str} ...", flush=True)
    r = requests.get(
        f"https://statsapi.mlb.com/api/v1/schedule?sportId=1&date={date_str}&hydrate=team,probablePitcher",
        timeout=15
    )
    data = r.json()

    if not data.get("dates"):
        print("No games found.", flush=True)
        return None, None, None

    raw_games = data["dates"][0]["games"]  # Show ALL games, no cap
    games = []
    for g in raw_games:
        try:
            utc = datetime.fromisoformat(g["gameDate"].replace("Z", "+00:00"))
            g["time_str"] = (utc - timedelta(hours=4)).strftime("%I:%M %p").lstrip("0")
        except Exception:
            g["time_str"] = "TBD"
        games.append(g)

    n = len(games)
    print(f"[+] {n} game(s) found.", flush=True)

    W = 1600
    H = max(830 + n * 320 + 40, 1200)  # header ~780px (600px logo, tight) + cards

    canvas = Image.new("RGBA", (W, H), (2, 6, 23, 255))
    draw = ImageDraw.Draw(canvas)

    y = draw_header(canvas, draw, W, date_str)

    for i, game in enumerate(games):
        print(f"  [{i+1}/{n}] ...", end=" ", flush=True)
        draw = draw_game_card(canvas, draw, game, y, W)
        y += 320
        print("done", flush=True)

    canvas.convert("RGB").save(output, quality=90, optimize=True)
    print(f"[DONE] {output}  ({W}x{H})", flush=True)
    return output, games, date_str


if __name__ == "__main__":
    date_arg = sys.argv[1] if len(sys.argv) > 1 else None
    out, games, ds = generate_infographic(date_str=date_arg)
    if out:
        post_to_discord(out, games=games, date_str=ds)
