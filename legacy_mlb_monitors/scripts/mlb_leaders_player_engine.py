#!/usr/bin/env python3
"""[v2_2_2] flat-distribution axis fix.

A stat where every qualifier scores the SAME value (completeGames,
shutouts, triplePlays - all 1.0) collapsed the axis to zero height and
raised ZeroDivisionError in ypx(). Three categories never published.

[v2_2_1] ranked bar panel over the qualified population.

v2_2_0 added the panel but labelled each highlighted bar inline; at
209 qualifiers those ten labels collided into an unreadable stack.
Labels removed - colour carries the highlight, the card above carries
the names.

[v2_1_0] glow_text premultiplied-alpha fix.

Supersedes v2_0_0. The halo is now built by blurring a single-channel
MASK and applying the colour afterwards, instead of blurring coloured
pixels on a transparent-black canvas and handing the premultiplied
result to alpha_composite (which expects straight alpha).

Measured before: R tracked alpha (119->121, 45->47, 5->5) where straight
alpha holds 255. Glow rendered at 29-75% of intended strength and
INVERTED over light content, greying the white MLB logo.

`passes` was reduced to 1 at 6 call sites in the same change - it
existed only to compensate for the weak halo, and it widened the glow
45-60% rather than deepening it as its docstring claimed.
"""
"""MLB stat-leader card: header, AL/NL band, top-5 player rows per league.

v1_5_0 - stat value sized to match the player name, gold glow on the names and
the stat, and the header title returned to GOLD on GOLD.

  1. STAT VALUE NOW MATCHES THE NAME SIZE.
     v1_4_0 sized the value at CARD_H*0.30 (60px) while names ran at 84px, so
     the number read as secondary to the name. f_stat is now NAME_PX exactly.
     The value string widens from 171px to 238px, which the canvas absorbs
     automatically because need_half is measured, not assumed (see v1_4_0 note).

  2. REAL GLOW, NOT FOUR OFFSET COPIES.
     v1_4_0's glow_text stamped the glow colour at four diagonal offsets and
     drew the fill on top. That produces a hard outline, which works for WHITE
     text on a GOLD glow but does nothing for GOLD on GOLD - offsetting gold
     behind gold only fattens the letterform, it never reads as a glow.
     glow_text now renders a blurred halo underneath the text and can still lay
     a hard outline over it, so one function serves both treatments:
       header title   GOLD  fill / GOLD glow - bloom only, no outline
       league names   WHITE fill / GOLD glow - outline only, unchanged look
       player names   WHITE fill / GOLD glow - light bloom
       stat value     GOLD  fill / GOLD glow - light bloom
     The halo is rendered into a tile clipped to the text's own bounding box, so
     blur cost scales with the glyphs and not with the 2386px poster.

  3. HEADER TITLE IS GOLD AGAIN.
     v1_3_0 was gold-on-white-glow, v1_4_0 flipped it to white-on-gold-glow.
     Neither was right: the title is gold, and its glow is gold. That is only
     visible at all because of the blurred halo in (2).
     The league band keeps white fill with a gold glow and is untouched.

Carries forward from v1_2_0 / v1_2_1 / v1_3_0 / v1_4_0:
  - alpha-preserving composites (putalpha was what produced the black boxes)
  - every x derived from BOX/CARD_H; the canvas widens to fit the row's needs
  - team logo before player headshot
  - one uniform name size, stacked first-over-last, centred from font metrics
"""
import math
import os
import statistics
import sys
from io import BytesIO
from pathlib import Path

sys.path.insert(0, r"D:\abet_swarm\mlb-monitors-clone\scripts")

import requests
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from mlb_daily import F_BOLD, F_BLACK, get_supabase_logo

UA = {"User-Agent": "Mozilla/5.0 (compatible; ABETMonitor/1.0)"}
SEASON = 2026
import sys
CATEGORY = sys.argv[1] if len(sys.argv) > 1 else "homeRuns"
STAT_LABEL = sys.argv[2] if len(sys.argv) > 2 else CATEGORY.upper()
TITLE = sys.argv[3] if len(sys.argv) > 3 else CATEGORY.upper()
LOWER_IS_BETTER = (len(sys.argv) > 4 and sys.argv[4].lower() in ("1", "true", "yes"))
STAT_GROUP = sys.argv[6] if len(sys.argv) > 6 else "hitting"
# Only these are genuinely lower-is-better leader stats (pitcher rate stats).
# Hitter rate stats (avg/obp/slg/ops/babip) are HIGHER-is-better.
RATE_SET = {"era", "whip"}
# For pitchers, "allowed" counting/rate stats are LOWER-is-better (best = fewest).
PITCH_LOWER = {"earnedruns", "homeruns", "homerunsper9", "baseonballs", "hits",
               "hitsper9inn", "runs", "runsscoredper9", "walksper9inn",
               "wildpitches", "balks", "hitbatsmen", "blownsaves",
               "inheritedrunnersscored", "losses"}
# For fielders, "mistake/allowed" stats are LOWER-is-better (best = fewest).
FIELD_LOWER = {"errors", "passedball", "throwingerrors", "wildpitches",
               "stolenbases", "stolenbasepercentage", "catchersinterference"}
if CATEGORY.lower() in RATE_SET:
    LOWER_IS_BETTER = True
elif STAT_GROUP == "pitching" and CATEGORY.lower() in PITCH_LOWER:
    LOWER_IS_BETTER = True
elif STAT_GROUP == "fielding" and CATEGORY.lower() in FIELD_LOWER:
    LOWER_IS_BETTER = True

# Abbreviations shown INSIDE the player cards (header keeps the full name).
ABBREV = {
    "homeruns": "HR", "avg": "AVG", "obp": "OBP", "slg": "SLG", "ops": "OPS",
    "babip": "BABIP", "rbi": "RBI", "runs": "R", "hits": "H", "doubles": "2B",
    "triples": "3B", "stolenbases": "SB", "caughtstealing": "CS",
    "baseonballs": "BB", "strikeouts": "SO", "atbats": "AB",
    "plateappearances": "PA", "gamesplayed": "G", "sacbunts": "SH",
    "sacflies": "SF", "hitbypitch": "HBP", "intentionalwalks": "IBB",
    "groundintodoubleplay": "GIDP", "totalbases": "TB", "leftonbase": "LOB",
    "age": "AGE", "airouts": "AO", "groundouts": "GO",
    "catchersinterference": "CI", "atbatsperhomerun": "AB/HR",
    "groundoutstoairouts": "GO/AO", "numberofpitches": "P",
    "era": "ERA", "whip": "WHIP", "wins": "W", "losses": "L", "saves": "SV",
    "blownaves": "BS", "holds": "HLD", "gamespitched": "GP",
    "gamesstarted": "GS", "inningspitched": "IP", "earnedruns": "ER",
    "walksper9inn": "BB/9", "hitsper9inn": "H/9",
    "strikeoutsper9inn": "SO/9", "strikeoutwalkratio": "SO/BB",
    "battersfaced": "BF", "completegames": "CG", "shutouts": "SHO",
    "wildpitches": "WP", "balks": "BK", "pickoffs": "PK",
    "saveopportunities": "SVO", "gamesfinished": "GF",
    "inheritedrunners": "IR", "inheritedrunnersscored": "IRS",
    "hitbatsmen": "HB", "pitchesperinning": "P/IP",
    "runsscoredper9": "R/9", "winpercentage": "W%",
    "strikepercentage": "STR%", "caughtstealingpercentage": "CS%",
    "stolenbasepercentage": "SB%", "groundoutstoairouts": "GO/AO",
    "assists": "A", "putouts": "PO", "errors": "E", "chances": "CH",
    "doubleplays": "DP", "passedball": "PB", "throwingerrors": "TE",
    "rangefactorper9inn": "RF/9", "rangefactorpergame": "RF/G",
    "catcherera": "CERA", "tripleplays": "TP", "fielding": "FLD",
    "games": "G", "innings": "INN",
}
STAT_LABEL = ABBREV.get(CATEGORY.lower(), STAT_LABEL)

GOLD = (255, 215, 0)
WHITE = (255, 255, 255)

# One knob. Every card dimension below scales from it, so "make it twice as big"
# is a single edit that cannot desynchronise the layout.
SCALE = 2
CARD_H = 100 * SCALE
BOX = 80 * SCALE
GAP = 15 * SCALE

# Twice the 42px v1_3_0 actually rendered. The canvas widens to honour it, and
# the stat value is drawn at this same size so neither outranks the other.
NAME_PX = int(CARD_H * 0.42)


def get_top_hitters(season=SEASON, limit=5):
    """Real per-league leaders from MLB StatsAPI. No placeholder data.
    STAT_GROUP must be set ('hitting'/'pitching'/'fielding') so we only
    accept the matching leagueLeaders block -- the endpoint returns multiple
    statGroups (hitting, pitching, catching) and the first one is not
    necessarily the one we want."""
    out = {}
    for league_id, key in ((103, "al"), (104, "nl")):
        url = ("https://statsapi.mlb.com/api/v1/stats/leaders"
               "?leaderCategories=" + CATEGORY +
               "&season=" + str(season) +
               "&sportId=1&limit=" + str(limit) +
               "&leagueId=" + str(league_id) +
               "&statGroup=" + STAT_GROUP)
        rows = []
        try:
            data = requests.get(url, headers=UA, timeout=45).json()
            for block in data.get("leagueLeaders", []):
                if block.get("statGroup") != STAT_GROUP:
                    continue
                for L in block.get("leaders", []):
                    person = L.get("person", {})
                    team = L.get("team", {})
                    try:
                        val = float(L.get("value", 0))
                    except:
                        val = 0.0
                    rows.append((val,
                                 person.get("fullName", "?"),
                                 person.get("id"),
                                 team.get("id")))
                    if len(rows) >= limit:
                        break
                if rows:
                    break
            if LOWER_IS_BETTER:
                rows = sorted(rows, key=lambda x: x[0])[:limit]
            else:
                rows = sorted(rows, key=lambda x: x[0], reverse=True)[:limit]
        except Exception as exc:
            print("[LEADERS] " + key.upper() + " fetch failed: " + str(exc))
        out[key] = rows
    return out["al"], out["nl"]


def get_headshot(pid, size):
    """Transparent silo cut-out, alpha intact, or None."""
    try:
        url = ("https://img.mlbstatic.com/mlb-photos/image/upload/"
               "d_people:generic:headshot:silo:current.png/w_426,q_auto:best/"
               "v1/people/" + str(pid) + "/headshot/silo/current")
        r = requests.get(url, headers=UA, timeout=15)
        if r.status_code == 200:
            img = Image.open(BytesIO(r.content)).convert("RGBA")
            return img.resize((size, size), Image.LANCZOS)
    except Exception:
        pass
    return None


def rounded_alpha(img, radius):
    """Round an image's corners WITHOUT destroying its existing transparency.

    putalpha would overwrite the alpha channel and turn every transparent pixel
    opaque - that is what produced the black boxes. Intersecting with darker()
    keeps whatever was already transparent, transparent.
    """
    w, h = img.size
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1),
                                           radius=radius, fill=255)
    img.putalpha(ImageChops.darker(img.split()[3], mask))
    return img


def glow_text(img, xy, text, font, fill, glow,
              blur=0, passes=1, spread=0, anchor=None):
    """Blurred halo under the text, optional hard outline, solid fill on top.

    The blur is the part that matters. Four offset copies of GOLD behind GOLD
    text only make the letterform fatter - it cannot read as a glow, because the
    glow and the fill are the same colour. A blurred halo can, so gold-on-gold
    works. `passes` re-composites the same halo to deepen it without widening
    it, which looks better than simply raising the blur radius.

    The halo is rendered into a tile clipped to the text's own bbox rather than
    a full-canvas layer, so cost tracks the glyphs, not the poster size.
    """
    d = ImageDraw.Draw(img)
    if blur > 0:
        bb = d.textbbox(xy, text, font=font, anchor=anchor)
        m = int(blur * 3) + spread + 4
        x0, y0 = max(0, int(bb[0]) - m), max(0, int(bb[1]) - m)
        x1, y1 = min(img.width, int(bb[2]) + m), min(img.height, int(bb[3]) + m)
        if x1 > x0 and y1 > y0:
            # PREMULTIPLIED-ALPHA FIX. The old path built the halo on a
            # transparent-BLACK RGBA canvas and blurred it. GaussianBlur averages
            # R, G, B and A independently, so every colour channel was dragged
            # toward 0 in lockstep with the alpha falloff - a premultiplied tile.
            # alpha_composite expects STRAIGHT alpha, so each channel got
            # multiplied by alpha a second time. Measured: R tracked alpha almost
            # exactly (a=119 -> R=121, a=45 -> R=47, a=5 -> R=5) where straight
            # alpha holds R=255 throughout. Net effect: the glow rendered at
            # 29-75% of intended strength, and over LIGHT content it darkened
            # instead of tinting - at a=0.15 over white the R-B spread collapsed
            # to 5 where it should be 38, which is why the halo greyed the white
            # MLB logo instead of gilding it.
            # Blurring a single-channel MASK cannot do this: there is no colour
            # in the blur, so the colour is applied afterwards at full chroma.
            mask = Image.new("L", (x1 - x0, y1 - y0), 0)
            ImageDraw.Draw(mask).text((xy[0] - x0, xy[1] - y0), text, font=font,
                                      fill=255, anchor=anchor)
            mask = mask.filter(ImageFilter.GaussianBlur(blur))
            tile = Image.merge(
                "RGBA",
                tuple(Image.new("L", mask.size, c) for c in glow) + (mask,))
            for _ in range(max(1, passes)):
                img.alpha_composite(tile, (x0, y0))
    if spread > 0:
        for ox, oy in ((spread, spread), (-spread, -spread),
                       (spread, -spread), (-spread, spread)):
            d.text((xy[0] + ox, xy[1] + oy), text, font=font, fill=glow,
                   anchor=anchor)
    d.text(xy, text, font=font, fill=fill, anchor=anchor)


# --- qualified population + ranked bar panel --------------------------------
AL_FILL = (34, 197, 214)      # teal   - AMERICAN, top 5
NL_FILL = (244, 114, 92)      # coral  - NATIONAL, top 5
REST_FILL = (74, 88, 110)     # slate  - everyone else who qualifies
BAR_EDGE = (226, 238, 250)
AXIS_TXT = (176, 192, 214)


def fmt_val(val):
    """Format a value the way the CARD does, so the axis speaks the same language."""
    cl = CATEGORY.lower()
    if cl in ("avg", "obp", "slg", "ops", "babip"):
        return f"{val:.3f}"
    if cl in ("era", "whip"):
        return f"{val:.2f}"
    if ("per9" in cl or "ratio" in cl or "percentage" in cl
            or cl in ("winpercentage", "strikepercentage")):
        return f"{val:.2f}"
    return str(int(val)) if float(val).is_integer() else f"{val:.2f}"


def nice_step(span, target_bins):
    if span <= 0:
        return 1.0
    raw = span / max(1, target_bins)
    mag = 10.0 ** math.floor(math.log10(raw)) if raw > 0 else 1.0
    for mm in (1, 2, 2.5, 5, 10):
        if raw <= mm * mag:
            return mm * mag
    return 10 * mag


def get_qualified(season=SEASON, cap=200):
    """Every qualifying player per league, not just the top 5.

    MLB's leaders endpoint already applies its own qualification rule, so the
    population it returns at a high limit IS the qualified set - which is why
    the playerPool parameter makes no difference (all variants return the same
    ~100 per league, measured).
    """
    out = {}
    for league_id, key in ((103, "al"), (104, "nl")):
        url = ("https://statsapi.mlb.com/api/v1/stats/leaders"
               "?leaderCategories=" + CATEGORY +
               "&season=" + str(season) +
               "&sportId=1&limit=" + str(cap) +
               "&leagueId=" + str(league_id) +
               "&statGroup=" + STAT_GROUP)
        rows = []
        try:
            data = requests.get(url, headers=UA, timeout=45).json()
            for block in data.get("leagueLeaders", []):
                for L in block.get("leaders", []):
                    try:
                        v = float(L.get("value", 0))
                    except (TypeError, ValueError):
                        continue
                    rows.append((v, L.get("person", {}).get("fullName", "?")))
                if rows:
                    break
        except Exception as exc:
            print("[LEADERS] qualified " + key.upper() + " fetch failed: " + str(exc))
        out[key] = rows
    return out["al"], out["nl"]


def build_player_bars(width, al_q, nl_q, al_top, nl_top, height=1500):
    """Every qualifier as a bar; the top 5 of each league in colour."""
    img = Image.new("RGBA", (width, height), (8, 12, 22, 255))
    rows = ([(v, n, "AL") for v, n in al_q] + [(v, n, "NL") for v, n in nl_q])
    if not rows:
        return img
    rows.sort(key=lambda r: r[0], reverse=not LOWER_IS_BETTER)
    vals = [r[0] for r in rows]
    top_names = {n for _v, n, _p, _t in al_top} | {n for _v, n, _p, _t in nl_top}

    mean = statistics.fmean(vals)
    median = statistics.median(vals)
    sd = statistics.pstdev(vals) if len(vals) > 1 else 0.0

    d = ImageDraw.Draw(img)
    f_title = ImageFont.truetype(F_BOLD, 82)
    f_stat = ImageFont.truetype(F_BOLD, 54)
    f_lab = ImageFont.truetype(F_BOLD, 40)
    f_tag = ImageFont.truetype(F_BOLD, 30)

    glow_text(img, (width // 2, 40),
              str(len(rows)) + " QUALIFIED PLAYERS", f_title, GOLD, GOLD,
              blur=8.0, passes=1, anchor="mt")

    parts = [("MEAN", fmt_val(mean)), ("MEDIAN", fmt_val(median)),
             ("STD DEV", fmt_val(sd) if sd else "0")]
    seg = [(k, v, d.textbbox((0, 0), k + "  " + v, font=f_stat)[2]) for k, v in parts]
    total = sum(s[2] for s in seg) + 90 * (len(seg) - 1)
    x = (width - total) // 2
    for k, v, w in seg:
        d.text((x, 168), k + " ", font=f_stat, fill=AXIS_TXT, anchor="lt")
        kw = d.textbbox((0, 0), k + " ", font=f_stat)[2]
        d.text((x + kw, 168), v, font=f_stat, fill=WHITE, anchor="lt")
        x += w + 90

    left, right = 170, width - 190
    top, bottom = 320, height - 210
    plot_w, plot_h = right - left, bottom - top

    vmin, vmax = min(vals), max(vals)
    if vmax > 0 and (vmax - vmin) / vmax > 0.35:
        floor = 0.0
    else:
        st = nice_step(vmax - vmin, 5)
        floor = max(0.0, math.floor((vmin - (vmax - vmin) * 0.25) / st) * st)
    # v2_2_2: a FLAT distribution made topv == floor and ypx() divided by zero.
    # completeGames, shutouts and triplePlays all have every qualifier on the
    # SAME value (1.0, measured), so vmax-vmin == 0, floor snapped to the value
    # itself, and topv landed on floor. The gate caught it and refused to publish,
    # so three categories were simply missing rather than wrong - but they were
    # missing. The TEAM engine already had this guard, which is why team
    # triplePlays published while player triplePlays crashed.
    span = (vmax - floor) if vmax > floor else max(1.0, abs(vmax) * 0.1)
    topv = vmax + span * 0.16
    if topv <= floor:                      # belt and braces: the axis must have height
        topv = floor + max(1.0, abs(floor) * 0.1)

    def ypx(v):
        return bottom - int(plot_h * (v - floor) / (topv - floor))

    gstep = nice_step(topv - floor, 5)
    g = math.ceil(floor / gstep) * gstep
    while g <= topv:
        gy = ypx(g)
        if top <= gy <= bottom:
            d.line([(left, gy), (right, gy)], fill=(30, 40, 58), width=2)
            d.text((left - 22, gy), fmt_val(g), font=f_lab, fill=AXIS_TXT, anchor="rm")
        g += gstep

    if sd > 0:
        band = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        ImageDraw.Draw(band).rectangle(
            [left, ypx(min(topv, mean + sd)), right, ypx(max(floor, mean - sd))],
            fill=(120, 140, 175, 40))
        img.alpha_composite(band)

    bw = plot_w / len(rows)
    for i, (v, name, lg) in enumerate(rows):
        x0 = left + i * bw + max(0.5, bw * 0.12)
        x1 = left + (i + 1) * bw - max(0.5, bw * 0.12)
        ytop = ypx(v)
        hot = name in top_names
        fill = (AL_FILL if lg == "AL" else NL_FILL) if hot else REST_FILL
        d.rectangle([x0, ytop, x1, bottom], fill=fill)
        if hot:
            d.rectangle([x0, ytop, x1, bottom], outline=BAR_EDGE, width=2)
            # v2_2_1: NO inline name label. With 209 qualifiers each bar is ~14px
            # wide while a surname renders ~150px, so labelling the ten
            # highlighted bars produced an unreadable stack in the top-left. The
            # card above already names all ten WITH headshots, and both the card
            # and this axis are in rank order, so the mapping is not lost -
            # only the collision is.

    my, dy = ypx(mean), ypx(median)
    d.line([(left, my), (right, my)], fill=WHITE, width=4)
    for dx in range(left, right, 46):
        d.line([(dx, dy), (min(dx + 26, right), dy)], fill=AXIS_TXT, width=4)
    lab_my, lab_dy = my, dy
    if abs(my - dy) < 52:
        mid = (my + dy) / 2
        lab_my, lab_dy = int(mid - 30), int(mid + 30)
    for ly, ry, txt, col in ((lab_my, my, "MEAN", WHITE), (lab_dy, dy, "MEDIAN", AXIS_TXT)):
        if ly != ry:
            d.line([(right, ry), (right + 12, ly)], fill=col, width=3)
        d.text((right + 18, ly), txt, font=f_lab, fill=col, anchor="lm")

    d.line([(left, bottom), (right, bottom)], fill=WHITE, width=3)
    if floor > 0:
        d.text((left, height - 40), "axis starts at " + fmt_val(floor) + ", not zero",
               font=f_lab, fill=AXIS_TXT, anchor="lm")

    lx = width - 150
    for label, fill in (("OTHER QUALIFIERS", REST_FILL), ("NL TOP 5", NL_FILL),
                        ("AL TOP 5", AL_FILL)):
        tb = d.textbbox((0, 0), label, font=f_tag)
        d.text((lx, 196), label, font=f_tag, fill=WHITE, anchor="rm")
        sw = lx - (tb[2] - tb[0]) - 14
        d.rounded_rectangle([sw - 40, 196 - 16, sw - 6, 196 + 16], radius=6,
                            fill=fill, outline=BAR_EDGE, width=2)
        lx = sw - 58
    return img


SUFFIXES = {"JR.", "JR", "SR.", "SR", "II", "III", "IV", "V"}


def split_name(full):
    """Yordan Alvarez -> (Yordan, Alvarez). Suffixes stay with the surname."""
    parts = str(full).split()
    if len(parts) < 2:
        return ("", parts[0] if parts else "?")
    if parts[-1].upper().strip(",") in SUFFIXES and len(parts) > 2:
        return (" ".join(parts[:-2]), parts[-2] + " " + parts[-1])
    return (" ".join(parts[:-1]), parts[-1])


def name_lines(names):
    """Every individual line that will be drawn, across all players."""
    lines = []
    for n in names:
        first, last = split_name(n)
        lines.extend([x for x in (first, last) if x])
    return lines


def widest_line(draw, names, font):
    """Width of the longest name line at `font`. This drives the canvas width."""
    lines = name_lines(names)
    if not lines:
        return 0
    return max(draw.textbbox((0, 0), L, font=font)[2] for L in lines)


def render():
    # -- Measure the rows FIRST -----------------------------------------
    # The row states what it needs and the canvas is sized to fit, rather than
    # the row being squeezed into half of whatever width the header happened to
    # be. That is what lets both the name AND the value run at NAME_PX.
    al_hitters, nl_hitters = get_top_hitters()
    print("[LEADERS] AL " + str(len(al_hitters)) + " rows, NL " +
          str(len(nl_hitters)) + " rows")
    all_hitters = list(al_hitters) + list(nl_hitters)

    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    pad = CARD_H // 8
    f_rank = ImageFont.truetype(F_BOLD, int(CARD_H * 0.34))
    f_name = ImageFont.truetype(F_BOLD, NAME_PX)
    f_stat = ImageFont.truetype(F_BOLD, NAME_PX)   # same size as the name

    # glow strengths, all relative to the type size so they track SCALE
    name_blur = NAME_PX * 0.09
    stat_blur = NAME_PX * 0.09

    stat_strings = ([str(v) + " " + STAT_LABEL for v, _n, _p, _t in all_hitters]
                    or ["0 " + STAT_LABEL])
    widest_stat = max(probe.textbbox((0, 0), t, font=f_stat)[2]
                      for t in stat_strings)
    rank_probe = probe.textbbox((0, 0), "5.", font=f_rank)
    rank_w_fixed = rank_probe[2] - rank_probe[0]

    # left edge of the name column, relative to the card's own left edge
    name_x_rel = pad + rank_w_fixed + pad + BOX + pad // 2 + BOX + pad
    name_need = widest_line(probe, [n for _v, n, _p, _t in all_hitters], f_name)
    # everything one card must hold, end to end. The extra blur allowance keeps
    # the halo off the card border now that name and value are both glowing.
    halo = int(max(name_blur, stat_blur) * 2)
    need_half = (name_x_rel + name_need + halo + pad + widest_stat
                 + pad + 10)

    # -- Header ---------------------------------------------------------
    r = requests.get("https://a.espncdn.com/i/teamlogos/leagues/500/mlb.png",
                     headers=UA, timeout=30)
    logo = Image.open(BytesIO(r.content)).convert("RGBA")
    if logo.getbbox():
        logo = logo.crop(logo.getbbox())
    logo_w, logo_h = logo.size

    desc = "SEASON " + str(SEASON) + " \u2022 PLAYER TOP 5 \u2022 AL / NL"
    title_px = int(logo_h * 0.70)
    font_title = ImageFont.truetype(F_BOLD, title_px)
    font_desc = ImageFont.truetype(F_BLACK, int(logo_h * 0.25))
    bt = probe.textbbox((0, 0), TITLE, font=font_title)
    bd = probe.textbbox((0, 0), desc, font=font_desc)
    w_title, h_title = bt[2] - bt[0], bt[3] - bt[1]
    w_desc = bd[2] - bd[0]
    h_desc = bd[3] - bd[1]

    cell_gap = 20
    title_blur = title_px * 0.06
    natural_w = logo_w + cell_gap + max(w_title, w_desc) + 40 + int(title_blur * 2)
    header_w = max(natural_w, need_half * 2)
    print("[LEADERS] name " + str(NAME_PX) + "px needs " + str(name_need) +
          "px; stat " + str(f_stat.size) + "px needs " + str(widest_stat) +
          "px; one card needs " + str(need_half) + "px")
    print("[LEADERS] header natural " + str(natural_w) + "px -> canvas " +
          str(header_w) + "px")

    # The title's halo blooms upward, so give it room instead of letting the
    # canvas edge crop it flat.
    title_y = int(title_blur)
    header_h = max(logo_h, title_y + h_title + 25 + h_desc + 20)
    header = Image.new("RGBA", (header_w, header_h), (8, 12, 22, 255))
    dh = ImageDraw.Draw(header)
    # Center logo + stat block as a group
    group_w = logo_w + cell_gap + max(w_title, w_desc) + 40
    group_x = (header_w - group_w) // 2
    header.alpha_composite(logo, (group_x, 0))
    tx = group_x + logo_w + cell_gap + 20
    # GOLD fill, GOLD glow. Bloom only - a hard gold outline behind gold text
    # would be invisible, which is exactly why v1_4_0 had to use a white fill.
    glow_text(header, (tx, title_y), TITLE, font_title, GOLD, GOLD,
              blur=title_blur, passes=1)
    dh.text((tx, title_y + h_title + 25), desc, font=font_desc,
            fill=(180, 190, 210))

    # -- League band ----------------------------------------------------
    # UNCHANGED: white fill, gold glow, hard offset outline at spread 2.
    row_h = 280
    row = Image.new("RGBA", (header_w, row_h), (12, 18, 32, 255))
    dr = ImageDraw.Draw(row)
    half_w = header_w // 2
    fd = ImageFont.truetype(F_BOLD, int(row_h * 0.35))
    v_gap = 10

    for logo_id, x_base, word1, word2 in ((159, 0, "AMERICAN", "LEAGUE"),
                                          (160, half_w, "NATIONAL", "LEAGUE")):
        lg = get_supabase_logo(logo_id).resize((row_h, row_h), Image.LANCZOS)
        lx = x_base + half_w // 2 - row_h - 125
        row.alpha_composite(lg, (lx, 0))
        dx0 = lx + row_h + 40
        y1 = (row_h - (fd.getbbox(word1)[3] + v_gap + fd.getbbox(word2)[3])) // 2
        y2 = y1 + fd.getbbox(word1)[3] + v_gap
        for ox, oy in ((2, 2), (-2, -2)):
            dr.text((dx0 + ox, y1 + oy), word1, font=fd, fill=GOLD)
            dr.text((dx0 + ox, y2 + oy), word2, font=fd, fill=GOLD)
        dr.text((dx0, y1), word1, font=fd, fill=WHITE)
        dr.text((dx0, y2), word2, font=fd, fill=WHITE)

    # -- Player rows ----------------------------------------------------
    cards = Image.new("RGBA", (header_w, CARD_H * 5 + GAP * 4), (12, 18, 32, 255))
    dc = ImageDraw.Draw(cards)

    # Vertical metrics for the stacked name are taken from the FONT, not from
    # any one string, so every row aligns identically no matter which glyphs it
    # happens to contain. (Sizing off a per-row bbox is what let rows drift.)
    ascent, descent = f_name.getmetrics()
    cap_top = f_name.getbbox("Ag")[1]        # ink top, below the ascender line
    line_gap = -int(NAME_PX * 0.12)          # negative: 84px lines sit too far
    step = ascent + descent + line_gap       # baseline-to-baseline advance
    # Centre the CAP-HEIGHT block (line-1 ink top -> line-2 baseline) on the
    # card mid-line. Descenders then hang below, which is how type should sit.
    cap_block = step + (ascent - cap_top)
    name_dy = -(cap_block // 2) - cap_top    # add to mid to get line 1's y
    print("[LEADERS] name block: line_h " + str(ascent + descent) + "px, step " +
          str(step) + "px, cap block " + str(cap_block) + "px in a " +
          str(CARD_H) + "px card")

    def draw_column(i, y, hitters, x0, x1):
        """One league's row. Every x derives from BOX/CARD_H, so rescaling is safe."""
        mid = y + CARD_H // 2
        # Card background carolina blue
        card_bg = (84, 110, 154)
        # Outer shadow emboss first
        shadow_offset = 4
        dc.rounded_rectangle([x0 + 10 + shadow_offset, y + shadow_offset, x1 - 10 + shadow_offset, y + CARD_H + shadow_offset],
                             radius=20, fill=(0, 0, 0, 80))
        # Card background on top of shadow
        dc.rounded_rectangle([x0 + 10, y, x1 - 10, y + CARD_H],
                             radius=20, fill=card_bg)
        dc.rounded_rectangle([x0 + 10, y, x1 - 10, y + CARD_H],
                             radius=20, outline=GOLD, width=2)

        rank = str(i + 1) + "."
        dc.text((x0 + pad, mid), rank, font=f_rank, fill=WHITE, anchor="lm")
        rb = dc.textbbox((0, 0), rank, font=f_rank)
        rank_w = rb[2] - rb[0]

        if i >= len(hitters):
            return
        val, name, pid, tid = hitters[i]

        # TEAM LOGO FIRST, then the player headshot. Both composited with their
        # OWN alpha intact - no putalpha, which is what produced the black boxes.
        img_y = mid - BOX // 2
        lx = x0 + pad + rank_w + pad
        try:
            tl = get_supabase_logo(tid).resize((BOX, BOX), Image.LANCZOS)
            cards.alpha_composite(tl, (lx, img_y))
        except Exception:
            pass
        hx = lx + BOX + pad // 2
        hs = get_headshot(pid, BOX)
        if hs is not None:
            cards.alpha_composite(hs, (hx, img_y))
        else:
            dc.rounded_rectangle([hx, img_y, hx + BOX, img_y + BOX],
                                 radius=15, outline=(90, 100, 120), width=2)

        # Value right-anchored to the card edge, at the SAME size as the name,
        # gold on a gold bloom.
        cl = CATEGORY.lower()
        if cl in ("avg", "obp", "slg", "ops", "babip"):
            val_str = f"{val:.3f}"
        elif cl in ("era", "whip"):
            val_str = f"{val:.2f}"
        elif ("per9" in cl or "per9inn" in cl or "ratio" in cl
              or "percentage" in cl or cl in ("winpercentage", "strikepercentage")):
            val_str = f"{val:.2f}"
        else:
            val_str = str(int(val)) if float(val).is_integer() else f"{val:.2f}"
        stat = val_str + " " + STAT_LABEL
        glow_text(cards, (x1 - pad - 10, mid), stat, f_stat, GOLD, GOLD,
                  blur=stat_blur, passes=1, anchor="rm")

        # First name over last name, white on a gold bloom. anchor="la" pins the
        # ASCENDER line, which is identical for every string, so the two columns
        # stay in register with each other.
        name_x = hx + BOX + pad
        first, last = split_name(name)
        if first:
            top = mid + name_dy
            glow_text(cards, (name_x, top), first, f_name, WHITE, GOLD,
                      blur=name_blur, passes=1, anchor="la")
            glow_text(cards, (name_x, top + step), last, f_name, WHITE, GOLD,
                      blur=name_blur, passes=1, anchor="la")
        else:
            glow_text(cards, (name_x, mid), last, f_name, WHITE, GOLD,
                      blur=name_blur, passes=1, anchor="lm")

    for i in range(5):
        y = i * (CARD_H + GAP)
        draw_column(i, y, al_hitters, 0, half_w)
        draw_column(i, y, nl_hitters, half_w, header_w)

    # -- Combine --------------------------------------------------------
    # v2_2_0: ranked bar panel over the whole qualified population.
    al_q, nl_q = get_qualified()
    print("[LEADERS] qualified population: AL " + str(len(al_q)) +
          ", NL " + str(len(nl_q)))
    bars = build_player_bars(header_w, al_q, nl_q, al_hitters, nl_hitters)
    cards_h = CARD_H * 5 + GAP * 4
    total_h = header_h + 20 + row_h + 20 + cards_h + 20 + bars.height + 40
    canvas = Image.new("RGBA", (header_w, total_h), (8, 12, 22, 255))
    canvas.alpha_composite(header, (0, 0))
    canvas.alpha_composite(row, (0, header_h + 20))
    canvas.alpha_composite(cards, (0, header_h + 20 + row_h + 20))
    canvas.alpha_composite(bars, (0, header_h + 20 + row_h + 20 + cards_h + 20))
    out = Path(os.environ.get("ABET_LEADERS_OUTDIR", str(
        Path(r"D:\abet_swarm\mlb-leaders-dev") / f"proof_player_{STAT_GROUP}_v1_5_0")))
    out.mkdir(parents=True, exist_ok=True)
    fname = sys.argv[5] if len(sys.argv) > 5 else "header_logo_desc_half_v150.png"
    path = out / fname
    canvas.convert("RGB").save(path)
    return path


if __name__ == "__main__":
    print("Done", render())
