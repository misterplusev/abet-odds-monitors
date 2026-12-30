#!/usr/bin/env python3
"""[v1_8_0] season-stats fallback; carries the v1_7_0 glow fix.

v1_8_0 - 19 categories return an EMPTY list from /teams/stats/leaders,
which reads exactly like "no data": that endpoint answers only a subset
of stats as leaderCategories. get_from_season_stats() ranks all 30 teams
from /teams/stats?stats=season instead, so team/hitting renders 33/33
rather than skipping 6 categories.

v1_7_0 glow_text premultiplied-alpha fix. Supersedes v1_6_1. The halo is now built by blurring a single-channel
MASK and applying the colour afterwards, instead of blurring coloured
pixels on a transparent-black canvas and handing the premultiplied
result to alpha_composite (which expects straight alpha).

Measured before: R tracked alpha (119->121, 45->47, 5->5) where straight
alpha holds 255. Glow rendered at 29-75% of intended strength and
INVERTED over light content, greying the white MLB logo.

`passes` was reduced to 1 at 5 call sites in the same change - it
existed only to compensate for the weak halo, and it widened the glow
45-60% rather than deepening it as its docstring claimed.
"""
"""MLB TEAM stat-leader card - ranked rows plus a ranked bar chart.

v1_6_1 - the MEAN and MEDIAN rule labels no longer collide. On team home runs
the two land at 144.60 and 145.50, four pixels apart, so both labels drew on
the same line and neither could be read. They now separate vertically with a
leader tick back to their own rule when the rules are within a label height.

v1_6_0 - the bottom panel is a RANKED BAR CHART, not a histogram.

  A histogram answers "how many teams fall between 150 and 160 home runs". That
  throws away the ranking, which is the thing the rows above are entirely about.
  One bar per team in finishing order keeps it, and makes the SHAPE of the race
  visible: a cliff after the top two, or a flat pack with a single outlier,
  reads instantly and disappears the moment values are binned.

  Bars run 1..30 across BOTH leagues combined and are coloured by league, so
  where AL and NL interleave is itself part of what the chart says. Ordering
  respects LOWER_IS_BETTER, so ERA counts up from the best.

  MEAN, MEDIAN and STD DEV are printed in a strip under the title and drawn on
  the plot - mean a solid rule, median dashed, with a shaded +/-1 std dev band
  behind the bars. Each bar carries its value on top and its team logo below.

  Axis honesty: a zero baseline is right for counting stats but flattens rate
  stats like ERA and AVG to within a few percent of one another. When the
  spread is small relative to the values, the floor drops to a round number
  below the minimum AND IS LABELLED ("axis starts at 3.00, not zero") instead
  of being quietly truncated, which would overstate every gap.

v1_5_0 - the panel gets its own palette so it stops competing with the cards.

  v1_4_0 built the histogram out of the card system's own colours: AL bars were
  the exact Carolina blue of the card body (84,110,154), NL bars a muted gold
  sitting right next to the (255,215,0) that already carries every card border,
  every stat value and the header title, and the bar outlines and axis labels
  were that same gold. The panel read as a restatement of the cards rather than
  a different kind of information, and gold stopped meaning "this is the value".

  The panel now owns teal (34,197,214) for AMERICAN and coral (244,114,92) for
  NATIONAL, with near-white bar outlines and slate axis labels. Both hues sit
  opposite gold, hold up on the (8,12,22) ground, and appear nowhere in the card
  system - so gold goes back to meaning only one thing. A ground-coloured rule
  now separates the stacked AL and NL segments.

  Side benefit: the batch gate finds cards by Carolina blue and had to be taught
  to ignore the bottom of the image because the panel used the same colour.
  That collision no longer exists.

v1_4_0 - adds the histogram panel to the BOTTOM of the graphic.

  The ranked rows answer "who leads". The panel underneath answers "by how
  much" - whether the leader is running away with the stat or the pack is
  bunched inside a couple of counts. Both are on one image, so the context
  travels with the ranking instead of arriving as a second attachment.

  AL and NL are STACKED per bin (Carolina blue under muted gold) rather than
  merged, so the panel keeps the two-column identity of the card above it.

  Two things the standalone histogram renderer
  (20260818_180000_MLB_TEAM_HISTOGRAM_RENDERER_v1_0_0.py) got wrong and this
  does not:
    - it used 12 equal-width bins over the raw range, so home-run edges printed
      as 113.0 / 118.6 / 124.2. Bin width now snaps to the 1/2/2.5/5 x 10^k
      ladder and is forced integral when the underlying values are integers.
    - it formatted every axis label "%.1f" regardless of stat, while the cards
      above print .3f for AVG, .2f for ERA and bare integers for counts. Both
      now go through one fmt_val(), lifted to module level.

v1_3_0 - stops the renderer from manufacturing empty graphics.

  1. TWENTY CATEGORIES RETURN NOTHING, AND WERE RENDERED ANYWAY.
     Surveyed all 114 team categories against StatsAPI: 91 return a full 15/15,
     3 are partial, and 20 return ZERO leaders for BOTH leagues - hitting
     airOuts / atBatsPerHomeRun / babip / catchersInterference /
     caughtStealingPercentage / leftOnBase; pitching atBats /
     catchersInterference / caughtStealingPercentage / hitByPitch /
     homeRunsPer9 / outs / runsScoredPer9 / sacBunts / sacFlies /
     strikePercentage / strikes; fielding caughtStealingPercentage / pickoffs /
     triplePlays.
     Earlier revisions drew LIMIT numbered-but-blank cards for these and exited
     0, so the batch driver posted them as finished work. They weigh ~0.31MB
     against ~2.6MB for a real one, which is the tell. The renderer now exits 2
     with an explicit NO DATA message.

  2. PARTIAL CATEGORIES PADDED THEMSELVES WITH BLANKS.
     completeGames has 7 qualifying AL teams and 9 NL; pickoffs 15/14; fielding
     catchersInterference 11/12. Row count is now min(LIMIT, max(al, nl)) and
     draw_column returns BEFORE drawing anything once a league runs out, so no
     empty numbered cards appear.

  3. THE HEADER NO LONGER OVERCLAIMS.
     The description is derived from the rendered row count, so a 9-row
     completeGames card cannot say "ALL 15 TEAMS RANKED".

v1_2_0 fixed team names running through the stat value (widest_line measured
split name pieces while the team card draws one line - understated by up to
421px). v1_1_0 fixed the card layer being hardcoded to 5 rows while the loop
drew 15, which PIL clipped silently.

Unchanged from v1_0_0: CLI signature, endpoint, LOWER logic, value formatting,
Carolina-blue card, 84px white/gold name, 84px gold/gold stat.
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


def fmt_val(val):
    """Format a stat value the way the CARD does.

    v1_4_0: lifted out of draw_column so the histogram axis speaks the same
    language as the rows above it. The stock histogram renderer used a flat
    "%.1f", which printed home-run bins as 113.0 / 118.6 / 124.2 against cards
    reading "171 HR".
    """
    cl = CATEGORY.lower()
    if cl in ("avg", "obp", "slg", "ops", "babip"):
        return f"{val:.3f}"
    if cl in ("era", "whip"):
        return f"{val:.2f}"
    if ("per9" in cl or "per9inn" in cl or "ratio" in cl
            or "percentage" in cl or cl in ("winpercentage", "strikepercentage")):
        return f"{val:.2f}"
    return str(int(val)) if float(val).is_integer() else f"{val:.2f}"


def nice_step(span, target_bins):
    """A bin width off the 1 / 2 / 2.5 / 5 x 10^k ladder, so edges are round.

    Equal-width bins over the raw range give edges nobody can read. This snaps
    the width to a human number, which is what makes the axis legible.
    """
    if span <= 0:
        return 1.0
    raw = span / max(1, target_bins)
    mag = 10.0 ** math.floor(math.log10(raw)) if raw > 0 else 1.0
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag
# Team graphics rank ALL 15 teams per league (not a top-5 subset).
LIMIT = 15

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


def get_team_leaders(season=SEASON, limit=5):
    """Real per-league TEAM leaders from MLB StatsAPI.
    Uses /v1/teams/stats/leaders with group=<STAT_GROUP>. Each row is
    (value, team_name, team_id) -- no player/headshot."""
    out = {}
    for league_id, key in ((103, "al"), (104, "nl")):
        url = ("https://statsapi.mlb.com/api/v1/teams/stats/leaders"
               "?leaderCategories=" + CATEGORY +
               "&season=" + str(season) +
               "&sportId=1&limit=" + str(limit) +
               "&leagueId=" + str(league_id) +
               "&group=" + STAT_GROUP)
        rows = []
        try:
            data = requests.get(url, headers=UA, timeout=45).json()
            for block in data.get("leagueLeaders", []):
                for L in block.get("leaders", []):
                    team = L.get("team", {})
                    try:
                        val = float(L.get("value", 0))
                    except:
                        val = 0.0
                    rows.append((val,
                                 team.get("name", "?"),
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


_LEAGUE_OF_TEAM = None


def _team_leagues():
    """team_id -> league_id (103 AL / 104 NL). Fetched once."""
    global _LEAGUE_OF_TEAM
    if _LEAGUE_OF_TEAM is None:
        _LEAGUE_OF_TEAM = {}
        try:
            j = requests.get(
                "https://statsapi.mlb.com/api/v1/teams?sportId=1&season=" + str(SEASON),
                headers=UA, timeout=45).json()
            for x in j.get("teams", []):
                lid = (x.get("league") or {}).get("id")
                if lid in (103, 104):
                    _LEAGUE_OF_TEAM[x["id"]] = lid
        except Exception as exc:
            print("[LEADERS] team/league map failed: " + str(exc))
    return _LEAGUE_OF_TEAM


def get_from_season_stats(limit):
    """Rank all 30 teams from FULL SEASON STATS, per league.

    Used when /teams/stats/leaders returns nothing for a category. That endpoint
    accepts only a subset of stats as `leaderCategories` and answers with an
    EMPTY LIST for the rest - which reads exactly like "no data" and is why 19
    categories were wrongly recorded as unavailable. The season-stats endpoint
    carries every one of them.
    """
    lg = _team_leagues()
    if not lg:
        return [], []
    url = ("https://statsapi.mlb.com/api/v1/teams/stats?stats=season&group=" +
           STAT_GROUP + "&season=" + str(SEASON) + "&sportIds=1")
    try:
        j = requests.get(url, headers=UA, timeout=60).json()
    except Exception as exc:
        print("[LEADERS] season-stats fetch failed: " + str(exc))
        return [], []
    splits = []
    for blk in j.get("stats", []):
        splits = blk.get("splits", [])
        if splits:
            break
    buckets = {103: [], 104: []}
    for s in splits:
        team = s.get("team", {})
        tid = team.get("id")
        raw = (s.get("stat") or {}).get(CATEGORY)
        if tid not in lg or raw in (None, "", "-", ".---"):
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        buckets[lg[tid]].append((val, team.get("name", "?"), tid))
    out = []
    for league_id in (103, 104):
        rows = sorted(buckets[league_id], key=lambda r: r[0],
                      reverse=not LOWER_IS_BETTER)[:limit]
        out.append(rows)
    print("[LEADERS] season-stats fallback for " + CATEGORY + ": AL " +
          str(len(out[0])) + ", NL " + str(len(out[1])))
    return out[0], out[1]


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


# --- histogram panel -------------------------------------------------------
# v1_5_0 PALETTE SPLIT. v1_4_0 drew the panel in the card system's own colours:
# AL bars were the exact Carolina blue of the card body (84,110,154) and NL bars
# a muted gold too close to the (255,215,0) already carrying every card border,
# every stat value and the header title. On one page that read as the same
# object twice - and it also meant the batch gate, which finds cards by Carolina
# blue, had to be taught to ignore the bottom of the image.
# The panel now owns a palette nothing else uses: teal and coral. Both sit
# opposite gold on the wheel, both hold up on the (8,12,22) ground, and neither
# appears anywhere in the card system.
AL_FILL = (34, 197, 214)      # teal - AMERICAN
NL_FILL = (244, 114, 92)      # coral - NATIONAL
BAR_EDGE = (226, 238, 250)    # near-white bar outline, was GOLD
AXIS_TXT = (176, 192, 214)    # slate axis labels, were GOLD
SEG_LINE = (8, 12, 22)        # ground-coloured split between stacked segments


def build_ranked_bars(width, al_rows, nl_rows, height=1500):
    """One bar per team, ordered by rank, with mean / median / std dev.

    v1_6_0 replaces the binned histogram. A histogram answers "how many teams
    land between 150 and 160 home runs", which throws the ranking away - the
    thing the rows above are entirely about. A ranked bar chart keeps it: every
    team is its own bar in finishing order, so the SHAPE of the ranking shows.
    A cliff after the top two, or a flat pack with one outlier, reads instantly
    here and is invisible once the values have been binned.

    Bars run 1..30 across BOTH leagues combined and are coloured by league, so
    where the AL and NL teams interleave is itself part of what the chart says.
    Ordering respects LOWER_IS_BETTER, so ERA counts up from the best.
    """
    rows = ([(v, n, tid, "AL") for v, n, tid in al_rows]
            + [(v, n, tid, "NL") for v, n, tid in nl_rows])
    img = Image.new("RGBA", (width, height), (8, 12, 22, 255))
    if not rows:
        return img
    rows.sort(key=lambda r: r[0], reverse=not LOWER_IS_BETTER)
    vals = [r[0] for r in rows]

    mean = statistics.fmean(vals)
    median = statistics.median(vals)
    sd = statistics.pstdev(vals) if len(vals) > 1 else 0.0

    d = ImageDraw.Draw(img)
    f_title = ImageFont.truetype(F_BOLD, 82)
    f_stat = ImageFont.truetype(F_BOLD, 54)
    f_lab = ImageFont.truetype(F_BOLD, 40)
    f_val = ImageFont.truetype(F_BOLD, 38)
    f_leg = ImageFont.truetype(F_BOLD, 40)

    glow_text(img, (width // 2, 40), str(len(rows)) + " TEAMS RANKED",
              f_title, GOLD, GOLD, blur=8.0, passes=1, anchor="mt")

    # summary strip - the three numbers spelled out rather than left implicit
    parts = [("MEAN", fmt_val(mean)), ("MEDIAN", fmt_val(median)),
             ("STD DEV", fmt_val(sd) if sd else "0")]
    seg = [(k, v, d.textbbox((0, 0), k + "  " + v, font=f_stat)[2])
           for k, v in parts]
    total = sum(s[2] for s in seg) + 90 * (len(seg) - 1)
    x = (width - total) // 2
    for k, v, w in seg:
        d.text((x, 168), k + " ", font=f_stat, fill=AXIS_TXT, anchor="lt")
        kw = d.textbbox((0, 0), k + " ", font=f_stat)[2]
        d.text((x + kw, 168), v, font=f_stat, fill=WHITE, anchor="lt")
        x += w + 90

    left, right = 170, width - 190
    top, bottom = 300, height - 250
    plot_w, plot_h = right - left, bottom - top

    vmin, vmax = min(vals), max(vals)
    # A zero baseline is honest for counting stats. For rate stats it flattens
    # every bar to within a few percent of the rest and shows nothing, so the
    # floor drops to a round number under the minimum AND IS LABELLED, rather
    # than quietly truncating the axis and overstating the gaps.
    if vmax > 0 and (vmax - vmin) / vmax > 0.35:
        floor = 0.0
    else:
        st = nice_step(vmax - vmin, 5)
        floor = math.floor((vmin - (vmax - vmin) * 0.25) / st) * st
        floor = max(0.0, floor)
    span = (vmax - floor) if vmax > floor else 1.0
    topv = vmax + span * 0.14

    def ypx(v):
        return bottom - int(plot_h * (v - floor) / (topv - floor))

    gstep = nice_step(topv - floor, 5)
    g = math.ceil(floor / gstep) * gstep
    while g <= topv:
        gy = ypx(g)
        if top <= gy <= bottom:
            d.line([(left, gy), (right, gy)], fill=(30, 40, 58), width=2)
            d.text((left - 22, gy), fmt_val(g), font=f_lab, fill=AXIS_TXT,
                   anchor="rm")
        g += gstep

    # +/- 1 std dev band around the mean, behind the bars
    if sd > 0:
        band = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        ImageDraw.Draw(band).rectangle(
            [left, ypx(min(topv, mean + sd)), right,
             ypx(max(floor, mean - sd))], fill=(120, 140, 175, 46))
        img.alpha_composite(band)

    bw = plot_w / len(rows)
    logo_px = int(min(bw - 8, 104))
    for n_i, (v, name, tid, lg) in enumerate(rows):
        x0 = left + n_i * bw + max(3, bw * 0.10)
        x1 = left + (n_i + 1) * bw - max(3, bw * 0.10)
        ytop = ypx(v)
        d.rounded_rectangle([x0, ytop, x1, bottom], radius=8,
                            fill=AL_FILL if lg == "AL" else NL_FILL)
        d.text(((x0 + x1) / 2, ytop - 12), fmt_val(v), font=f_val, fill=WHITE,
               anchor="md")
        if logo_px > 24:
            try:
                li = get_supabase_logo(tid).resize((logo_px, logo_px),
                                                   Image.LANCZOS)
                img.alpha_composite(li, (int((x0 + x1) / 2 - logo_px / 2),
                                         bottom + 16))
            except Exception:
                pass

    # mean solid, median dashed, both labelled at the right edge.
    # v1_6_1: mean and median are usually CLOSE - team home runs came out at
    # 144.60 and 145.50, four pixels apart - so the two labels landed on top of
    # each other and neither was readable. When the rules are within a label
    # height, push the labels apart vertically and tick each one back to its own
    # rule, so the text separates without moving the data.
    my = ypx(mean)
    dy = ypx(median)
    d.line([(left, my), (right, my)], fill=WHITE, width=4)
    for dx in range(left, right, 46):
        d.line([(dx, dy), (min(dx + 26, right), dy)], fill=AXIS_TXT, width=4)

    lab_my, lab_dy = my, dy
    if abs(my - dy) < 52:
        mid_y = (my + dy) / 2
        lab_my, lab_dy = int(mid_y - 30), int(mid_y + 30)
    for ly, ry, txt, col in ((lab_my, my, "MEAN", WHITE),
                             (lab_dy, dy, "MEDIAN", AXIS_TXT)):
        if ly != ry:
            d.line([(right, ry), (right + 12, ly)], fill=col, width=3)
        d.text((right + 18, ly), txt, font=f_lab, fill=col, anchor="lm")

    d.line([(left, bottom), (right, bottom)], fill=WHITE, width=3)
    if floor > 0:
        d.text((left, height - 44), "axis starts at " + fmt_val(floor)
               + ", not zero", font=f_lab, fill=AXIS_TXT, anchor="lm")

    lx = width - 150
    for label, fill in (("NATIONAL", NL_FILL), ("AMERICAN", AL_FILL)):
        tb = d.textbbox((0, 0), label, font=f_leg)
        d.text((lx, 196), label, font=f_leg, fill=WHITE, anchor="rm")
        sw = lx - (tb[2] - tb[0]) - 18
        d.rounded_rectangle([sw - 44, 196 - 20, sw - 6, 196 + 20], radius=8,
                            fill=fill, outline=BAR_EDGE, width=2)
        lx = sw - 74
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
    """Width of the widest team name at `font`, measured AS DRAWN.

    v1_2_0 FIX. This came over from the player renderer, where a name is split
    by split_name() and stacked "First" over "Last" - so measuring the longest
    split PIECE was correct there. The team card draws the whole name on ONE
    line (see draw_column: a single glow_text call with `name`), so measuring
    the pieces understated the requirement badly:

        Cleveland Guardians    split 415px   drawn 836px   -421px
        Washington Nationals   split 477px   drawn 879px   -402px
        St. Louis Cardinals    split 383px   drawn 761px   -378px
        Arizona Diamondbacks   split 598px   drawn 929px   -331px

    need_half is derived from this number, so each column came out ~400px too
    narrow and 15 of the 30 cards ran their name through the stat value.
    Measure the string that is actually rendered.
    """
    if not names:
        return 0
    return max(draw.textbbox((0, 0), str(n), font=font)[2] for n in names)


def render():
    # -- Measure the rows FIRST -----------------------------------------
    # The row states what it needs and the canvas is sized to fit, rather than
    # the row being squeezed into half of whatever width the header happened to
    # be. That is what lets both the name AND the value run at NAME_PX.
    al_hitters, nl_hitters = get_team_leaders(limit=LIMIT)
    if not al_hitters and not nl_hitters:
        # v1_8_0: the leaders endpoint returns an EMPTY LIST (not an error) for
        # categories it does not accept as leaderCategories. 19 of 114 were
        # wrongly recorded as "no StatsAPI data" on that basis. Season stats
        # carry all of them, so try there before giving up.
        al_hitters, nl_hitters = get_from_season_stats(LIMIT)
    print("[LEADERS] AL " + str(len(al_hitters)) + " rows, NL " +
          str(len(nl_hitters)) + " rows")

    # v1_3_0: 20 of the 114 team categories return ZERO leaders from StatsAPI.
    # v1_2_0 and earlier still drew LIMIT empty cards for them and exited 0, so
    # the batch driver treated blank graphics as finished work and posted them.
    ROWS = min(LIMIT, max(len(al_hitters), len(nl_hitters)))
    if ROWS == 0:
        print("[LEADERS] NO DATA for " + CATEGORY + " (group=" + STAT_GROUP +
              ") - StatsAPI returned zero leaders for both leagues. Refusing "
              "to render an empty card.")
        sys.exit(2)
    if ROWS < LIMIT:
        print("[LEADERS] PARTIAL: only " + str(ROWS) + " teams qualify for " +
              CATEGORY + " - rendering " + str(ROWS) + " ranked rows.")
    all_hitters = list(al_hitters) + list(nl_hitters)

    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    pad = CARD_H // 8
    f_rank = ImageFont.truetype(F_BOLD, int(CARD_H * 0.34))
    f_name = ImageFont.truetype(F_BOLD, NAME_PX)
    f_stat = ImageFont.truetype(F_BOLD, NAME_PX)   # same size as the name

    # glow strengths, all relative to the type size so they track SCALE
    name_blur = NAME_PX * 0.09
    stat_blur = NAME_PX * 0.09

    stat_strings = ([str(v) + " " + STAT_LABEL for v, _n, _t in all_hitters]
                    or ["0 " + STAT_LABEL])
    widest_stat = max(probe.textbbox((0, 0), t, font=f_stat)[2]
                      for t in stat_strings)
    rank_probe = probe.textbbox((0, 0), "5.", font=f_rank)
    rank_w_fixed = rank_probe[2] - rank_probe[0]

    # left edge of the name column (team logo only, no headshot for teams)
    name_x_rel = pad + rank_w_fixed + pad + BOX + pad
    name_need = widest_line(probe, [n for _v, n, _t in all_hitters], f_name)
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

    # v1_2_0: this said "PLAYER TOP 5" on a TEAM card listing 15 teams.
    # v1_3_0: derived from ROWS (what was actually drawn), not LIMIT (what was
    # asked for), so a partial category cannot claim a full ranking.
    scope = ("ALL " + str(ROWS)) if ROWS == LIMIT else ("TOP " + str(ROWS))
    desc = ("SEASON " + str(SEASON) + " \u2022 " + scope +
            " TEAMS RANKED \u2022 AL / NL")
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
    # FIX v1_1_0: this layer was sized CARD_H*5 + GAP*4 (1120px) while the loop
    # below draws LIMIT rows. At LIMIT=15 rows 6-15 fell outside the layer and
    # PIL clipped them silently - the poster reserved 4022px, filled 1680px, and
    # left 2342px of empty background. The +1 gives card LIMIT-1 its full 2px
    # bottom border, which was drawn one row out of bounds at every LIMIT.
    cards = Image.new("RGBA",
                      (header_w, CARD_H * ROWS + GAP * (ROWS - 1) + 1),
                      (12, 18, 32, 255))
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
        # v1_3_0: bail BEFORE drawing the card. Previously the rectangle and the
        # rank number were drawn first and the data check came after, so a league
        # with fewer qualifiers (completeGames: AL 7, NL 9) rendered empty
        # numbered cards that read as a rendering failure.
        if i >= len(hitters):
            return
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
        val, name, tid = hitters[i]

        # TEAM LOGO only (no headshot for team graphics). Composited with its
        # OWN alpha intact - no putalpha, which is what produced black boxes.
        img_y = mid - BOX // 2
        lx = x0 + pad + rank_w + pad
        try:
            tl = get_supabase_logo(tid).resize((BOX, BOX), Image.LANCZOS)
            cards.alpha_composite(tl, (lx, img_y))
        except Exception:
            pass

        # Value right-anchored to the card edge, at the SAME size as the name,
        # gold on a gold bloom.
        stat = fmt_val(val) + " " + STAT_LABEL
        glow_text(cards, (x1 - pad - 10, mid), stat, f_stat, GOLD, GOLD,
                  blur=stat_blur, passes=1, anchor="rm")

        # Team name on a single line, white on a gold bloom.
        name_x = lx + BOX + pad
        glow_text(cards, (name_x, mid), name, f_name, WHITE, GOLD,
                  blur=name_blur, passes=1, anchor="lm")

    for i in range(ROWS):
        y = i * (CARD_H + GAP)
        draw_column(i, y, al_hitters, 0, half_w)
        draw_column(i, y, nl_hitters, half_w, header_w)

    # -- Combine --------------------------------------------------------
    # v1_4_0: distribution panel under the ranked rows.
    hist = build_ranked_bars(header_w, al_hitters, nl_hitters)
    cards_h = CARD_H * ROWS + GAP * (ROWS - 1) + 1
    total_h = (header_h + 20 + row_h + 20 + cards_h + 20 + hist.height + 40)
    canvas = Image.new("RGBA", (header_w, total_h), (8, 12, 22, 255))
    canvas.alpha_composite(header, (0, 0))
    canvas.alpha_composite(row, (0, header_h + 20))
    canvas.alpha_composite(cards, (0, header_h + 20 + row_h + 20))
    canvas.alpha_composite(hist, (0, header_h + 20 + row_h + 20 + cards_h + 20))

    # v1_1_0: team renders were landing in the PLAYER proof folder and relying on
    # a "team_" filename prefix to avoid collisions. Give them their own folder.
    # v1_7_1: the OUTPUT DIRECTORY now belongs to the CALLER.
    # v1_7_0 hardcoded proof_team_<group>_v1_1_0 while the batch driver was
    # pointed at proof_team_<group>_v1_7_0. Every render SUCCEEDED and the
    # driver, looking in an empty folder, reported 95 RENDER FAILED - and a
    # new revision silently overwrote the prior revision's proofs.
    out = Path(os.environ.get("ABET_LEADERS_OUTDIR", str(
        Path(r"D:\abet_swarm\mlb-leaders-dev") / f"proof_team_{STAT_GROUP}_v1_1_0")))
    out.mkdir(parents=True, exist_ok=True)
    fname = sys.argv[5] if len(sys.argv) > 5 else "header_logo_desc_half_v150.png"
    path = out / fname
    canvas.convert("RGB").save(path)
    return path


if __name__ == "__main__":
    print("Done", render())
