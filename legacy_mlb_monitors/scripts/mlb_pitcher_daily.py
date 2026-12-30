"""
MLB Probable Pitcher Card Graphic Generator
Generates per-game probable pitcher images matching the lineup/umpire card dark theme.
Called from mlb_pitcher_monitor_v003.py when pitchers are announced.

Layout:
  +-------------------------------------+
  |    PROBABLE  PITCHERS               |  Header card
  |  [Away Logo]   VS   [Home Logo]     |
  |   Away Name          Home Name      |
  |       [ Sat Mar 8 • 2:05 PM ET ]    |
  +-------------------------------------+
  +-------------------------------------+
  |  [Headshot]  Name      Name [Head]  |  Pitcher card
  |             #21 RHP   LHP #34       |  (away left, home right)
  |            W-L  ERA   ERA  W-L      |
  +-------------------------------------+
    Generated Mar 08, 2026 14:30 UTC  ABET
"""

import os
import sys
import datetime as dt
from pathlib import Path
from typing import Optional

# Reuse all utilities from the schedule infographic
sys.path.insert(0, str(Path(__file__).parent))
from mlb_daily import (
    get_supabase_logo, fetch_transparent_headshot, fetch_generic_headshot,
    paste_c, mkfont, tw, fit_font, hex_to_rgb, format_game_time_et,
    TEAM_THEMES, MLB_TEAM_IDS, ESPN_ABBR,
    F_BLACK, F_BOLD, SESSION,
    preflight_graphic_assets,
)
from PIL import Image, ImageDraw

# ── Config ──
BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
RUNTIME_DIR = BASE_DIR / "data" / "runtime" / "mlb"
RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

PITCHER_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_MLB_PROBABLE_PITCHERS", "")

# ── Layout constants (matching lineup/umpire card style) ──
W = 600
PAD = 20
CARD_RAD = 20
BG_COLOR = (2, 6, 23, 255)
CARD_BG = (13, 24, 41, 215)
CARD_OUTLINE = (30, 58, 95, 170)
ACCENT_BLUE = (37, 99, 235)
TEXT_WHITE = (255, 255, 255)
TEXT_GRAY = (148, 163, 184)
TEXT_DIM = (100, 116, 139)
ACCENT_GOLD = (255, 215, 0)

HDR_CIRC_R = 40
PITCHER_HEAD_SZ = 120  # Large headshot for pitchers

# Team name to ID map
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


def _draw_team_logo(canvas, draw, tid, cx, cy):
    """Draw team circle with logo (header size)."""
    r = HDR_CIRC_R
    d = r * 2
    theme = TEAM_THEMES.get(tid, {"circle": "#1e293b", "abbr": "???"})

    draw.ellipse(
        [cx - r, cy - r, cx + r, cy + r],
        fill=hex_to_rgb(theme["circle"])
    )

    logo = get_supabase_logo(tid)
    if logo:
        is_international = tid not in MLB_TEAM_IDS
        logo_sz = d if is_international else int(d * 0.82)
        logo = logo.resize((logo_sz, logo_sz), Image.LANCZOS)

        if is_international:
            circ_mask = Image.new("L", (d, d), 0)
            ImageDraw.Draw(circ_mask).ellipse((0, 0, d - 1, d - 1), fill=255)
            if logo.mode == "RGBA":
                logo_alpha = logo.split()[3]
                final_mask = Image.composite(
                    logo_alpha, Image.new("L", (d, d), 0), circ_mask
                )
                logo.putalpha(final_mask)
            else:
                logo.putalpha(circ_mask)
        paste_c(canvas, logo, cx, cy)


def generate_pitcher_card(game_info: dict, output: str = None) -> Optional[str]:
    """
    Generate a probable pitcher card PNG for one game.

    game_info dict:
        away_team_id, home_team_id: int (optional, resolved from name/abbr)
        away_name, home_name: str
        away_abbr, home_abbr: str
        time_str: str (e.g. "Sat Mar 8 • 2:05 PM ET")
        pitchers: {
            "away": {"id": int, "name": str} or None,
            "home": {"id": int, "name": str} or None,
        }

    Returns: path to saved PNG, or None on failure.
    """
    if not output:
        away_a = game_info.get("away_abbr", "AWY")
        home_a = game_info.get("home_abbr", "HME")
        output = str(RUNTIME_DIR / f"pitcher_{away_a}_{home_a}.png")

    pitchers = game_info.get("pitchers", {})
    away_p = pitchers.get("away") or {"id": None, "name": "TBD"}
    home_p = pitchers.get("home") or {"id": None, "name": "TBD"}

    # ── Canvas sizing ──
    HEADER_H = 200
    GAP = 12
    BODY_H = 180       # pitcher matchup section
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

    if not away_tid:
        away_tid = _get_team_id(
            game_info.get("away_name", ""),
            game_info.get("away_abbr", "")
        )
    if not home_tid:
        home_tid = _get_team_id(
            game_info.get("home_name", ""),
            game_info.get("home_abbr", "")
        )

    away_name = game_info.get("away_name", "Away")
    home_name = game_info.get("home_name", "Home")
    time_str = game_info.get("time_str", "TBD")

    # ── Title ──
    f_title = mkfont(F_BLACK, 20)
    word1, word2 = "PROBABLE ", "PITCHERS"
    w1 = tw(draw, word1, f_title)
    w2 = tw(draw, word2, f_title)
    title_x = (W - (w1 + w2)) // 2
    title_y = header_y + 14
    draw.text((title_x, title_y), word1, font=f_title, fill=TEXT_WHITE, anchor="lt")
    draw.text((title_x + w1, title_y), word2, font=f_title, fill=ACCENT_BLUE, anchor="lt")

    # ── Team logos ──
    logo_cy = header_y + 40 + HDR_CIRC_R
    logo_spacing = 120
    away_logo_cx = div_x - logo_spacing
    home_logo_cx = div_x + logo_spacing

    _draw_team_logo(canvas, draw, away_tid, away_logo_cx, logo_cy)
    _draw_team_logo(canvas, draw, home_tid, home_logo_cx, logo_cy)

    draw.text(
        (div_x, logo_cy), "VS",
        font=mkfont(F_BLACK, 28), fill=TEXT_DIM, anchor="mm"
    )

    # ── Team names ──
    names_y = logo_cy + HDR_CIRC_R + 18
    max_name_w = logo_spacing * 2 - 20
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

    # ── Time pill ──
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
    #  BODY CARD — pitcher matchup (headshots + names)
    # ═══════════════════════════════════════════════════════════════
    body_top = header_y + HEADER_H + GAP

    cl2 = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(cl2).rounded_rectangle(
        [PAD, body_top, W - PAD, body_top + BODY_H],
        radius=CARD_RAD, fill=CARD_BG, outline=CARD_OUTLINE, width=3
    )
    canvas.alpha_composite(cl2)
    draw = ImageDraw.Draw(canvas)

    body_mid_y = body_top + BODY_H // 2

    # ── "VS" divider in center ──
    draw.text(
        (div_x, body_mid_y - 8), "VS",
        font=mkfont(F_BLACK, 24), fill=TEXT_DIM, anchor="mm"
    )

    # Thin vertical divider
    draw.line(
        [(div_x, body_top + 10), (div_x, body_top + BODY_H - 10)],
        fill=(30, 58, 95, 80), width=1
    )

    # ── Away pitcher (left side) ──
    _draw_pitcher_side(canvas, draw, away_p, "away", body_top, BODY_H, div_x)

    # ── Home pitcher (right side) ──
    _draw_pitcher_side(canvas, draw, home_p, "home", body_top, BODY_H, div_x)

    # ── Footer ──
    footer_y = body_top + BODY_H + 10
    f_footer = mkfont(F_BOLD, 14)
    now_str = dt.datetime.now(dt.timezone.utc).strftime("Generated %b %d, %Y %H:%M UTC")
    draw.text((PAD + 10, footer_y), now_str, font=f_footer, fill=TEXT_DIM)
    draw.text(
        (W - PAD - 10, footer_y), "MLB Pitcher Monitor \u2022 ABET",
        font=f_footer, fill=TEXT_DIM, anchor="ra"
    )

    # ── Save ──
    canvas.convert("RGB").save(output, quality=90, optimize=True)
    print(f"[PITCHER GFX] Saved {output} ({W}x{H})", flush=True)
    return output


def _draw_pitcher_side(canvas, draw, pitcher, side, body_top, body_h, div_x):
    """Draw one pitcher on the left (away) or right (home) side of the body."""
    is_home = side == "home"
    body_mid_y = body_top + body_h // 2

    pid = pitcher.get("id")
    name = pitcher.get("name", "TBD")
    is_tbd = name == "TBD" or not pid

    # Headshot
    hs = fetch_transparent_headshot(pid, (PITCHER_HEAD_SZ, PITCHER_HEAD_SZ)) if pid else None
    if hs is None:
        hs = fetch_generic_headshot((PITCHER_HEAD_SZ, PITCHER_HEAD_SZ))

    if is_home:
        # Home: right side — headshot near center, name to the right
        hs_cx = div_x + 60
        name_x = hs_cx + PITCHER_HEAD_SZ // 2 + 12
        name_anchor = "lm"
        avail_w = W - PAD - 10 - name_x
    else:
        # Away: left side — headshot near center, name to the left
        hs_cx = div_x - 60
        name_x = hs_cx - PITCHER_HEAD_SZ // 2 - 12
        name_anchor = "rm"
        avail_w = name_x - PAD - 10

    if hs:
        paste_c(canvas, hs, hs_cx, body_mid_y)

    # Pitcher name (split first/last for two-line layout)
    name_color = TEXT_DIM if is_tbd else TEXT_WHITE
    parts = name.split() if not is_tbd else ["TBD"]

    if len(parts) >= 2:
        first_name = parts[0]
        last_name = " ".join(parts[1:])

        first_font = fit_font(draw, first_name, F_BOLD, 18, avail_w)
        last_font = fit_font(draw, last_name, F_BLACK, 24, avail_w)

        draw.text(
            (name_x, body_mid_y - 16), first_name,
            font=first_font, fill=TEXT_GRAY, anchor=name_anchor
        )
        draw.text(
            (name_x, body_mid_y + 10), last_name,
            font=last_font, fill=name_color, anchor=name_anchor
        )
    else:
        single_font = fit_font(draw, name, F_BLACK, 28, avail_w)
        draw.text(
            (name_x, body_mid_y), name,
            font=single_font, fill=name_color, anchor=name_anchor
        )

    # "SP" label above headshot
    sp_y = body_top + 14
    if is_home:
        sp_x = hs_cx
    else:
        sp_x = hs_cx
    sp_font = mkfont(F_BLACK, 14)

    # SP pill
    sp_w = 36
    sp_h = 22
    sp_layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(sp_layer).rounded_rectangle(
        [sp_x - sp_w // 2, sp_y - sp_h // 2,
         sp_x + sp_w // 2, sp_y + sp_h // 2],
        radius=sp_h // 2, fill=ACCENT_BLUE
    )
    canvas.alpha_composite(sp_layer)
    draw = ImageDraw.Draw(canvas)
    draw.text(
        (sp_x, sp_y), "SP",
        font=sp_font, fill=TEXT_WHITE, anchor="mm"
    )


def generate_daily_pitcher_summary(games: list, date_str: str, output: str = None) -> Optional[str]:
    """
    Generate a full-day probable pitcher summary graphic showing ALL matchups.

    games: list of dicts, each with:
        away_name, home_name, away_abbr, home_abbr,
        away_team_id, home_team_id,
        game_time (ISO string or display string),
        pitchers: {"away": {"id": int, "name": str}, "home": {"id": int, "name": str}}

    Returns: path to saved PNG, or None on failure.
    """
    if not output:
        output = str(RUNTIME_DIR / f"pitcher_summary_{date_str}.png")

    if not games:
        return None

    # ── Layout ──
    ROW_H = 100
    HEADER_H = 90
    FOOTER_H = 36
    SEPARATOR_H = 2
    num_games = len(games)
    H = PAD + HEADER_H + (ROW_H + SEPARATOR_H) * num_games + FOOTER_H + PAD

    canvas = Image.new("RGBA", (W, H), BG_COLOR)
    draw = ImageDraw.Draw(canvas)

    # ── Header ──
    header_y = PAD
    cl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(cl).rounded_rectangle(
        [PAD, header_y, W - PAD, header_y + HEADER_H],
        radius=CARD_RAD, fill=CARD_BG, outline=CARD_OUTLINE, width=3
    )
    canvas.alpha_composite(cl)
    draw = ImageDraw.Draw(canvas)

    f_title = mkfont(F_BLACK, 24)
    f_date = mkfont(F_BOLD, 18)

    # Title: "PROBABLE PITCHERS"
    word1, word2 = "PROBABLE ", "PITCHERS"
    w1 = tw(draw, word1, f_title)
    w2 = tw(draw, word2, f_title)
    title_x = (W - (w1 + w2)) // 2
    draw.text((title_x, header_y + 16), word1, font=f_title, fill=TEXT_WHITE, anchor="lt")
    draw.text((title_x + w1, header_y + 16), word2, font=f_title, fill=ACCENT_BLUE, anchor="lt")

    # Date subtitle
    try:
        from datetime import datetime as _dt
        formatted_date = _dt.strptime(date_str, "%Y-%m-%d").strftime("%A, %B %d, %Y")
    except Exception:
        formatted_date = date_str
    draw.text((W // 2, header_y + 56), formatted_date, font=f_date, fill=TEXT_GRAY, anchor="mm")

    # Game count
    count_font = mkfont(F_BOLD, 14)
    draw.text((W - PAD - 10, header_y + 16), f"{num_games} GAMES", font=count_font, fill=TEXT_DIM, anchor="ra")

    # ── Game rows ──
    cur_y = header_y + HEADER_H + 8

    for game in games:
        # Row background card
        cl_row = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        ImageDraw.Draw(cl_row).rounded_rectangle(
            [PAD, cur_y, W - PAD, cur_y + ROW_H],
            radius=12, fill=CARD_BG, outline=CARD_OUTLINE, width=2
        )
        canvas.alpha_composite(cl_row)
        draw = ImageDraw.Draw(canvas)

        mid_y = cur_y + ROW_H // 2
        div_x = W // 2

        away_tid = game.get("away_team_id", _get_team_id(game.get("away_name", ""), game.get("away_abbr", "")))
        home_tid = game.get("home_team_id", _get_team_id(game.get("home_name", ""), game.get("home_abbr", "")))

        pitchers = game.get("pitchers", {})
        away_p = pitchers.get("away") or {"id": None, "name": "TBD"}
        home_p = pitchers.get("home") or {"id": None, "name": "TBD"}

        # Headshots (smaller for summary: 60px)
        hs_size = 60
        away_hs = fetch_transparent_headshot(away_p.get("id"), (hs_size, hs_size)) if away_p.get("id") else None
        home_hs = fetch_transparent_headshot(home_p.get("id"), (hs_size, hs_size)) if home_p.get("id") else None
        if away_hs is None:
            away_hs = fetch_generic_headshot((hs_size, hs_size))
        if home_hs is None:
            home_hs = fetch_generic_headshot((hs_size, hs_size))

        # Away side: headshot + team abbr + pitcher name
        away_hs_x = PAD + 20 + hs_size // 2
        if away_hs:
            paste_c(canvas, away_hs, away_hs_x, mid_y)

        away_abbr = game.get("away_abbr", TEAM_THEMES.get(away_tid, {}).get("abbr", "AWY"))
        home_abbr = game.get("home_abbr", TEAM_THEMES.get(home_tid, {}).get("abbr", "HME"))

        f_abbr = mkfont(F_BLACK, 16)
        f_name = mkfont(F_BOLD, 14)

        text_x_away = away_hs_x + hs_size // 2 + 10
        draw.text((text_x_away, mid_y - 12), away_abbr, font=f_abbr, fill=TEXT_WHITE, anchor="lm")
        away_p_name = away_p.get("name", "TBD")
        name_color = TEXT_DIM if away_p_name == "TBD" else TEXT_GRAY
        draw.text((text_x_away, mid_y + 12), away_p_name, font=f_name, fill=name_color, anchor="lm")

        # "VS" center
        vs_font = mkfont(F_BLACK, 14)
        draw.text((div_x, mid_y), "@", font=vs_font, fill=TEXT_DIM, anchor="mm")

        # Home side: pitcher name + team abbr + headshot
        home_hs_x = W - PAD - 20 - hs_size // 2
        if home_hs:
            paste_c(canvas, home_hs, home_hs_x, mid_y)

        text_x_home = home_hs_x - hs_size // 2 - 10
        draw.text((text_x_home, mid_y - 12), home_abbr, font=f_abbr, fill=TEXT_WHITE, anchor="rm")
        home_p_name = home_p.get("name", "TBD")
        name_color = TEXT_DIM if home_p_name == "TBD" else TEXT_GRAY
        draw.text((text_x_home, mid_y + 12), home_p_name, font=f_name, fill=name_color, anchor="rm")

        # Game time (right of center, below @)
        game_time = game.get("game_time") or game.get("time_str", "TBD")
        if game_time != "TBD" and "ET" not in str(game_time):
            game_time = format_game_time_et(game_time)
        time_font = mkfont(F_BOLD, 12)
        draw.text((div_x, mid_y + 22), str(game_time), font=time_font, fill=ACCENT_BLUE, anchor="mm")

        cur_y += ROW_H + SEPARATOR_H

    # ── Footer ──
    footer_y = cur_y + 10
    f_footer = mkfont(F_BOLD, 14)
    now_str = dt.datetime.now(dt.timezone.utc).strftime("Generated %b %d, %Y %H:%M UTC")
    draw.text((PAD + 10, footer_y), now_str, font=f_footer, fill=TEXT_DIM)
    draw.text(
        (W - PAD - 10, footer_y), "MLB Pitcher Monitor \u2022 ABET",
        font=f_footer, fill=TEXT_DIM, anchor="ra"
    )

    # ── Save ──
    canvas.convert("RGB").save(output, quality=90, optimize=True)
    print(f"[PITCHER SUMMARY] Saved {output} ({W}x{H}, {num_games} games)", flush=True)
    return output


def post_pitcher_graphic(path: str, game_info: dict = None) -> bool:
    """Post pitcher card image to Discord pitcher channel."""
    import requests
    if not PITCHER_WEBHOOK or not os.path.exists(path):
        return False
    if not preflight_graphic_assets(game_info or {}, "pitcher"):
        return False

    try:
        with open(path, "rb") as f:
            payload = {}
            if game_info:
                away = game_info.get("away_abbr", "AWY")
                home = game_info.get("home_abbr", "HME")
                time_str = game_info.get("time_str", "TBD")
                pitchers = game_info.get("pitchers", {})
                away_p = pitchers.get("away", {})
                home_p = pitchers.get("home", {})
                away_name = away_p.get("name", "TBD") if away_p else "TBD"
                home_name = home_p.get("name", "TBD") if home_p else "TBD"
                content = (
                    f"\u26be **{game_info.get('away_name', away)} "
                    f"@ {game_info.get('home_name', home)}** \u2014 {time_str}\n"
                    f"\U0001f3af {away_name} vs {home_name}"
                )
                payload["content"] = content

            r = requests.post(
                PITCHER_WEBHOOK,
                data=payload,
                files={"file": ("pitcher_matchup.png", f, "image/png")},
                timeout=30,
                headers={"User-Agent": "Mozilla/5.0 (compatible; ABETMonitor/1.0)"},
            )
            ok = r.status_code in (200, 204)
            print(f"[PITCHER GFX] Discord {'OK' if ok else r.status_code}: {path}", flush=True)
            if ok:
                try:
                    from discord_post_logger import log_post, save_image
                    label = ""
                    if game_info:
                        label = f"{game_info.get('away_abbr','')}_at_{game_info.get('home_abbr','')}"
                    img_url = save_image("pitchers", path, label)
                    log_post("pitcher_monitor", "#probable-pitchers", "graphic",
                             content=payload.get("content", ""),
                             has_image=True, image_name="pitcher_matchup.png",
                             image_url=img_url)
                except Exception:
                    pass
            return ok
    except Exception as e:
        print(f"[PITCHER GFX] Post failed: {e}", flush=True)
        return False
