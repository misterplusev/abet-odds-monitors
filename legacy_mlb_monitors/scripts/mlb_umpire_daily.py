"""
MLB Umpire Crew Card Graphic Generator
Generates per-game umpire assignment images matching the lineup card's dark theme.
Called from mlb_umpire_monitor_v003.py when crews are announced.

Layout:
  +-------------------------------------+
  |      UMPIRE  ASSIGNMENTS            |  Header card
  |  [Away Logo]   VS   [Home Logo]     |
  |   Away Name          Home Name      |
  |       [ Sat Mar 8 * 2:05 PM ET ]    |
  +-------------------------------------+
  +-------------------------------------+
  |  HP   Home Plate    Angel Hernandez |  Crew card
  |  1B   First Base    John Smith      |  (4 positions)
  |  2B   Second Base   Jane Doe        |
  |  3B   Third Base    Mike Johnson    |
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
    get_supabase_logo, paste_c, mkfont, tw, fit_font, hex_to_rgb,
    TEAM_THEMES, MLB_TEAM_IDS, ESPN_ABBR,
    F_BLACK, F_BOLD, SESSION,
    preflight_graphic_assets,
)
from PIL import Image, ImageDraw, ImageChops

# UmpScorecards home-plate performance data. Guarded so a missing or broken
# module degrades to the pre-existing card instead of taking the monitor down.
_HAS_SCORECARD = False
try:
    sys.path.insert(0, str(Path(__file__).parent))
    import umpire_scorecard_v1
    _HAS_SCORECARD = True
except Exception as _exc:                                  # pragma: no cover
    print(f"[UMPIRE GFX] umpire_scorecard_v1 unavailable: {_exc} — "
          f"cards render without scorecard data", flush=True)

# ── Config ──
BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
RUNTIME_DIR = BASE_DIR / "data" / "runtime" / "mlb"
RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

UMPIRE_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_MLB_UMPIRES", "")

# ── Layout constants (matching lineup card style) ──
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
ROW_H = 68

# Umpire position config
UMPIRE_POSITIONS = [
    ("HP", "Home Plate"),
    ("1B", "First Base"),
    ("2B", "Second Base"),
    ("3B", "Third Base"),
]

# Position badge colors
POS_COLORS = {
    "HP": (220, 38, 38),     # Red for home plate
    "1B": (37, 99, 235),     # Blue
    "2B": (22, 163, 74),     # Green
    "3B": (168, 85, 247),    # Purple
}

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
    """Draw team circle with logo (header size, no badge)."""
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


def generate_umpire_card(game_info: dict, output: str = None) -> Optional[str]:
    """
    Generate an umpire crew card PNG for one game.

    game_info dict:
        away_team_id, home_team_id: int
        away_name, home_name: str
        away_abbr, home_abbr: str
        time_str: str (e.g. "Sat Mar 8 * 2:05 PM ET")
        crew: dict with keys HP, 1B, 2B, 3B -> umpire names (or "TBD")

    Returns: path to saved PNG, or None on failure.

    LAYOUT IS LANDSCAPE BY DESIGN. The earlier portrait card was 600x752
    (aspect 0.80). Discord clamps an inline image to roughly 350px tall, so a
    portrait card was scaled to 279x350 and every label rendered at 47% of its
    designed size — legible in the file, unreadable in the channel, and it read
    as "cut off". A landscape card is clamped on WIDTH instead, so far less is
    lost, and the home-plate scorecard sits BESIDE the crew rather than stacked
    underneath where the clipping was worst.
    """
    if not output:
        away_a = game_info.get("away_abbr", "AWY")
        home_a = game_info.get("home_abbr", "HME")
        output = str(RUNTIME_DIR / f"umpire_{away_a}_{home_a}.png")

    crew = game_info.get("crew", {})

    # ── Home-plate umpire scorecard (UmpScorecards) ──
    # Strictly additive: None whenever the umpire is TBD, the name does not
    # match, or the service is unreachable — and then the card is a clean
    # crew-only layout, never a card with an empty hole in it.
    score = None
    if _HAS_SCORECARD:
        try:
            score = umpire_scorecard_v1.lookup(crew.get("HP", ""))
        except Exception as exc:            # belt and braces; lookup never raises
            print(f"[UMPIRE GFX] scorecard lookup failed: {exc}", flush=True)
            score = None

    # ── Canvas sizing (local; module W stays 600 for the consolidated card) ──
    CW = 1000
    CPAD = 24
    HEADER_H = 190
    GAP = 14
    CREW_ROW_H = 62
    # +46 not +26: the scorecard panel stacks label / name / sample / headline /
    # gauge / two metrics / vs-expected / attribution. At +26 the last items
    # collided. Crew rows are centred in the taller panel so both sides balance.
    PANEL_H = 4 * CREW_ROW_H + 46
    FOOTER_H = 38
    H = CPAD + HEADER_H + GAP + PANEL_H + FOOTER_H + CPAD

    canvas = Image.new("RGBA", (CW, H), BG_COLOR)
    draw = ImageDraw.Draw(canvas)
    mid_x = CW // 2

    # ═══════════════════════════════════════════════════════════════
    #  HEADER — logos, matchup, first pitch
    # ═══════════════════════════════════════════════════════════════
    header_y = CPAD
    cl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(cl).rounded_rectangle(
        [CPAD, header_y, CW - CPAD, header_y + HEADER_H],
        radius=CARD_RAD, fill=CARD_BG, outline=CARD_OUTLINE, width=3
    )
    canvas.alpha_composite(cl)
    draw = ImageDraw.Draw(canvas)

    away_tid = game_info.get("away_team_id", 0)
    home_tid = game_info.get("home_team_id", 0)
    if not away_tid:
        away_tid = _get_team_id(game_info.get("away_name", ""),
                                game_info.get("away_abbr", ""))
    if not home_tid:
        home_tid = _get_team_id(game_info.get("home_name", ""),
                                game_info.get("home_abbr", ""))

    away_name = game_info.get("away_name", "Away")
    home_name = game_info.get("home_name", "Home")
    time_str = game_info.get("time_str", "TBD")

    # Title, two-tone, top-centre
    f_title = mkfont(F_BLACK, 21)
    w1_txt, w2_txt = "UMPIRE ", "ASSIGNMENTS"
    w1 = tw(draw, w1_txt, f_title)
    w2 = tw(draw, w2_txt, f_title)
    t_x = (CW - (w1 + w2)) // 2
    t_y = header_y + 16
    draw.text((t_x, t_y), w1_txt, font=f_title, fill=TEXT_WHITE, anchor="lt")
    draw.text((t_x + w1, t_y), w2_txt, font=f_title, fill=ACCENT_BLUE, anchor="lt")

    # Logos left/right, VS between, wide apart so the card fills its width
    logo_cy = header_y + 100
    away_cx = CPAD + 140
    home_cx = CW - CPAD - 140
    _draw_team_logo(canvas, draw, away_tid, away_cx, logo_cy)
    _draw_team_logo(canvas, draw, home_tid, home_cx, logo_cy)
    draw.text((mid_x, logo_cy - 12), "VS",
              font=mkfont(F_BLACK, 30), fill=TEXT_DIM, anchor="mm")

    # Time pill under the VS
    time_font = mkfont(F_BLACK, 19)
    pill_w = tw(draw, time_str, time_font) + 34
    pill_cy = logo_cy + 34
    pill_h = 28
    tl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(tl).rounded_rectangle(
        [mid_x - pill_w // 2, pill_cy - pill_h // 2,
         mid_x + pill_w // 2, pill_cy + pill_h // 2],
        radius=pill_h // 2, fill=ACCENT_BLUE
    )
    canvas.alpha_composite(tl)
    draw = ImageDraw.Draw(canvas)
    draw.text((mid_x, pill_cy), time_str, font=time_font,
              fill=TEXT_WHITE, anchor="mm")

    # Team names beneath each logo
    names_y = logo_cy + HDR_CIRC_R + 22
    max_name_w = 250
    draw.text((away_cx, names_y), away_name,
              font=fit_font(draw, away_name, F_BLACK, 23, max_name_w),
              fill=TEXT_WHITE, anchor="mm")
    draw.text((home_cx, names_y), home_name,
              font=fit_font(draw, home_name, F_BLACK, 23, max_name_w),
              fill=TEXT_WHITE, anchor="mm")

    # ═══════════════════════════════════════════════════════════════
    #  PANELS — crew on the left, home-plate scorecard on the right
    # ═══════════════════════════════════════════════════════════════
    panel_top = header_y + HEADER_H + GAP
    panel_bot = panel_top + PANEL_H

    if score:
        crew_l, crew_r = CPAD, CPAD + 566
        sc_l, sc_r = crew_r + 16, CW - CPAD
    else:
        crew_l, crew_r = CPAD, CW - CPAD
        sc_l = sc_r = None

    # ── Crew panel ──
    cl2 = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(cl2).rounded_rectangle(
        [crew_l, panel_top, crew_r, panel_bot],
        radius=CARD_RAD, fill=CARD_BG, outline=CARD_OUTLINE, width=3
    )
    canvas.alpha_composite(cl2)
    draw = ImageDraw.Draw(canvas)

    crew_rows_top = panel_top + (PANEL_H - 4 * CREW_ROW_H) // 2
    for i, (pos_key, pos_label) in enumerate(UMPIRE_POSITIONS):
        row_y = crew_rows_top + i * CREW_ROW_H
        row_mid = row_y + CREW_ROW_H // 2

        if i % 2 == 1:
            tint = Image.new("RGBA", (crew_r - crew_l - 8, CREW_ROW_H),
                             (255, 255, 255, 12))
            canvas.alpha_composite(tint, (crew_l + 4, row_y))

        badge_color = POS_COLORS.get(pos_key, ACCENT_BLUE)
        badge_w, badge_h = 54, 30
        badge_x = crew_l + 42
        bl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        ImageDraw.Draw(bl).rounded_rectangle(
            [badge_x - badge_w // 2, row_mid - badge_h // 2,
             badge_x + badge_w // 2, row_mid + badge_h // 2],
            radius=badge_h // 2, fill=badge_color
        )
        canvas.alpha_composite(bl)
        draw = ImageDraw.Draw(canvas)
        draw.text((badge_x, row_mid), pos_key, font=mkfont(F_BLACK, 18),
                  fill=TEXT_WHITE, anchor="mm")
        draw.text((badge_x + badge_w // 2 + 18, row_mid), pos_label,
                  font=mkfont(F_BOLD, 16), fill=TEXT_GRAY, anchor="lm")

        ump_name = crew.get(pos_key, "TBD")
        draw.text((crew_r - 22, row_mid), ump_name,
                  font=mkfont(F_BLACK, 21),
                  fill=TEXT_WHITE if ump_name != "TBD" else TEXT_DIM,
                  anchor="rm")

        if i < 3:
            sep = row_y + CREW_ROW_H
            draw.line([(crew_l + 22, sep), (crew_r - 22, sep)],
                      fill=(30, 58, 95, 100), width=1)

    # ── Scorecard panel ──
    if score:
        cl3 = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        ImageDraw.Draw(cl3).rounded_rectangle(
            [sc_l, panel_top, sc_r, panel_bot],
            radius=CARD_RAD, fill=CARD_BG, outline=CARD_OUTLINE, width=3
        )
        canvas.alpha_composite(cl3)
        draw = ImageDraw.Draw(canvas)

        sc_mid = (sc_l + sc_r) // 2
        sc_w = sc_r - sc_l

        draw.text((sc_mid, panel_top + 16), "HOME PLATE UMPIRE",
                  font=mkfont(F_BOLD, 12), fill=TEXT_GRAY, anchor="mt")

        hp_name = score.get("umpire", crew.get("HP", ""))
        draw.text((sc_mid, panel_top + 32), hp_name,
                  font=fit_font(draw, hp_name, F_BLACK, 22, sc_w - 40),
                  fill=TEXT_WHITE, anchor="mt")

        # Sample size sits directly under the name, because it qualifies
        # everything below it. Orphaning it at the bottom of the panel made it
        # read as a footnote and it collided with the vs-expected line.
        games = score.get("games")
        if games is not None:
            txt = f"{games} game{'s' if games != 1 else ''} sampled"
            if score.get("low_sample"):
                txt += "  • SMALL SAMPLE"
            draw.text((sc_mid, panel_top + 58), txt,
                      font=mkfont(F_BOLD, 11),
                      fill=ACCENT_GOLD if score.get("low_sample") else TEXT_DIM,
                      anchor="mt")

        # Headline accuracy
        acc = score.get("accuracy")
        draw.text((sc_mid, panel_top + 78),
                  "—" if acc is None else f"{acc:.1f}%",
                  font=mkfont(F_BLACK, 46), fill=TEXT_WHITE, anchor="mt")
        draw.text((sc_mid, panel_top + 130), "CALL ACCURACY",
                  font=mkfont(F_BOLD, 11), fill=TEXT_GRAY, anchor="mt")

        # Accuracy gauge. Domain is deliberately 90-96%, not 0-100: real plate
        # umpires all sit around 93-94%, so a full-range bar would render every
        # umpire identically and tell the reader nothing. Endpoints are labelled
        # so the compressed scale is never mistaken for an absolute one.
        if acc is not None:
            g_lo, g_hi = 90.0, 96.0
            frac = max(0.0, min(1.0, (acc - g_lo) / (g_hi - g_lo)))
            bar_l, bar_r = sc_l + 30, sc_r - 30
            bar_y = panel_top + 152
            bar_h = 9
            gl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
            ImageDraw.Draw(gl).rounded_rectangle(
                [bar_l, bar_y, bar_r, bar_y + bar_h],
                radius=bar_h // 2, fill=(30, 58, 95, 200)
            )
            fill_w = int((bar_r - bar_l) * frac)
            if fill_w > bar_h:
                ImageDraw.Draw(gl).rounded_rectangle(
                    [bar_l, bar_y, bar_l + fill_w, bar_y + bar_h],
                    radius=bar_h // 2, fill=ACCENT_BLUE
                )
            canvas.alpha_composite(gl)
            draw = ImageDraw.Draw(canvas)
            draw.text((bar_l, bar_y + bar_h + 5), "90%",
                      font=mkfont(F_BOLD, 10), fill=TEXT_DIM, anchor="lt")
            draw.text((bar_r, bar_y + bar_h + 5), "96%",
                      font=mkfont(F_BOLD, 10), fill=TEXT_DIM, anchor="rt")

        # Two supporting metrics. Run impact is a RUN value, not a percentage —
        # labelled explicitly so it can never be misread as one.
        cons = score.get("consistency")
        rimp = score.get("run_impact")
        m_y = panel_top + 190
        for dx, val, unit, places, label in (
            (-1, cons, "%", 1, "CONSISTENCY"),
            (1, rimp, "", 2, "RUN IMPACT"),
        ):
            cx = sc_mid + dx * (sc_w // 4)
            shown = "—" if val is None else f"{val:.{places}f}{unit}"
            draw.text((cx, m_y), shown, font=mkfont(F_BLACK, 24),
                      fill=TEXT_WHITE, anchor="mt")
            draw.text((cx, m_y + 30), label, font=mkfont(F_BOLD, 10),
                      fill=TEXT_GRAY, anchor="mt")

        # Accuracy relative to expected — adjusts for how hard the pitches
        # actually were, so it is the honest read. Signed and coloured.
        aae = score.get("accuracy_above_expected")
        if aae is not None:
            draw.text((sc_mid, m_y + 52),
                      f"{'+' if aae >= 0 else ''}{aae:.2f} vs expected",
                      font=mkfont(F_BOLD, 13),
                      fill=(74, 222, 128) if aae >= 0 else (248, 113, 113),
                      anchor="mt")

        draw.text((sc_mid, panel_bot - 22), "umpscorecards.com",
                  font=mkfont(F_BOLD, 10), fill=TEXT_DIM, anchor="mt")

    # ── Footer ──
    footer_y = panel_bot + 11
    f_footer = mkfont(F_BOLD, 14)
    now_str = dt.datetime.utcnow().strftime("Generated %b %d, %Y %H:%M UTC")
    draw.text((CPAD + 12, footer_y), now_str, font=f_footer, fill=TEXT_DIM)
    draw.text((CW - CPAD - 12, footer_y), "MLB Umpire Monitor • ABET",
              font=f_footer, fill=TEXT_DIM, anchor="ra")

    # ── Save ──
    canvas.convert("RGB").save(output, quality=90, optimize=True)
    print(f"[UMPIRE GFX] Saved {output} ({CW}x{H})", flush=True)
    return output


def post_umpire_graphic(path: str, game_info: dict = None) -> bool:
    """Post umpire crew card image to Discord umpire channel."""
    import requests
    if not UMPIRE_WEBHOOK or not os.path.exists(path):
        return False
    if not preflight_graphic_assets(game_info or {}, "umpire"):
        return False

    try:
        with open(path, "rb") as f:
            payload = {}
            if game_info:
                away = game_info.get("away_abbr", "AWY")
                home = game_info.get("home_name", away)
                away_name = game_info.get("away_name", away)
                time_str = game_info.get("time_str", "TBD")
                crew = game_info.get("crew", {})
                crew_lines = []
                for pos, label in [("HP", "Home Plate"), ("1B", "1st Base"),
                                   ("2B", "2nd Base"), ("3B", "3rd Base")]:
                    name = crew.get(pos, "TBD")
                    crew_lines.append(f"**{pos}** {name}")
                crew_text = " | ".join(crew_lines)
                content = (
                    f"\u26be **{away_name} @ {home}** \u2014 {time_str}\n"
                    f"\U0001f9d1\u200d\u2696\ufe0f {crew_text}"
                )

                # Deep link to the HP umpire's scorecard. This goes in the
                # message text, not painted into the PNG \u2014 a clickable link
                # cannot exist inside an image. Added only when the umpire was
                # actually matched, so we never link to a dead page.
                hp = crew.get("HP", "")
                if _HAS_SCORECARD and hp and hp.upper() != "TBD":
                    try:
                        s = umpire_scorecard_v1.lookup(hp)
                        if s:
                            acc = s.get("accuracy")
                            bits = []
                            if acc is not None:
                                bits.append(f"{acc:.1f}% accuracy")
                            if s.get("games") is not None:
                                bits.append(f"{s['games']} games")
                            # The separator is bound to a name FIRST. A backslash inside an
                            # f-string EXPRESSION is a SyntaxError on Python 3.11 ("f-string
                            # expression part cannot include a backslash"); PEP 701 only
                            # legalised it in 3.12. This workstation runs 3.14 so py_compile
                            # passed here while the Space runs 3.11, where the umpire monitor
                            # crash-looped to ABANDONED. Same class as the glibc %-d trap.
                            _sep = " \u2022 "
                            detail = f" \u2014 {_sep.join(bits)}" if bits else ""
                            content += (
                                f"\n\U0001f4ca [{hp}'s scorecard]({s['url']})"
                                f"{detail}"
                            )
                    except Exception as exc:
                        print(f"[UMPIRE GFX] scorecard link skipped: {exc}",
                              flush=True)

                payload["content"] = content

            r = requests.post(
                UMPIRE_WEBHOOK,
                data=payload,
                files={"file": ("umpire_crew.png", f, "image/png")},
                timeout=30,
                headers={"User-Agent": "Mozilla/5.0 (compatible; ABETMonitor/1.0)"},
            )
            ok = r.status_code in (200, 204)
            print(f"[UMPIRE GFX] Discord {'OK' if ok else r.status_code}: {path}", flush=True)
            if ok:
                try:
                    from discord_post_logger import log_post, save_image
                    label = ""
                    if game_info:
                        label = f"{game_info.get('away_abbr','')}_at_{game_info.get('home_name','')}"
                    img_url = save_image("umpires", path, label)
                    log_post("umpire_monitor", "#umpires", "graphic",
                             content=payload.get("content", ""),
                             has_image=True, image_name="umpire_crew.png",
                             image_url=img_url)
                except Exception:
                    pass
            return ok
    except Exception as e:
        print(f"[UMPIRE GFX] Post failed: {e}", flush=True)
        return False


# ═══════════════════════════════════════════════════════════════════
#  CONSOLIDATED UMPIRE GRAPHIC — all games + all umpires in one image
# ═══════════════════════════════════════════════════════════════════

# Row height for each game in the consolidated view
CONS_ROW_H = 110          # Enough for matchup line + 4 umpire names
CONS_DATE_H = 44          # Date header height
CONS_GAME_PAD = 8         # Padding between games


def generate_consolidated_umpire_card(games_by_date: dict,
                                      output: str = None) -> Optional[str]:
    """
    Generate a single consolidated graphic showing ALL games with ALL umpires.

    games_by_date: dict of date_str -> list of game dicts, each with:
        away_name, home_name, away_abbr, home_abbr,
        away_team_id, home_team_id, time_str, crew (dict HP/1B/2B/3B)

    Returns: path to saved PNG, or None on failure.
    """
    if not output:
        output = str(RUNTIME_DIR / "umpire_consolidated.png")

    # Count total items for sizing
    total_dates = len(games_by_date)
    total_games = sum(len(gl) for gl in games_by_date.values())
    if total_games == 0:
        return None

    # ── Canvas sizing ──
    TITLE_H = 70
    BOTTOM_PAD = 40
    content_h = (total_dates * CONS_DATE_H
                 + total_games * (CONS_ROW_H + CONS_GAME_PAD)
                 + total_dates * 8)   # extra gap per date section
    H = PAD + TITLE_H + content_h + BOTTOM_PAD + PAD
    H = max(H, 400)

    canvas = Image.new("RGBA", (W, H), BG_COLOR)
    draw = ImageDraw.Draw(canvas)

    # ── Title ──
    f_title = mkfont(F_BLACK, 24)
    word1, word2 = "UMPIRE ", "ASSIGNMENTS"
    w1 = tw(draw, word1, f_title)
    w2 = tw(draw, word2, f_title)
    title_x = (W - (w1 + w2)) // 2
    draw.text((title_x, PAD + 8), word1, font=f_title, fill=TEXT_WHITE, anchor="lt")
    draw.text((title_x + w1, PAD + 8), word2, font=f_title, fill=ACCENT_BLUE, anchor="lt")

    # Subtitle with count
    f_sub = mkfont(F_BOLD, 16)
    assigned = sum(1 for gl in games_by_date.values()
                   for g in gl if g.get("crew", {}).get("HP"))
    sub_text = f"{assigned} of {total_games} games with umpires assigned"
    draw.text((W // 2, PAD + 44), sub_text,
              font=f_sub, fill=TEXT_GRAY, anchor="mt")

    y = PAD + TITLE_H

    for date_str in sorted(games_by_date):
        game_list = games_by_date[date_str]

        # ── Date header bar ──
        cl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        ImageDraw.Draw(cl).rounded_rectangle(
            [PAD, y, W - PAD, y + CONS_DATE_H],
            radius=10, fill=hex_to_rgb("#1e3a5f") + (200,),
            outline=CARD_OUTLINE, width=2,
        )
        canvas.alpha_composite(cl)
        draw = ImageDraw.Draw(canvas)

        # Format date nicely
        try:
            d = dt.datetime.strptime(date_str, "%Y-%m-%d")
            date_label = d.strftime("%A, %B %d")
        except Exception:
            date_label = date_str

        f_date = mkfont(F_BLACK, 18)
        draw.text((PAD + 16, y + CONS_DATE_H // 2),
                  f"\U0001f4c5 {date_label}",
                  font=f_date, fill=TEXT_WHITE, anchor="lm")

        # Game count on right
        f_count = mkfont(F_BOLD, 14)
        draw.text((W - PAD - 16, y + CONS_DATE_H // 2),
                  f"{len(game_list)} game{'s' if len(game_list) != 1 else ''}",
                  font=f_count, fill=TEXT_GRAY, anchor="rm")

        y += CONS_DATE_H + 6

        # ── Game rows ──
        for g in game_list:
            crew = g.get("crew", {})
            has_crew = any(crew.get(p) for p in ["HP", "1B", "2B", "3B"])

            # Game card background
            cl2 = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
            card_color = CARD_BG if has_crew else (13, 24, 41, 140)
            ImageDraw.Draw(cl2).rounded_rectangle(
                [PAD + 4, y, W - PAD - 4, y + CONS_ROW_H],
                radius=12, fill=card_color, outline=CARD_OUTLINE, width=2,
            )
            canvas.alpha_composite(cl2)
            draw = ImageDraw.Draw(canvas)

            # ── Row 1: Logos + matchup + time ──
            row1_y = y + 10
            away_name = g.get("away_name", g.get("away_abbr", "?"))
            home_name = g.get("home_name", g.get("home_abbr", "?"))
            away_abbr = g.get("away_abbr", "?")
            home_abbr = g.get("home_abbr", "?")
            time_str = g.get("time_str", "TBD")

            # Small team logos
            small_r = 16
            away_tid = g.get("away_team_id", 0)
            home_tid = g.get("home_team_id", 0)

            # Away logo
            away_cx = PAD + 28
            logo_cy = row1_y + small_r
            if away_tid:
                theme = TEAM_THEMES.get(away_tid, {"circle": "#1e293b"})
                draw.ellipse(
                    [away_cx - small_r, logo_cy - small_r,
                     away_cx + small_r, logo_cy + small_r],
                    fill=hex_to_rgb(theme["circle"])
                )
                logo = get_supabase_logo(away_tid)
                if logo:
                    sz = small_r * 2
                    logo = logo.resize((sz, sz), Image.LANCZOS)
                    comp = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
                    comp.alpha_composite(logo)
                    circ_mask = Image.new("L", (sz, sz), 0)
                    ImageDraw.Draw(circ_mask).ellipse((0, 0, sz - 1, sz - 1), fill=255)
                    comp_alpha = comp.split()[3]
                    final_mask = ImageChops.darker(comp_alpha, circ_mask)
                    comp.putalpha(final_mask)
                    paste_c(canvas, comp, away_cx, logo_cy)
                    draw = ImageDraw.Draw(canvas)

            # Matchup text
            f_matchup = mkfont(F_BLACK, 18)
            matchup_text = f"{away_abbr} @ {home_abbr}"
            matchup_x = away_cx + small_r + 12
            draw.text((matchup_x, logo_cy), matchup_text,
                      font=f_matchup, fill=TEXT_WHITE, anchor="lm")

            # Home logo (after matchup text)
            matchup_w = tw(draw, matchup_text, f_matchup)
            home_cx = matchup_x + matchup_w + 12 + small_r
            if home_tid and home_cx + small_r < W - PAD - 100:
                theme = TEAM_THEMES.get(home_tid, {"circle": "#1e293b"})
                draw.ellipse(
                    [home_cx - small_r, logo_cy - small_r,
                     home_cx + small_r, logo_cy + small_r],
                    fill=hex_to_rgb(theme["circle"])
                )
                logo = get_supabase_logo(home_tid)
                if logo:
                    sz = small_r * 2
                    logo = logo.resize((sz, sz), Image.LANCZOS)
                    comp = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
                    comp.alpha_composite(logo)
                    circ_mask = Image.new("L", (sz, sz), 0)
                    ImageDraw.Draw(circ_mask).ellipse((0, 0, sz - 1, sz - 1), fill=255)
                    comp_alpha = comp.split()[3]
                    final_mask = ImageChops.darker(comp_alpha, circ_mask)
                    comp.putalpha(final_mask)
                    paste_c(canvas, comp, home_cx, logo_cy)
                    draw = ImageDraw.Draw(canvas)

            # Time on right
            f_time = mkfont(F_BOLD, 14)
            draw.text((W - PAD - 16, logo_cy), time_str,
                      font=f_time, fill=ACCENT_GOLD, anchor="rm")

            # ── Row 2: Umpire crew (all 4 positions in a line) ──
            row2_y = row1_y + small_r * 2 + 12

            if has_crew:
                # Draw each position as a colored badge + name
                ump_x = PAD + 20
                f_badge = mkfont(F_BLACK, 13)
                f_name = mkfont(F_BOLD, 13)

                for pos in ["HP", "1B", "2B", "3B"]:
                    name = crew.get(pos, "TBD")
                    badge_color = POS_COLORS.get(pos, ACCENT_BLUE)

                    # Badge pill
                    bw, bh = 32, 20
                    bl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
                    ImageDraw.Draw(bl).rounded_rectangle(
                        [ump_x, row2_y, ump_x + bw, row2_y + bh],
                        radius=bh // 2, fill=badge_color
                    )
                    canvas.alpha_composite(bl)
                    draw = ImageDraw.Draw(canvas)
                    draw.text((ump_x + bw // 2, row2_y + bh // 2), pos,
                              font=f_badge, fill=TEXT_WHITE, anchor="mm")

                    # Name after badge
                    name_x = ump_x + bw + 4
                    name_color = TEXT_WHITE if name != "TBD" else TEXT_DIM
                    draw.text((name_x, row2_y + bh // 2), name,
                              font=f_name, fill=name_color, anchor="lm")

                    # Advance x position
                    name_w = tw(draw, name, f_name)
                    ump_x = name_x + name_w + 12

                    # Wrap to second line if needed
                    if ump_x > W - PAD - 60 and pos != "3B":
                        ump_x = PAD + 20
                        row2_y += bh + 4
            else:
                f_tbd = mkfont(F_BOLD, 14)
                draw.text((PAD + 20, row2_y + 4), "Umpire crew TBD",
                          font=f_tbd, fill=TEXT_DIM)

            y += CONS_ROW_H + CONS_GAME_PAD

        y += 4  # Extra gap between date sections

    # ── Footer ──
    f_footer = mkfont(F_BOLD, 14)
    footer_y = H - PAD - 16
    now_str = dt.datetime.utcnow().strftime("Generated %b %d, %Y %H:%M UTC")
    draw.text((PAD + 10, footer_y), now_str, font=f_footer, fill=TEXT_DIM)
    draw.text((W - PAD - 10, footer_y), "MLB Umpire Monitor \u2022 ABET",
              font=f_footer, fill=TEXT_DIM, anchor="ra")

    # ── Save ──
    canvas.convert("RGB").save(output, quality=90, optimize=True)
    print(f"[UMPIRE GFX] Consolidated saved {output} ({W}x{H})", flush=True)
    return output


def post_consolidated_umpire_graphic(path: str, total_games: int = 0,
                                     assigned: int = 0, games=None) -> bool:
    """Post consolidated umpire card to Discord."""
    import requests
    if not UMPIRE_WEBHOOK or not os.path.exists(path):
        return False
    if not preflight_graphic_assets(games or [], "umpire_consolidated"):
        return False
    try:
        with open(path, "rb") as f:
            content = (
                f"\U0001f9d1\u200d\u2696\ufe0f **All Umpire Assignments** "
                f"— {assigned} of {total_games} crews assigned"
            )
            r = requests.post(
                UMPIRE_WEBHOOK,
                data={"content": content},
                files={"file": ("umpire_all_crews.png", f, "image/png")},
                timeout=30,
                headers={"User-Agent": "Mozilla/5.0 (compatible; ABETMonitor/1.0)"},
            )
            ok = r.status_code in (200, 204)
            print(f"[UMPIRE GFX] Consolidated Discord {'OK' if ok else r.status_code}", flush=True)
            if ok:
                try:
                    from discord_post_logger import log_post, save_image
                    img_url = save_image("umpires", path, "consolidated")
                    log_post("umpire_monitor", "#umpires", "graphic",
                             content=content, has_image=True,
                             image_name="umpire_all_crews.png",
                             image_url=img_url)
                except Exception:
                    pass
            return ok
    except Exception as e:
        print(f"[UMPIRE GFX] Consolidated post failed: {e}", flush=True)
        return False
