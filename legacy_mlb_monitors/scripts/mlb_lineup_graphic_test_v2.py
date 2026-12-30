#!/usr/bin/env python3
"""
MLB LINEUP GRAPHIC - TEST SCRIPT
Run this in VSC to test the lineup image generation.

Requirements:
    pip install pillow requests

What it does:
    1. Fetches today's MLB schedule + lineups from MLB Stats API (FREE)
    2. Fetches team logos from ESPN CDN (FREE, no key needed)
    3. Fetches player headshots from MLB Photos CDN (FREE, no key needed)
    4. Generates a lineup card PNG for each game that has lineups posted
    5. Saves PNG files to ./lineup_output/ folder
    6. Does NOT post to Discord (test mode)

To enable Discord posting, set DISCORD_WEBHOOK at the bottom.
"""

import json
import os
import sys
import datetime as dt
import urllib.request
import urllib.error
import ssl
import traceback
from io import BytesIO
from pathlib import Path

# ── PIL ────────────────────────────────────────────────────────────────────────
try:
    from PIL import Image, ImageDraw, ImageFont, ImageFilter
except ImportError:
    print("ERROR: Pillow not installed. Run: pip install pillow")
    sys.exit(1)

# ── OPTIONAL: requests for headshots (fallback to urllib if not installed) ─────
try:
    import requests as _requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

# ── OUTPUT DIR ─────────────────────────────────────────────────────────────────
OUTPUT_DIR = Path("./lineup_output")
OUTPUT_DIR.mkdir(exist_ok=True)

# ── DISCORD (leave empty for test mode) ───────────────────────────────────────
DISCORD_WEBHOOK = ""  # paste your webhook here to enable posting

# ── COLORS — UC Berkeley / ABET palette (matches schedule graphic) ─────────────
C = {
    'bg':           (1,   1,  51),   # Blue Dark       #010133
    'bg_grad':      (0,  38, 118),   # Berkeley Blue   #002676
    'gold':         (253,181,  21),  # California Gold #FDB515
    'gold_mid':     (245,220, 160),
    'gold_end':     (230,230, 230),
    'white':        (255,255, 255),
    'black':        (0,   0,   0),
    'gray_dark':    (64,  64,  64),
    'gray_med':     (128,128, 128),
    'gray_light':   (192,192, 192),
    'blue_med':     (0,  74, 174),   # #004AAE
    'blue_light':   (159,209, 255),  # #9FD1FF
    'rose_med':     (231, 17,  94),  # #E7115E
    'green_med':    (1,  137,  67),  # #018943
    'text_primary': (0,   0,   0),
    'text_sec':     (64,  64,  64),
    'text_label':   (0,  74, 174),
}

# ── TEAM ID MAP (MLB Stats API team IDs) ───────────────────────────────────────
TEAM_IDS = {
    'ARI':109,'AZ':109,'ATL':144,'BAL':110,'BOS':111,
    'CHC':112,'CWS':145,'CHW':145,'CIN':113,'CLE':114,
    'COL':115,'DET':116,'HOU':117,'KC':118,'KCR':118,
    'LAA':108,'LAD':119,'MIA':146,'MIL':158,'MIN':142,
    'NYM':121,'NYY':147,'OAK':133,'ATH':133,'PHI':143,
    'PIT':134,'SD':135,'SF':137,'SEA':136,'STL':138,
    'TB':139,'TEX':140,'TOR':141,'WSH':120,'WAS':120,
}

# ── SSL context (skip verify — same pattern as your existing scripts) ──────────
SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


# ═══════════════════════════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def api_get(url: str, timeout: int = 15):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MLB-LineupTest/1.0"})
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        print(f"  [API ERR] {url[:80]} — {e}")
        return None


def fetch_image_bytes(url: str, timeout: int = 8):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MLB-LineupTest/1.0"})
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            return r.read()
    except:
        return None


def get_font(size: int, bold: bool = False):
    """Cross-platform font loader — tries system fonts, falls back to default."""
    candidates = []
    if sys.platform == "win32":
        candidates = [
            r"/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else r"/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            r"/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else r"/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    elif sys.platform == "darwin":
        candidates = [
            "/System/Library/Fonts/Helvetica.ttc",
            "/Library/Fonts/Arial Bold.ttf" if bold else "/Library/Fonts/Arial.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf",
        ]
    else:  # Linux / GHA
        candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans.ttf",
        ]
    for p in candidates:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except:
                pass
    return ImageFont.load_default()


def load_team_logo(abbrev: str, size: int = 60) -> Image.Image | None:
    """Load team logo — ESPN CDN PNG (no local files needed)."""
    tid = TEAM_IDS.get(abbrev.upper())
    
    # Try MLB static first
    if tid:
        url = f"https://www.mlbstatic.com/team-logos/{tid}.svg"
        data = fetch_image_bytes(url)
        if data:
            try:
                import cairosvg
                png = cairosvg.svg2png(bytestring=data, output_width=size, output_height=size)
                return Image.open(BytesIO(png)).convert("RGBA")
            except ImportError:
                pass  # cairosvg not installed, fall through to ESPN
    
    # ESPN CDN PNG fallback (no cairosvg needed)
    espn_map = {
        'ARI':'ari','AZ':'ari','ATL':'atl','BAL':'bal','BOS':'bos',
        'CHC':'chc','CWS':'cws','CHW':'cws','CIN':'cin','CLE':'cle',
        'COL':'col','DET':'det','HOU':'hou','KC':'kc','KCR':'kc',
        'LAA':'laa','LAD':'lad','MIA':'mia','MIL':'mil','MIN':'min',
        'NYM':'nym','NYY':'nyy','OAK':'oak','ATH':'oak','PHI':'phi',
        'PIT':'pit','SD':'sd','SF':'sf','SEA':'sea','STL':'stl',
        'TB':'tb','TEX':'tex','TOR':'tor','WSH':'wsh','WAS':'wsh',
    }
    slug = espn_map.get(abbrev.upper(), abbrev.lower())
    url = f"https://a.espncdn.com/i/teamlogos/mlb/500/{slug}.png"
    data = fetch_image_bytes(url)
    if data:
        try:
            img = Image.open(BytesIO(data)).convert("RGBA")
            img = img.resize((size, size), Image.Resampling.LANCZOS)
            return img
        except:
            pass
    return None


def load_player_headshot(player_id: int | None, size: int = 80) -> Image.Image | None:
    """Load player headshot from MLB Photos CDN."""
    if not player_id:
        return None
    url = (
        f"https://img.mlbstatic.com/mlb-photos/image/upload/"
        f"d_people:generic:headshot:67:current.png/w_213,q_auto:best/"
        f"v1/people/{player_id}/headshot/67/current"
    )
    data = fetch_image_bytes(url)
    if data:
        try:
            photo = Image.open(BytesIO(data)).convert("RGBA")
            # Resize preserving aspect ratio, no cropping
            w, h = photo.size
            ratio = w / h
            if ratio >= 1:
                nw, nh = size, int(size / ratio)
            else:
                nw, nh = int(size * ratio), size
            photo = photo.resize((nw, nh), Image.Resampling.LANCZOS)
            canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            canvas.paste(photo, ((size - nw) // 2, (size - nh) // 2), photo)
            return canvas
        except:
            pass
    return None


def draw_gradient_bg(draw: ImageDraw.ImageDraw, w: int, h: int):
    for i in range(h):
        t = i / h
        r = int(C['bg'][0] * (1-t) + C['bg_grad'][0] * t)
        g = int(C['bg'][1] * (1-t) + C['bg_grad'][1] * t)
        b = int(C['bg'][2] * (1-t) + C['bg_grad'][2] * t)
        draw.line([(0, i), (w, i)], fill=(r, g, b))


def draw_gold_card(img: Image.Image, draw: ImageDraw.ImageDraw,
                   x: int, y: int, w: int, h: int, radius: int = 12):
    """Gold→grey gradient card with drop shadow — identical to schedule graphic."""
    # Shadow
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle([(x+5, y+5), (x+w+5, y+h+5)], radius=radius, fill=(0,0,0,100))
    shadow = shadow.filter(ImageFilter.GaussianBlur(4))
    img.paste(shadow, (0, 0), shadow)

    # Card gradient
    card = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    cd = ImageDraw.Draw(card)
    for i in range(h):
        t = i / h
        if t < 0.25:
            lr = t / 0.25
            r = int(C['gold'][0]*(1-lr) + C['gold_mid'][0]*lr)
            g = int(C['gold'][1]*(1-lr) + C['gold_mid'][1]*lr)
            b = int(C['gold'][2]*(1-lr) + C['gold_mid'][2]*lr)
        else:
            lr = (t - 0.25) / 0.75
            r = int(C['gold_mid'][0]*(1-lr) + C['gold_end'][0]*lr)
            g = int(C['gold_mid'][1]*(1-lr) + C['gold_end'][1]*lr)
            b = int(C['gold_mid'][2]*(1-lr) + C['gold_end'][2]*lr)
        cd.line([(0, i), (w, i)], fill=(r, g, b))

    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([(0,0),(w,h)], radius=radius, fill=255)
    card.putalpha(mask)
    img.paste(card, (x, y), card)
    draw.rounded_rectangle([(x,y),(x+w,y+h)], radius=radius,
                            fill=None, outline=C['gray_med'], width=2)


# ═══════════════════════════════════════════════════════════════════════════════
# MLB API
# ═══════════════════════════════════════════════════════════════════════════════

def parse_game_time(game_date_str: str) -> str:
    """Convert UTC ISO string → ET display string."""
    try:
        aware = dt.datetime.fromisoformat(game_date_str.replace("Z", "+00:00"))
        et = aware - dt.timedelta(hours=4)  # EDT offset; good for spring/regular season
        return et.strftime("%-I:%M %p ET").lstrip("0") if sys.platform != "win32" else \
               et.strftime("%#I:%M %p ET")
    except:
        return "TBD"


def fetch_schedule_and_lineups(date_str: str = None):
    """Fetch today's schedule with lineups + probable pitchers from MLB Stats API."""
    if not date_str:
        date_str = dt.datetime.now().strftime("%Y-%m-%d")

    url = (
        f"https://statsapi.mlb.com/api/v1/schedule"
        f"?sportId=1&date={date_str}"
        f"&hydrate=team,probablePitcher,lineups,linescore,decisions"
        f"&gameType=S,R"  # Spring Training + Regular Season
    )
    print(f"Fetching schedule for {date_str}...")
    data = api_get(url)
    if not data:
        return []

    games = []
    for date_entry in data.get("dates", []):
        for game in date_entry.get("games", []):
            info = extract_game(game)
            if info:
                games.append(info)

    games.sort(key=lambda g: g["game_time_et"])
    print(f"Found {len(games)} games. Games with lineups: {sum(1 for g in games if g['has_lineup'])}")
    return games


def extract_game(game: dict) -> dict | None:
    try:
        gp       = game.get("gamePk")
        gdate    = game.get("gameDate", "")
        status   = game.get("status", {}).get("detailedState", "Scheduled")
        teams    = game.get("teams", {})

        away_t   = teams.get("away", {}).get("team", {})
        home_t   = teams.get("home", {}).get("team", {})
        away_rec = teams.get("away", {}).get("leagueRecord", {})
        home_rec = teams.get("home", {}).get("leagueRecord", {})

        away_pp  = teams.get("away", {}).get("probablePitcher") or {}
        home_pp  = teams.get("home", {}).get("probablePitcher") or {}

        # Lineups
        lineups_raw = game.get("lineups", {})
        away_order  = extract_batting_order(lineups_raw.get("awayPlayers", []))
        home_order  = extract_batting_order(lineups_raw.get("homePlayers", []))
        has_lineup  = bool(away_order or home_order)

        return {
            "game_pk":          gp,
            "game_time_et":     parse_game_time(gdate),
            "status":           status,
            "away_abbrev":      away_t.get("abbreviation", "???"),
            "away_name":        away_t.get("name", ""),
            "away_wins":        away_rec.get("wins", 0),
            "away_losses":      away_rec.get("losses", 0),
            "away_pitcher_id":  away_pp.get("id"),
            "away_pitcher":     away_pp.get("fullName", "TBD"),
            "away_order":       away_order,
            "home_abbrev":      home_t.get("abbreviation", "???"),
            "home_name":        home_t.get("name", ""),
            "home_wins":        home_rec.get("wins", 0),
            "home_losses":      home_rec.get("losses", 0),
            "home_pitcher_id":  home_pp.get("id"),
            "home_pitcher":     home_pp.get("fullName", "TBD"),
            "home_order":       home_order,
            "has_lineup":       has_lineup,
            "posted_at":        dt.datetime.now(dt.timezone.utc).strftime("%I:%M %p UTC") if has_lineup else None,
        }
    except Exception as e:
        print(f"  [WARN] extract_game error: {e}")
        return None


def extract_batting_order(players: list) -> list:
    """Extract batting order [{order, id, name, position}, ...]"""
    order = []
    for p in players:
        bat_pos = p.get("battingOrder")
        if bat_pos and str(bat_pos)[-2:] == "00":  # e.g. 100, 200 ... 900
            pos  = p.get("allPositions", [{}])[0].get("abbreviation", "")
            pid  = p.get("person", {}).get("id")
            name = p.get("person", {}).get("fullName", "Unknown")
            order.append({
                "order":    int(str(bat_pos)[:-2]),
                "id":       pid,
                "name":     name,
                "position": pos,
            })
    order.sort(key=lambda x: x["order"])
    return order[:9]


# ═══════════════════════════════════════════════════════════════════════════════
# GRAPHIC GENERATION
# ═══════════════════════════════════════════════════════════════════════════════

def create_lineup_image(game: dict) -> Image.Image:
    """
    Generate a lineup card image for one game.

    Layout:
    ┌──────────────────────────────────────────────────────────┐
    │  HEADER: AWAY @ HOME  •  time  •  lineups posted at XX  │
    │  AWAY LOGO         HOME LOGO                             │
    │  ─────────────────────────────────────────────          │
    │  [headshot] 1. Name (POS)   [headshot] 1. Name (POS)   │
    │  ...×9                      ...×9                        │
    │  SP: Name                   SP: Name                     │
    └──────────────────────────────────────────────────────────┘
    """
    # ── dimensions ────────────────────────────────────────────
    W        = 1400
    PADDING  = 30
    HDR_H    = 110
    LOGO_H   = 80
    ROW_H    = 68        # height per batting order row
    PHOTO_SZ = 54        # player headshot size
    SP_H     = 60        # starter pitcher row
    FOOTER_H = 50
    COL_W    = (W - PADDING * 3) // 2   # two equal columns

    ROWS     = max(len(game["away_order"]), len(game["home_order"]))
    if ROWS == 0:
        ROWS = 9
    LOGO_SECTION = LOGO_H + 40    # logo + label + divider + col header
    BODY_H   = LOGO_SECTION + ROWS * ROW_H + SP_H + 30
    H        = HDR_H + BODY_H + FOOTER_H + PADDING * 3

    # ── canvas ────────────────────────────────────────────────
    img  = Image.new("RGBA", (W, H), C['bg'])
    draw = ImageDraw.Draw(img)
    draw_gradient_bg(draw, W, H)

    # ── fonts ─────────────────────────────────────────────────
    f_title   = get_font(42, bold=True)
    f_sub     = get_font(24, bold=True)
    f_sub2    = get_font(22)
    f_name    = get_font(22, bold=True)
    f_pos     = get_font(20)
    f_ord     = get_font(24, bold=True)
    f_sp      = get_font(22, bold=True)
    f_sp2     = get_font(20)
    f_footer  = get_font(18)

    # ── header card ───────────────────────────────────────────
    draw_gold_card(img, draw, PADDING, PADDING, W - PADDING*2, HDR_H - 10, radius=14)

    # matchup title
    away_a = game["away_abbrev"]
    home_a = game["home_abbrev"]
    title  = f"{away_a}  @  {home_a}"
    tb     = draw.textbbox((0,0), title, font=f_title)
    tx     = (W - (tb[2]-tb[0])) // 2
    draw.text((tx, PADDING + 10), title, font=f_title, fill=C['text_primary'])

    # time + posted
    time_str   = game["game_time_et"]
    posted_str = f"Lineups posted: {game['posted_at']}" if game["posted_at"] else "Lineups: TBD"
    sub_line   = f"{time_str}   •   {posted_str}"
    sb         = draw.textbbox((0,0), sub_line, font=f_sub2)
    sx         = (W - (sb[2]-sb[0])) // 2
    draw.text((sx, PADDING + 62), sub_line, font=f_sub2, fill=C['text_sec'])

    # ── body ──────────────────────────────────────────────────
    body_y = PADDING + HDR_H

    # logos
    logo_y = body_y + 14
    away_logo = load_team_logo(away_a, size=LOGO_H)
    home_logo = load_team_logo(home_a, size=LOGO_H)

    away_cx = PADDING + COL_W // 2
    home_cx = PADDING * 2 + COL_W + COL_W // 2

    if away_logo:
        img.paste(away_logo, (away_cx - LOGO_H//2, logo_y), away_logo)
    else:
        draw.ellipse([(away_cx-LOGO_H//2, logo_y),(away_cx+LOGO_H//2, logo_y+LOGO_H)],
                     fill=C['blue_med'])
        draw.text((away_cx-15, logo_y+22), away_a[:3], font=f_sub, fill=C['white'])

    if home_logo:
        img.paste(home_logo, (home_cx - LOGO_H//2, logo_y), home_logo)
    else:
        draw.ellipse([(home_cx-LOGO_H//2, logo_y),(home_cx+LOGO_H//2, logo_y+LOGO_H)],
                     fill=C['blue_med'])
        draw.text((home_cx-15, logo_y+22), home_a[:3], font=f_sub, fill=C['white'])

    # team name + record under logo
    away_label = f"{game['away_name']}  ({game['away_wins']}-{game['away_losses']})"
    home_label = f"{game['home_name']}  ({game['home_wins']}-{game['home_losses']})"
    alb = draw.textbbox((0,0), away_label, font=f_pos)
    hlb = draw.textbbox((0,0), home_label, font=f_pos)
    draw.text((away_cx - (alb[2]-alb[0])//2, logo_y + LOGO_H + 4),
              away_label, font=f_pos, fill=C['blue_light'])
    draw.text((home_cx - (hlb[2]-hlb[0])//2, logo_y + LOGO_H + 4),
              home_label, font=f_pos, fill=C['blue_light'])

    # divider
    div_y = logo_y + LOGO_H + 36
    draw.line([(PADDING, div_y), (W - PADDING, div_y)], fill=C['blue_med'], width=2)

    # column headers
    hdr_y = div_y + 10
    draw.text((PADDING + 10, hdr_y), "BATTING ORDER", font=f_sub, fill=C['gold'])
    draw.text((PADDING*2 + COL_W + 10, hdr_y), "BATTING ORDER", font=f_sub, fill=C['gold'])

    # ── batting order rows ────────────────────────────────────
    rows_y = hdr_y + 38

    def draw_player_row(col_x: int, row_y: int, slot: int, player: dict | None):
        """Draw one batter row: headshot | #. Name (POS)"""
        # order number background bubble
        bubble_r = 18
        bx = col_x + 8
        by = row_y + (ROW_H - bubble_r*2)//2
        draw.ellipse([(bx, by), (bx + bubble_r*2, by + bubble_r*2)], fill=C['bg_grad'])
        ob = draw.textbbox((0,0), str(slot), font=f_ord)
        ow = ob[2]-ob[0]
        draw.text((bx + bubble_r - ow//2, by + bubble_r - (ob[3]-ob[1])//2 - 2),
                  str(slot), font=f_ord, fill=C['gold'])

        if player is None:
            draw.text((col_x + 48, row_y + ROW_H//2 - 11), "TBD", font=f_name, fill=C['gray_med'])
            return

        # headshot
        photo = load_player_headshot(player.get("id"), size=PHOTO_SZ)
        ph_x  = col_x + 48
        ph_y  = row_y + (ROW_H - PHOTO_SZ)//2
        if photo:
            img.paste(photo, (ph_x, ph_y), photo)
        else:
            # placeholder circle
            draw.ellipse([(ph_x, ph_y),(ph_x+PHOTO_SZ, ph_y+PHOTO_SZ)], fill=C['gray_med'])

        # name + position
        txt_x  = ph_x + PHOTO_SZ + 10
        txt_y  = row_y + (ROW_H - 46)//2
        # truncate long names
        pname  = player["name"]
        if len(pname) > 22:
            parts = pname.split()
            pname = f"{parts[0][0]}. {' '.join(parts[1:])}" if len(parts) > 1 else pname[:22]
        draw.text((txt_x, txt_y), pname, font=f_name, fill=C['text_primary'])
        pos_str = player.get("position", "")
        if pos_str:
            draw.text((txt_x, txt_y + 26), pos_str, font=f_pos, fill=C['text_label'])

    # away column
    away_col_x = PADDING
    # home column
    home_col_x = PADDING * 2 + COL_W

    # vertical divider between columns
    draw.line([(PADDING + COL_W + PADDING//2, rows_y - 4),
               (PADDING + COL_W + PADDING//2, rows_y + ROWS * ROW_H + SP_H + 4)],
              fill=C['blue_med'], width=1)

    for i in range(ROWS):
        row_y = rows_y + i * ROW_H
        slot  = i + 1

        # alternating row bg for readability
        if i % 2 == 0:
            row_bg = Image.new("RGBA", (COL_W, ROW_H), (0, 0, 0, 0))
            ImageDraw.Draw(row_bg).rectangle([(0,0),(COL_W, ROW_H)],
                                              fill=(255,255,255,18))
            img.paste(row_bg, (away_col_x, row_y), row_bg)
            img.paste(row_bg, (home_col_x, row_y), row_bg)

        away_p = game["away_order"][i] if i < len(game["away_order"]) else None
        home_p = game["home_order"][i] if i < len(game["home_order"]) else None

        draw_player_row(away_col_x, row_y, slot, away_p)
        draw_player_row(home_col_x, row_y, slot, home_p)

    # ── starting pitchers ─────────────────────────────────────
    sp_y = rows_y + ROWS * ROW_H + 14
    draw.line([(PADDING, sp_y), (W - PADDING, sp_y)], fill=C['gray_med'], width=1)
    sp_y += 10

    def draw_sp(col_x: int, abbrev: str, pitcher_id: int | None, pitcher_name: str):
        photo = load_player_headshot(pitcher_id, size=PHOTO_SZ)
        ph_x  = col_x + 10
        ph_y  = sp_y + (SP_H - PHOTO_SZ)//2
        if photo:
            img.paste(photo, (ph_x, ph_y), photo)
        else:
            draw.ellipse([(ph_x, ph_y),(ph_x+PHOTO_SZ, ph_y+PHOTO_SZ)], fill=C['gray_med'])
        tx = ph_x + PHOTO_SZ + 10
        draw.text((tx, sp_y + 8), "SP:", font=f_sp, fill=C['gold'])
        spw = draw.textbbox((0,0), "SP:", font=f_sp)[2]
        pn  = pitcher_name if pitcher_name else "TBD"
        if len(pn) > 24:
            parts = pn.split()
            pn = f"{parts[0][0]}. {' '.join(parts[1:])}" if len(parts)>1 else pn[:24]
        draw.text((tx + spw + 6, sp_y + 10), pn, font=f_sp2, fill=C['text_primary'])

    draw_sp(away_col_x, away_a, game["away_pitcher_id"], game["away_pitcher"])
    draw_sp(home_col_x, home_a, game["home_pitcher_id"], game["home_pitcher"])

    # ── footer ────────────────────────────────────────────────
    ft_y = H - FOOTER_H - PADDING
    draw.line([(PADDING, ft_y), (W - PADDING, ft_y)], fill=C['blue_med'], width=2)
    now_str = dt.datetime.now().strftime("Generated %b %d, %Y at %I:%M %p")
    draw.text((PADDING + 10, ft_y + 14), now_str, font=f_footer, fill=C['blue_light'])
    tag = "MLB Lineup Monitor v003  •  ABET"
    tb2 = draw.textbbox((0,0), tag, font=f_footer)
    draw.text((W - PADDING - (tb2[2]-tb2[0]) - 10, ft_y + 14),
              tag, font=f_footer, fill=C['gold'])

    return img.convert("RGB")


# ═══════════════════════════════════════════════════════════════════════════════
# DISCORD POST
# ═══════════════════════════════════════════════════════════════════════════════

def post_to_discord(webhook_url: str, image: Image.Image, game: dict):
    import hashlib, time as _time
    away = game["away_abbrev"]
    home = game["home_abbrev"]
    content = (
        f"**⚾ {away} @ {home}  —  {game['game_time_et']}**\n"
        f"Starting lineups posted"
        + (f" at {game['posted_at']}" if game["posted_at"] else "")
    )

    buf = BytesIO()
    image.save(buf, format="PNG", optimize=True)
    buf.seek(0)

    boundary = f"----FormBoundary{hashlib.md5(str(_time.time()).encode()).hexdigest()}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="content"\r\n\r\n'
        f"{content}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="lineup_{away}_{home}.png"\r\n'
        f"Content-Type: image/png\r\n\r\n"
    ).encode("utf-8") + buf.read() + f"\r\n--{boundary}--\r\n".encode("utf-8")

    try:
        req = urllib.request.Request(
            webhook_url, data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
        )
        with urllib.request.urlopen(req, timeout=30, context=SSL_CTX) as r:
            if r.status in (200, 204):
                print(f"  ✓ Posted to Discord: {away} @ {home}")
                return True
    except Exception as e:
        print(f"  ✗ Discord post failed: {e}")
    return False


# ═══════════════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    print("=" * 60)
    print("  MLB LINEUP GRAPHIC — TEST SCRIPT")
    print("=" * 60)

    games = fetch_schedule_and_lineups()

    if not games:
        print("No games found for today.")
        return

    # For testing: if no lineups are available yet (early in day / off-season),
    # use the first game anyway with mock batting order so you can see the layout.
    games_with_lineups = [g for g in games if g["has_lineup"]]
    
    if not games_with_lineups:
        print("\nNo lineups posted yet — generating MOCK graphic for first game to test layout...")
        mock_game = games[0]
        # inject a fake batting order so the graphic has content to render
        mock_players = [
            {"order": i+1, "id": None, "name": f"Player {i+1}", "position": ["C","1B","2B","3B","SS","LF","CF","RF","DH"][i]}
            for i in range(9)
        ]
        mock_game["away_order"] = mock_players
        mock_game["home_order"] = mock_players
        mock_game["has_lineup"] = True
        mock_game["posted_at"]  = dt.datetime.now(dt.timezone.utc).strftime("%I:%M %p UTC")
        games_with_lineups = [mock_game]

    print(f"\nGenerating graphics for {len(games_with_lineups)} game(s)...")
    for game in games_with_lineups:
        away = game["away_abbrev"]
        home = game["home_abbrev"]
        print(f"\n  {away} @ {home}  ({game['game_time_et']})")
        print(f"    Away order: {len(game['away_order'])} players")
        print(f"    Home order: {len(game['home_order'])} players")

        try:
            img = create_lineup_image(game)
            fname = OUTPUT_DIR / f"lineup_{away}_{home}_{dt.datetime.now().strftime('%H%M%S')}.png"
            img.save(fname, "PNG")
            print(f"    ✓ Saved → {fname}")

            if DISCORD_WEBHOOK:
                post_to_discord(DISCORD_WEBHOOK, img, game)
            else:
                print(f"    (Discord posting disabled — set DISCORD_WEBHOOK to enable)")

        except Exception as e:
            print(f"    ✗ Error generating graphic: {e}")
            traceback.print_exc()

    print(f"\nDone. Open ./lineup_output/ to view the PNG(s).")

