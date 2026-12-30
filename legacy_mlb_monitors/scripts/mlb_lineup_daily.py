"""
MLB Lineup Card Graphic Generator
Generates per-game lineup card images matching the schedule infographic's dark theme.
Can run standalone or be called from mlb_lineup_monitor_v003.py.

Layout (v2 - confirmed redesign):
  ┌─────────────────────────────────────┐
  │  [Away Logo]   VS   [Home Logo]     │  Header: logos + names + time
  │   Away Name  2:05 PM  Home Name     │
  ├─────────────────────────────────────┤
  │  Away Player [hs] ① [hs] Home Player│  Shared centered #, flows outward
  │  Away Player [hs] ② [hs] Home Player│
  │  ...                                │
  │  Away Player [hs] ⑨ [hs] Home Player│
  ├─────────────────────────────────────┤
  │  SP: Name [hs]    [hs] SP: Name     │
  └─────────────────────────────────────┘
"""

import os
import sys
import json
import datetime as dt
from io import BytesIO
from pathlib import Path
from typing import Optional

# Reuse all utilities from the schedule infographic
sys.path.insert(0, str(Path(__file__).parent))
from mlb_daily import (
    get_supabase_logo, fetch_transparent_headshot, fetch_generic_headshot,
    paste_c, mkfont, tw, fit_font, hex_to_rgb,
    TEAM_THEMES, MLB_TEAM_IDS, ESPN_ABBR,
    F_BLACK, F_BOLD, SESSION,
    MLB_LOGO_PATH, MLB_LOGO_URL,
    preflight_graphic_assets,
)
from PIL import Image, ImageDraw, ImageChops

# ── Config ──
BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
RUNTIME_DIR = BASE_DIR / "data" / "runtime" / "mlb"
RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

LINEUP_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_MLB_STARTING_LINEUPS", "")

# ── Layout constants ──
W = 600                        # tight card, ~3:5 aspect ratio
PAD = 20
CARD_RAD = 20
BG_COLOR = (2, 6, 23, 255)
CARD_BG = (13, 24, 41, 215)
CARD_OUTLINE = (30, 58, 95, 170)
ACCENT_BLUE = (37, 99, 235)
TEXT_WHITE = (255, 255, 255)
TEXT_GRAY = (148, 163, 184)
TEXT_DIM = (100, 116, 139)

# Header logo circles
HDR_CIRC_R = 40
HDR_CIRC_D = HDR_CIRC_R * 2

# Player rows
HEAD_SZ = 60               # player row headshot size
SP_HEAD_SZ = 80             # starting pitcher headshot
ROW_H = 68                  # batting order row height
SP_ROW_H = 90               # SP row height
SLOT_R = 16                 # centered slot bubble radius


# ── Name→ID reverse map for team IDs ──
TEAM_NAME_TO_ID = {}
for _tid in ESPN_ABBR:
    for _name, _theme in TEAM_THEMES.items():
        if _name == _tid:
            TEAM_NAME_TO_ID[_theme.get("abbr", "")] = _tid

_TEAM_NAME_MAP = {
    "Arizona Diamondbacks": 109, "Atlanta Braves": 144, "Baltimore Orioles": 110,
    "Boston Red Sox": 111, "Chicago Cubs": 112, "Chicago White Sox": 145,
    "Cincinnati Reds": 113, "Cleveland Guardians": 114, "Colorado Rockies": 115,
    "Detroit Tigers": 116, "Houston Astros": 117, "Kansas City Royals": 118,
    "Los Angeles Angels": 108, "Los Angeles Dodgers": 119, "Miami Marlins": 146,
    "Milwaukee Brewers": 158, "Minnesota Twins": 142, "New York Mets": 121,
    "New York Yankees": 147, "Oakland Athletics": 133, "Athletics": 133,
    "Philadelphia Phillies": 143, "Pittsburgh Pirates": 134, "San Diego Padres": 135,
    "Seattle Mariners": 136, "San Francisco Giants": 137, "St. Louis Cardinals": 138,
    "Tampa Bay Rays": 139, "Texas Rangers": 140, "Toronto Blue Jays": 141,
    "Washington Nationals": 120,
}


def _get_team_id(name: str, abbr: str = "") -> int:
    """Resolve team ID from name or abbreviation."""
    tid = _TEAM_NAME_MAP.get(name)
    if tid:
        return tid
    for _tid, theme in TEAM_THEMES.items():
        if theme.get("abbr") == abbr:
            return _tid
    return 0


def _draw_team_logo(canvas, draw, tid, cx, cy, radius=None, show_badge=True):
    """Draw team circle with logo. radius/show_badge allow header vs standalone use."""
    r = radius or HDR_CIRC_R
    d = r * 2
    theme = TEAM_THEMES.get(tid, {"circle": "#1e293b", "abbr": "???"})

    # Circle background
    draw.ellipse(
        [cx - r, cy - r, cx + r, cy + r],
        fill=hex_to_rgb(theme["circle"])
    )

    logo = get_supabase_logo(tid)
    if logo:
        is_international = tid not in MLB_TEAM_IDS
        logo_sz = d if is_international else int(d * 0.82)
        logo = logo.resize((logo_sz, logo_sz), Image.LANCZOS)

        # Build a d×d composite: logo centered on transparent background,
        # then clip to circle so nothing bleeds outside the circle edge.
        composite = Image.new("RGBA", (d, d), (0, 0, 0, 0))
        offset = (d - logo_sz) // 2
        composite.alpha_composite(logo, (offset, offset))

        circ_mask = Image.new("L", (d, d), 0)
        ImageDraw.Draw(circ_mask).ellipse((0, 0, d - 1, d - 1), fill=255)

        # Intersect logo alpha with circle mask (min of each pixel)
        comp_alpha = composite.split()[3]
        final_mask = ImageChops.darker(comp_alpha, circ_mask)
        composite.putalpha(final_mask)

        paste_c(canvas, composite, cx, cy)

    # Abbreviation badge below circle (optional — skipped in header)
    if show_badge:
        abbr_text = theme.get("abbr", "???")
        bx, by = cx - 30, cy + r + 5
        draw.rounded_rectangle(
            [bx, by, bx + 60, by + 24], radius=3, fill=(255, 255, 255)
        )
        draw.text(
            (cx, by + 12), abbr_text,
            font=mkfont(F_BLACK, 15), fill=(10, 10, 10), anchor="mm"
        )


def _draw_player_row(canvas, draw, y, col_x, col_w, player, side, div_x):
    """
    Draw one batting order row.  Content flows from center outward.
    The slot number bubble is drawn separately by the caller at center.

    Away (left col):  outer ← [name+pos]  [headshot]  ← center
    Home (right col): center →  [headshot]  [name+pos] → outer
    """
    mid_y = y + ROW_H // 2
    is_home = side == "home"
    CENTER_GAP = SLOT_R + 6       # clear past the centered slot bubble

    if player is None:
        if is_home:
            draw.text(
                (div_x + CENTER_GAP + 8, mid_y), "TBD",
                font=mkfont(F_BOLD, 20), fill=TEXT_DIM, anchor="lm"
            )
        else:
            draw.text(
                (div_x - CENTER_GAP - 8, mid_y), "TBD",
                font=mkfont(F_BOLD, 20), fill=TEXT_DIM, anchor="rm"
            )
        return

    # Headshot
    pid = player.get("id")
    hs = fetch_transparent_headshot(pid, (HEAD_SZ, HEAD_SZ)) if pid else None
    if hs is None:
        hs = fetch_generic_headshot((HEAD_SZ, HEAD_SZ))

    name = player.get("name", "Unknown")
    pos = player.get("pos", "")

    if is_home:
        # Home: center → [headshot] [name + pos] → right edge
        hs_cx = div_x + CENTER_GAP + HEAD_SZ // 2 + 4
        paste_c(canvas, hs, hs_cx, mid_y)
        text_left = hs_cx + HEAD_SZ // 2 + 8
        avail = col_x + col_w - text_left - 8
        name_font = fit_font(draw, name, F_BOLD, 20, avail)
        draw.text(
            (text_left, mid_y - 10), name,
            font=name_font, fill=TEXT_WHITE, anchor="la"
        )
        if pos:
            draw.text(
                (text_left, mid_y + 12), pos,
                font=mkfont(F_BOLD, 16), fill=TEXT_GRAY, anchor="la"
            )
    else:
        # Away: left edge ← [name + pos] [headshot] ← center
        hs_cx = div_x - CENTER_GAP - HEAD_SZ // 2 - 4
        paste_c(canvas, hs, hs_cx, mid_y)
        text_right = hs_cx - HEAD_SZ // 2 - 8
        avail = text_right - col_x - 8
        name_font = fit_font(draw, name, F_BOLD, 20, avail)
        draw.text(
            (text_right, mid_y - 10), name,
            font=name_font, fill=TEXT_WHITE, anchor="ra"
        )
        if pos:
            draw.text(
                (text_right, mid_y + 12), pos,
                font=mkfont(F_BOLD, 16), fill=TEXT_GRAY, anchor="ra"
            )


def _draw_sp_row(canvas, draw, y, col_x, col_w, pitcher, side, div_x):
    """Draw starting pitcher row. Content flows from center outward."""
    mid_y = y + SP_ROW_H // 2
    is_home = side == "home"
    SP_INSET = 10               # gap from center (no slot bubble here)

    if pitcher is None:
        pitcher = {"id": None, "name": "TBD"}

    pid = pitcher.get("id")
    hs = fetch_transparent_headshot(pid, (SP_HEAD_SZ, SP_HEAD_SZ)) if pid else None
    if hs is None:
        hs = fetch_generic_headshot((SP_HEAD_SZ, SP_HEAD_SZ))

    sp_label = "SP"
    name = pitcher.get("name", "TBD")
    name_color = TEXT_DIM if name == "TBD" else TEXT_WHITE

    if is_home:
        # Home: center → [headshot] [SP: Name]
        hs_cx = div_x + SP_INSET + SP_HEAD_SZ // 2 + 8
        paste_c(canvas, hs, hs_cx, mid_y)
        text_left = hs_cx + SP_HEAD_SZ // 2 + 10
        draw.text(
            (text_left, mid_y - 14), sp_label,
            font=mkfont(F_BLACK, 16), fill=ACCENT_BLUE, anchor="la"
        )
        name_font = fit_font(draw, name, F_BLACK, 24, col_x + col_w - text_left - 10)
        draw.text(
            (text_left, mid_y + 8), name,
            font=name_font, fill=name_color, anchor="la"
        )
    else:
        # Away: [Name :SP] [headshot] ← center
        hs_cx = div_x - SP_INSET - SP_HEAD_SZ // 2 - 8
        paste_c(canvas, hs, hs_cx, mid_y)
        text_right = hs_cx - SP_HEAD_SZ // 2 - 10
        draw.text(
            (text_right, mid_y - 14), sp_label,
            font=mkfont(F_BLACK, 16), fill=ACCENT_BLUE, anchor="ra"
        )
        name_font = fit_font(draw, name, F_BLACK, 24, text_right - col_x - 10)
        draw.text(
            (text_right, mid_y + 8), name,
            font=name_font, fill=name_color, anchor="ra"
        )


def generate_lineup_card(game_info: dict, output: str = None) -> Optional[str]:
    """
    Generate a lineup card PNG for one game.

    game_info dict:
        away_team_id, home_team_id: int
        away_name, home_name: str
        away_abbr, home_abbr: str
        time_str: str (e.g. "2:05 PM ET")
        away_lineup: [{"id": int, "name": str, "pos": str}, ...] (up to 9)
        home_lineup: [{"id": int, "name": str, "pos": str}, ...] (up to 9)
        away_pitcher, home_pitcher: {"id": int, "name": str} or None
        is_update: bool (optional)

    Returns: path to saved PNG, or None on failure.
    """
    if not output:
        away_a = game_info.get("away_abbr", "AWY")
        home_a = game_info.get("home_abbr", "HME")
        output = str(RUNTIME_DIR / f"lineup_{away_a}_{home_a}.png")

    away_lineup = game_info.get("away_lineup", [])
    home_lineup = game_info.get("home_lineup", [])
    num_rows = max(len(away_lineup), len(home_lineup), 9)

    # ── Canvas sizing ──
    HEADER_H = 200
    GAP = 12
    BODY_PAD_TOP = 8
    BODY_PAD_BOT = 10
    BODY_H = BODY_PAD_TOP + num_rows * ROW_H + 12 + SP_ROW_H + BODY_PAD_BOT
    FOOTER_H = 36
    H = PAD + HEADER_H + GAP + BODY_H + FOOTER_H + PAD

    canvas = Image.new("RGBA", (W, H), BG_COLOR)
    draw = ImageDraw.Draw(canvas)

    div_x = W // 2

    # ═══════════════════════════════════════════════════════════════
    #  HEADER CARD — logos + team names + time pill
    # ═══════════════════════════════════════════════════════════════
    header_y = PAD

    cl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(cl).rounded_rectangle(
        [PAD, header_y, W - PAD, header_y + HEADER_H],
        radius=CARD_RAD, fill=CARD_BG, outline=CARD_OUTLINE, width=3
    )
    canvas.alpha_composite(cl)
    draw = ImageDraw.Draw(canvas)

    away_tid = game_info.get("away_team_id", 0)
    home_tid = game_info.get("home_team_id", 0)
    away_name = game_info.get("away_name", "Away")
    home_name = game_info.get("home_name", "Home")
    time_str = game_info.get("time_str", "TBD")

    # ── Title (two-color, matching schedule style) ──
    is_update = game_info.get("is_update", False)
    f_title = mkfont(F_BLACK, 20)
    if is_update:
        word1, word2 = "LINEUP ", "UPDATE"
    else:
        word1, word2 = "STARTING ", "LINEUPS"
    w1 = tw(draw, word1, f_title)
    w2 = tw(draw, word2, f_title)
    title_x = (W - (w1 + w2)) // 2
    title_y = header_y + 14
    draw.text((title_x, title_y), word1, font=f_title, fill=TEXT_WHITE, anchor="lt")
    draw.text((title_x + w1, title_y), word2, font=f_title, fill=ACCENT_BLUE, anchor="lt")

    # ── Team logos centered in each half with VS between ──
    logo_cy = header_y + 40 + HDR_CIRC_R          # pushed down for title
    logo_spacing = 120                              # centered in each card half
    away_logo_cx = div_x - logo_spacing
    home_logo_cx = div_x + logo_spacing

    _draw_team_logo(canvas, draw, away_tid, away_logo_cx, logo_cy,
                    radius=HDR_CIRC_R, show_badge=False)
    _draw_team_logo(canvas, draw, home_tid, home_logo_cx, logo_cy,
                    radius=HDR_CIRC_R, show_badge=False)

    # "VS" text centered between logos
    draw.text(
        (div_x, logo_cy), "VS",
        font=mkfont(F_BLACK, 28), fill=TEXT_DIM, anchor="mm"
    )

    # ── Team names below logos ──
    names_y = logo_cy + HDR_CIRC_R + 18
    max_name_w = logo_spacing * 2 - 20                # keep gap between centered names
    away_name_font = fit_font(draw, away_name, F_BLACK, 22, max_name_w)
    home_name_font = fit_font(draw, home_name, F_BLACK, 22, max_name_w)
    draw.text(
        (away_logo_cx, names_y), away_name,
        font=away_name_font, fill=TEXT_WHITE, anchor="mm"
    )
    draw.text(
        (home_logo_cx, names_y), home_name,
        font=home_name_font, fill=TEXT_WHITE, anchor="mm"
    )

    # ── Time pill centered between team names ──
    time_font = mkfont(F_BLACK, 20)
    time_w = tw(draw, time_str, time_font) + 36
    pill_cy = names_y + 32
    pill_h = 28

    tl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(tl).rounded_rectangle(
        [div_x - time_w // 2, pill_cy - pill_h // 2,
         div_x + time_w // 2, pill_cy + pill_h // 2],
        radius=pill_h // 2, fill=ACCENT_BLUE
    )
    canvas.alpha_composite(tl)
    draw = ImageDraw.Draw(canvas)
    draw.text(
        (div_x, pill_cy), time_str,
        font=time_font, fill=TEXT_WHITE, anchor="mm"
    )

    # ═══════════════════════════════════════════════════════════════
    #  BODY CARD — batting order + starting pitchers
    # ═══════════════════════════════════════════════════════════════
    body_top = header_y + HEADER_H + GAP

    cl2 = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(cl2).rounded_rectangle(
        [PAD, body_top, W - PAD, body_top + BODY_H],
        radius=CARD_RAD, fill=CARD_BG, outline=CARD_OUTLINE, width=3
    )
    canvas.alpha_composite(cl2)
    draw = ImageDraw.Draw(canvas)

    # Column layout
    col_w = (W - PAD * 2) // 2
    away_col_x = PAD
    home_col_x = PAD + col_w

    # Thin vertical center divider (slot bubbles sit on top of it)
    draw.line(
        [(div_x, body_top + 6), (div_x, body_top + BODY_H - 10)],
        fill=(30, 58, 95, 120), width=2
    )

    # ── Batting order rows ──
    rows_start_y = body_top + BODY_PAD_TOP

    for i in range(num_rows):
        row_y = rows_start_y + i * ROW_H
        slot = i + 1
        mid_y = row_y + ROW_H // 2

        # Alternating row tint (full width, subtle)
        if slot % 2 == 0:
            tint = Image.new("RGBA", (W - PAD * 2 - 8, ROW_H), (255, 255, 255, 12))
            canvas.alpha_composite(tint, (PAD + 4, row_y))

        # ── Single centered slot number bubble ──
        draw.ellipse(
            [div_x - SLOT_R, mid_y - SLOT_R,
             div_x + SLOT_R, mid_y + SLOT_R],
            fill=ACCENT_BLUE
        )
        draw.text(
            (div_x, mid_y), str(slot),
            font=mkfont(F_BLACK, 18), fill=TEXT_WHITE, anchor="mm"
        )

        # Player content on each side (no slot drawing — it's above)
        away_p = away_lineup[i] if i < len(away_lineup) else None
        home_p = home_lineup[i] if i < len(home_lineup) else None
        _draw_player_row(canvas, draw, row_y, away_col_x, col_w,
                         away_p, "away", div_x)
        _draw_player_row(canvas, draw, row_y, home_col_x, col_w,
                         home_p, "home", div_x)

    # ── Starting pitchers ──
    sp_div_y = rows_start_y + num_rows * ROW_H + 4
    draw.line(
        [(PAD + 10, sp_div_y), (W - PAD - 10, sp_div_y)],
        fill=(30, 58, 95, 120), width=1
    )
    sp_y = sp_div_y + 8
    _draw_sp_row(canvas, draw, sp_y, away_col_x, col_w,
                 game_info.get("away_pitcher"), "away", div_x)
    _draw_sp_row(canvas, draw, sp_y, home_col_x, col_w,
                 game_info.get("home_pitcher"), "home", div_x)

    # ── Footer ──
    footer_y = body_top + BODY_H + 10
    f_footer = mkfont(F_BOLD, 14)
    now_str = dt.datetime.utcnow().strftime("Generated %b %d, %Y %H:%M UTC")
    draw.text((PAD + 10, footer_y), now_str, font=f_footer, fill=TEXT_DIM)
    draw.text(
        (W - PAD - 10, footer_y), "MLB Lineup Monitor \u2022 ABET",
        font=f_footer, fill=TEXT_DIM, anchor="ra"
    )

    # ── Save ──
    canvas.convert("RGB").save(output, quality=90, optimize=True)
    print(f"[LINEUP GFX] Saved {output} ({W}x{H})", flush=True)
    return output


def post_lineup_graphic(path: str, game_info: dict = None) -> bool:
    """Post lineup card image to Discord lineup channel."""
    import requests
    if not LINEUP_WEBHOOK or not os.path.exists(path):
        return False
    if not preflight_graphic_assets(game_info or {}, "lineup"):
        return False

    try:
        with open(path, "rb") as f:
            payload = {}
            if game_info:
                away = game_info.get("away_abbr", "AWY")
                home = game_info.get("home_abbr", "HME")
                time_str = game_info.get("time_str", "TBD")
                prefix = "\U0001f504" if game_info.get("is_update") else "\u26be"
                content = (
                    f"{prefix} **{game_info.get('away_name', away)} "
                    f"@ {game_info.get('home_name', home)}** \u2014 {time_str}"
                )
                payload["content"] = content

            r = requests.post(
                LINEUP_WEBHOOK,
                data=payload,
                files={"file": ("lineup_card.png", f, "image/png")},
                timeout=30,
            )
        if r.status_code in (200, 204):
            print(f"[LINEUP GFX] Discord OK ({r.status_code})", flush=True)
            try:
                from discord_post_logger import log_post, save_image
                label = ""
                if game_info:
                    label = f"{game_info.get('away_abbr','')}_at_{game_info.get('home_abbr','')}"
                img_url = save_image("lineups", path, label)
                log_post("lineup_monitor", "#starting-lineups", "graphic",
                         content=payload.get("content", ""),
                         has_image=True, image_name="lineup_card.png",
                         image_url=img_url)
            except Exception:
                pass
            return True
        print(f"[LINEUP GFX] Discord error {r.status_code}: {r.text[:200]}", flush=True)
        return False
    except Exception as e:
        print(f"[LINEUP GFX] Discord post failed: {e}", flush=True)
        return False


# ══════════════════════════════════════════════════════════════════
#  Standalone mode: fetch today's lineups and generate cards
# ══════════════════════════════════════════════════════════════════

def _fetch_and_generate(date_str: str = None):
    """Standalone: fetch schedule+lineups from MLB API and generate cards."""
    import urllib.request
    import ssl

    if not date_str:
        date_str = dt.datetime.now().strftime("%Y-%m-%d")

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    def _api_get(url):
        req = urllib.request.Request(url, headers={"User-Agent": "MLB-LineupGfx/1.0"})
        with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
            return json.loads(r.read().decode("utf-8"))

    print(f"[+] Fetching schedule for {date_str} ...")
    sched = _api_get(
        f"https://statsapi.mlb.com/api/v1/schedule?sportId=1&date={date_str}"
        f"&hydrate=team,probablePitcher,lineups"
    )

    if not sched or not sched.get("dates"):
        print("No games found.")
        return

    games_generated = 0
    for date_entry in sched["dates"]:
        for g in date_entry.get("games", []):
            pk = g.get("gamePk")
            teams = g.get("teams", {})

            away_team = teams.get("away", {}).get("team", {})
            home_team = teams.get("home", {}).get("team", {})

            # Parse lineups from hydration
            lineups_raw = g.get("lineups", {})
            away_order = _parse_batting_order(lineups_raw.get("awayPlayers", []))
            home_order = _parse_batting_order(lineups_raw.get("homePlayers", []))

            # If no lineups from hydration, try live feed
            if not away_order and not home_order:
                try:
                    feed = _api_get(
                        f"https://statsapi.mlb.com/api/v1.1/game/{pk}/feed/live"
                    )
                    if feed:
                        boxscore = feed.get("liveData", {}).get("boxscore", {})
                        for side in ("away", "home"):
                            team_box = boxscore.get("teams", {}).get(side, {})
                            batting = team_box.get("battingOrder", [])
                            players_data = team_box.get("players", {})
                            parsed = []
                            for pid in batting:
                                p = players_data.get(f"ID{pid}", {})
                                parsed.append({
                                    "id": pid,
                                    "name": p.get("person", {}).get(
                                        "fullName", "Unknown"
                                    ),
                                    "pos": p.get("position", {}).get(
                                        "abbreviation", ""
                                    ),
                                })
                            if side == "away":
                                away_order = parsed[:9]
                            else:
                                home_order = parsed[:9]
                except Exception as e:
                    print(f"  [WARN] Live feed failed for {pk}: {e}")

            if not away_order and not home_order:
                continue  # Skip games with no lineup data

            # Parse game time
            try:
                utc = dt.datetime.fromisoformat(
                    g.get("gameDate", "").replace("Z", "+00:00")
                )
                et = utc - dt.timedelta(hours=4)
                time_str = et.strftime("%I:%M %p").lstrip("0") + " ET"
            except Exception:
                time_str = "TBD"

            # Probable pitchers
            away_pp = teams.get("away", {}).get("probablePitcher", {})
            home_pp = teams.get("home", {}).get("probablePitcher", {})

            game_info = {
                "away_team_id": away_team.get("id", 0),
                "home_team_id": home_team.get("id", 0),
                "away_name": away_team.get("name", "Away"),
                "home_name": home_team.get("name", "Home"),
                "away_abbr": away_team.get("abbreviation", "AWY"),
                "home_abbr": home_team.get("abbreviation", "HME"),
                "time_str": time_str,
                "away_lineup": away_order,
                "home_lineup": home_order,
                "away_pitcher": {
                    "id": away_pp.get("id"),
                    "name": away_pp.get("fullName", "TBD"),
                } if away_pp else None,
                "home_pitcher": {
                    "id": home_pp.get("id"),
                    "name": home_pp.get("fullName", "TBD"),
                } if home_pp else None,
            }

            away_a = game_info["away_abbr"]
            home_a = game_info["home_abbr"]
            print(f"\n  [{away_a} @ {home_a}] {time_str}")
            print(f"    Away lineup: {len(away_order)} players")
            print(f"    Home lineup: {len(home_order)} players")

            out_path = f"lineup_{away_a}_{home_a}.png"
            result = generate_lineup_card(game_info, output=out_path)
            if result:
                games_generated += 1

    print(f"\n[DONE] Generated {games_generated} lineup card(s)")


def _parse_batting_order(players: list) -> list:
    """Parse batting order from schedule hydration lineups data."""
    order = []
    for p in players:
        bat_pos = p.get("battingOrder")
        if bat_pos and str(bat_pos)[-2:] == "00":
            pid = p.get("person", {}).get("id")
            name = p.get("person", {}).get("fullName", "Unknown")
            pos = (
                p.get("allPositions", [{}])[0].get("abbreviation", "")
                if p.get("allPositions") else ""
            )
            order.append({
                "id": pid,
                "name": name,
                "pos": pos,
                "order": int(str(bat_pos)[:-2]),
            })
    order.sort(key=lambda x: x["order"])
    return order[:9]


if __name__ == "__main__":
    date_arg = sys.argv[1] if len(sys.argv) > 1 else None
    _fetch_and_generate(date_str=date_arg)
