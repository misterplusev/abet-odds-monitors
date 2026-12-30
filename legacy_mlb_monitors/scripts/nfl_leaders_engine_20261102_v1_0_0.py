"""NFL season-leader poster renderer: ranked cards + a distribution histogram.

One poster per (scope, category), the NFL sibling of the MLB team/player leader
graphics: measured canvas, Carolina-blue cards with gold borders, AFC/NFC band,
and a bottom panel that shows the SHAPE of the distribution (binned, stacked by
conference, with mean / median / std-dev and a labelled axis floor).

CLI:  python nfl_leaders_engine.py <category> [--scope team|player] [--group G]
                                   [--outdir DIR] [--filename NAME]
"""
from __future__ import annotations

import argparse
import hashlib
import math
import os
import statistics
import sys
import urllib.request
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nfl_leaders_common_20261102_v1_0_0 as C  # noqa: E402

SCALE = 1.5
CARD_H = int(100 * SCALE)
BOX = int(80 * SCALE)
GAP = int(15 * SCALE)
NAME_PX = int(CARD_H * 0.42)
LIMIT_TEAM = C.TEAMS_PER_CONF
LIMIT_PLAYER = 5
# A "leaders" poster needs a field to lead. Rare events (safeties, 2-pt
# conversions, blocked kicks) leave one or two entries, which is a truthful but
# useless graphic - the same class MLB's renderer refuses with NO DATA.
MIN_RANKED = int(os.environ.get("NFL_LEADERS_MIN_RANKED", "6"))
PANEL_H = 1500
CARD_BG = (84, 110, 154)
AXIS_TXT = (176, 192, 214)
GRID = (30, 40, 58)

IMG_CACHE = C._CACHE_DIR / "img"
IMG_CACHE.mkdir(parents=True, exist_ok=True)

# Real conference marks (Wikimedia Commons, transparent PNG). ESPN carries the
# league shield but no AFC/NFC artwork, and a coloured chip is not a logo.
CONF_LOGO = {
    "AFC": "https://thumb.wikimedia.org/wikipedia/commons/thumb/7/7a/"
           "American_Football_Conference_logo.svg/500px-American_Football_Conference_logo.svg.png",
    "NFC": "https://thumb.wikimedia.org/wikipedia/commons/thumb/6/6f/"
           "National_Football_Conference_logo.svg/500px-National_Football_Conference_logo.svg.png",
}


# A Space that cannot reach an image CDN would otherwise spend 45 s per URL: ten
# headshots per player poster means a poster every ~8 minutes and a sweep that
# looks hung. Fail fast, and after enough consecutive failures stop trying for the
# rest of the run (the poster renders with placeholders, loudly).
_IMG_TIMEOUT = float(os.environ.get("NFL_LEADERS_IMG_TIMEOUT", "10"))
_IMG_FAIL_LIMIT = int(os.environ.get("NFL_LEADERS_IMG_FAIL_LIMIT", "24"))
_img_failures = 0
_img_disabled = False


def _img_state() -> tuple[int, bool]:
    return _img_failures, _img_disabled


def fetch_image(url: str, size: int, circular: bool = False, contain: bool = False) -> Image.Image | None:
    global _img_failures, _img_disabled
    if not url or _img_disabled:
        return None
    key = hashlib.sha1(f"{url}|{size}|{circular}|{contain}".encode()).hexdigest()[:24]
    path = IMG_CACHE / f"{key}.png"
    try:
        if path.exists():
            img = Image.open(path).convert("RGBA")
        else:
            with urllib.request.urlopen(urllib.request.Request(url, headers=C.UA), timeout=_IMG_TIMEOUT) as response:
                payload = response.read()
            tmp = IMG_CACHE / f"{key}.raw"
            tmp.write_bytes(payload)
            img = Image.open(tmp).convert("RGBA")
            img.save(path)
            tmp.unlink(missing_ok=True)
        if contain:
            img.thumbnail((size, size), Image.LANCZOS)
        else:
            img = img.resize((size, size), Image.LANCZOS)
        if circular:
            # MULTIPLY the existing alpha, never replace it. NFL headshots are
            # already transparent cutouts; putalpha() threw that alpha away and
            # painted the background opaque black inside the circle.
            mask = Image.new("L", (size * 4, size * 4), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
            mask = mask.resize((img.size[0], img.size[1]), Image.LANCZOS)
            img.putalpha(ImageChops.multiply(img.getchannel("A"), mask))
        _img_failures = 0
        return img
    except Exception:
        _img_failures += 1
        if _img_failures >= _IMG_FAIL_LIMIT and not _img_disabled:
            _img_disabled = True
            print(f"[NFL-LEADERS WARN] {_img_failures} consecutive image fetches failed - "
                  f"rendering WITHOUT logos/headshots for the rest of this run", flush=True)
        return None


def glow_text(img, xy, text, font, fill, glow, blur=6.0, anchor="la"):
    """Blur a single-channel mask, colour it after - avoids premultiplied-alpha halo."""
    probe = ImageDraw.Draw(img)
    bbox = probe.textbbox(xy, text, font=font, anchor=anchor)
    m = int(blur * 3) + 4
    x0, y0 = bbox[0] - m, bbox[1] - m
    x1, y1 = bbox[2] + m, bbox[3] + m
    if x1 <= x0 or y1 <= y0:
        return
    tile = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
    ImageDraw.Draw(tile).text((xy[0] - x0, xy[1] - y0), text, font=font,
                              fill=(255, 255, 255, 255), anchor=anchor)
    alpha = tile.split()[3].filter(ImageFilter.GaussianBlur(blur))
    halo = Image.new("RGBA", tile.size, tuple(glow) + (0,))
    halo.putalpha(alpha)
    img.alpha_composite(halo, (x0, y0))
    ImageDraw.Draw(img).text(xy, text, font=font, fill=fill, anchor=anchor)


def nice_step(span: float, target_bins: int) -> float:
    """Bin width off the 1 / 2 / 2.5 / 5 x 10^k ladder, so edges are readable."""
    if span <= 0:
        return 1.0
    raw = span / max(1, target_bins)
    mag = 10.0 ** math.floor(math.log10(raw)) if raw > 0 else 1.0
    for mult in (1, 2, 2.5, 5, 10):
        if raw <= mult * mag:
            return mult * mag
    return 10 * mag


def split_name(full: str) -> tuple[str, str]:
    suffixes = {"JR.", "JR", "SR.", "SR", "II", "III", "IV", "V"}
    parts = str(full).split()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return "", parts[0]
    if len(parts) > 2 and parts[-1].upper() in suffixes:
        return " ".join(parts[:-2]), f"{parts[-2]} {parts[-1]}"
    return " ".join(parts[:-1]), parts[-1]


def build_ranked_bars(width: int, rows: list[dict], scope: str, meta: dict, height: int = PANEL_H) -> Image.Image:
    """One bar per entity IN RANKING ORDER, coloured by conference.

    This is the MLB panel, not a histogram: a histogram throws away the ranking,
    which is the whole point of the rows above. Bars run 1..N across BOTH
    conferences combined, so where AFC and NFC interleave is itself readable.
    Value on top of each bar, team logo beneath (team posters), MEAN solid,
    MEDIAN dashed and the +/-1 sigma band shaded behind the bars. The axis floor
    is a round number just below the best value and is LABELLED, so no gap is
    silently hidden and no width is wasted on dead space.
    """
    img = Image.new("RGBA", (width, height), (8, 12, 22, 255))
    draw = ImageDraw.Draw(img)
    if not rows:
        return img
    fmt = meta.get("fmt", "i0")
    values = [row["value"] for row in rows]
    n = len(values)
    vmin, vmax = min(values), max(values)
    integral = all(float(v).is_integer() for v in values)
    mean = statistics.fmean(values)
    median = statistics.median(values)
    stdev = statistics.pstdev(values) if n > 1 else 0.0

    f_title = ImageFont.truetype(C.F_BOLD, 82)
    f_stat = ImageFont.truetype(C.F_BOLD, 54)
    f_lab = ImageFont.truetype(C.F_BOLD, 38)
    f_val = ImageFont.truetype(C.F_BOLD, 34)
    f_leg = ImageFont.truetype(C.F_BOLD, 38)

    noun = "TEAMS" if scope == "team" else "QUALIFIED PLAYERS"
    glow_text(img, (width // 2, 40), f"{n} {noun} RANKED", f_title, C.GOLD, C.GOLD,
              blur=8.0, anchor="mt")

    parts = [("MEAN", C.fmt_val(mean, fmt)), ("MEDIAN", C.fmt_val(median, fmt)),
             ("STD DEV", C.fmt_val(stdev, fmt) if stdev else "0")]
    widths = [(k, v, draw.textbbox((0, 0), f"{k}  {v}", font=f_stat)[2]) for k, v in parts]
    total = sum(w for _k, _v, w in widths) + 90 * (len(widths) - 1)
    x = (width - total) // 2
    for key, value, w in widths:
        draw.text((x, 168), key + " ", font=f_stat, fill=AXIS_TXT, anchor="lt")
        kw = draw.textbbox((0, 0), key + " ", font=f_stat)[2]
        draw.text((x + kw, 168), value, font=f_stat, fill=C.WHITE, anchor="lt")
        x += w + 90

    left, right = 210, width - 200
    top, bottom = 340, height - 300
    plot_h = bottom - top

    if vmax <= vmin:
        step_guess = max(1.0, abs(vmax) * 0.1)
        floor = max(0.0, vmin - step_guess)
    else:
        step_guess = nice_step(vmax - vmin, 6)
        floor = max(0.0, math.floor(vmin / step_guess) * step_guess)
        if floor >= vmin:
            floor = max(0.0, floor - step_guess)
    topv = vmax + (vmax - floor) * 0.08
    if topv <= floor:
        topv = floor + 1

    def ypx(value):
        return bottom - int(plot_h * (value - floor) / max(topv - floor, 1e-9))

    band = Image.new("RGBA", img.size, (0, 0, 0, 0))
    band_draw = ImageDraw.Draw(band)
    if stdev:
        band_draw.rectangle([left, ypx(mean + stdev), right, ypx(mean - stdev)],
                            fill=(253, 181, 21, 22))
        img.alpha_composite(band)

    slot = (right - left) / n
    bar_w = max(4, int(slot * 0.70))
    top_names = {row["id"] for row in rows[: 5 * len(C.CONF_ORDER)] if row["conference"]}

    for i, row in enumerate(rows):
        bx = int(left + i * slot + (slot - bar_w) / 2)
        y = ypx(row["value"])
        if scope == "team" or row["id"] in top_names:
            colour = tuple(C.CONF_FILL[row["conference"]] if row["conference"] in C.CONF_FILL
                           else (111, 183, 255))
        else:
            colour = (74, 88, 110)
        # A near-zero bar must still be visible; otherwise a field with one
        # dominant leader reads as a gap where the tail actually is.
        y = min(y, bottom - 4)
        draw.rectangle([bx, y, bx + bar_w, bottom], fill=colour + (240,),
                       outline=(226, 238, 250, 255), width=1)
        if slot >= 46:
            draw.text((bx + bar_w / 2, y - 10), C.fmt_val(row["value"], fmt),
                      font=f_val, fill=C.WHITE, anchor="mb")
        if scope == "team" and slot >= 62:
            logo = fetch_image((C.team_meta().get(row["team"]) or ["", "", "", ""])[3], 62)
            if logo:
                img.alpha_composite(logo, (int(bx + bar_w / 2 - 31), bottom + 24))

    grid_step = nice_step(topv - floor, 6)
    if integral:
        grid_step = max(1.0, float(round(grid_step)))
    tick = math.ceil(floor / grid_step) * grid_step
    while tick <= topv + 1e-9:
        gy = ypx(tick)
        if top <= gy <= bottom:
            draw.line([(left, gy), (right, gy)], fill=GRID, width=2)
            draw.text((left - 22, gy), C.fmt_val(tick, fmt), font=f_lab, fill=AXIS_TXT, anchor="rm")
        tick += grid_step

    draw.line([(left, bottom), (right, bottom)], fill=C.WHITE, width=3)
    if floor > 0:
        draw.text((left, height - 60), f"axis starts at {C.fmt_val(floor, fmt)}, not zero",
                  font=f_lab, fill=AXIS_TXT, anchor="lm")
    draw.text((left, height - 108), "BEST", font=f_lab, fill=C.GOLD, anchor="lm")
    draw.text((right, height - 108), "WORST", font=f_lab, fill=C.GOLD, anchor="rm")

    if stdev:
        draw.line([(left, ypx(median)), (right, ypx(median))], fill=(111, 183, 255, 255), width=3)
    draw.line([(left, ypx(mean)), (right, ypx(mean))], fill=C.WHITE, width=4)
    # Opposite ends: mean and median are often a few pixels apart vertically, and
    # stacking both labels on the right made them unreadable (MLB hit the same bug).
    draw.text((left + 10, ypx(mean) - 10), "mean", font=f_lab, fill=C.WHITE, anchor="lb")
    if stdev:
        draw.text((right, ypx(median) + 14), "median", font=f_lab, fill=(111, 183, 255), anchor="rt")

    lx = right
    for conf in reversed(C.CONF_ORDER):
        box = draw.textbbox((0, 0), conf, font=f_leg)[2]
        draw.text((lx, 205), conf, font=f_leg, fill=C.WHITE, anchor="rt")
        draw.rectangle([lx - box - 16, 193, lx - box - 8, 227], fill=tuple(C.CONF_FILL[conf]) + (255,))
        lx -= box + 96
    draw.text(((left + right) // 2, height - 60), str(meta.get("label") or "").upper(),
              font=f_lab, fill=AXIS_TXT, anchor="mt")
    return img


def render(scope: str, category: str, outdir: Path, filename: str | None = None) -> Path:
    meta = C.stat_meta(scope, category)
    if not meta:
        raise SystemExit(f"[NFL-LEADERS] unknown {scope} category: {category}")
    rows = C.entries(scope, category)
    if not rows:
        raise SystemExit(f"[NFL-LEADERS] NO DATA for {scope}/{category}")
    if len(rows) < MIN_RANKED:
        raise SystemExit(f"[NFL-LEADERS] NO DATA for {scope}/{category}: only "
                         f"{len(rows)} entity(s), needs {MIN_RANKED}")

    limit = LIMIT_TEAM if scope == "team" else LIMIT_PLAYER
    by_conf = C.split_conferences(rows)
    shown = {conf: by_conf[conf][:limit] for conf in C.CONF_ORDER}
    drawn = min(limit, max(len(shown["AFC"]), len(shown["NFC"])))
    if drawn == 0:
        raise SystemExit(f"[NFL-LEADERS] NO DATA for {scope}/{category}")
    label = str(meta.get("label") or category).upper()

    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    pad = CARD_H // 8
    f_rank = ImageFont.truetype(C.F_BOLD, int(CARD_H * 0.34))
    f_name = ImageFont.truetype(C.F_BOLD, NAME_PX)
    f_stat = ImageFont.truetype(C.F_BOLD, NAME_PX)

    def display_name(entry):
        return entry["name"]

    stat_strings = [C.fmt_val(e["value"], meta.get("fmt", "i0")) for e in rows]
    widest_stat = max(probe.textbbox((0, 0), s, font=f_stat)[2] for s in stat_strings)
    rank_w = probe.textbbox((0, 0), "16.", font=f_rank)[2]
    name_need = max(
        probe.textbbox((0, 0), display_name(e), font=f_name)[2] for e in rows
    )
    halo = int(NAME_PX * 0.09 * 2)
    per_card = pad + rank_w + pad + BOX + pad + name_need + halo + pad + widest_stat + pad + 10

    logo = fetch_image("https://a.espncdn.com/i/teamlogos/leagues/500/nfl.png", 190)
    if logo is None:
        logo = Image.new("RGBA", (190, 190), (0, 0, 0, 0))
    logo_w, logo_h = logo.size
    title_px = int(logo_h * 0.70)
    f_title = ImageFont.truetype(C.F_BOLD, title_px)
    f_desc = ImageFont.truetype(C.F_BLACK, int(logo_h * 0.25))
    title_blur = title_px * 0.06
    title = f"{label} LEADERS"
    desc = C.describe(scope, rows, limit)
    w_title = probe.textbbox((0, 0), title, font=f_title)[2]
    w_desc = probe.textbbox((0, 0), desc, font=f_desc)[2]
    h_title = probe.textbbox((0, 0), title, font=f_title)[3]
    h_desc = probe.textbbox((0, 0), desc, font=f_desc)[3]
    natural = logo_w + 20 + max(w_title, w_desc) + 40 + int(title_blur * 2)
    width = max(natural, per_card * 2)

    header_h = max(logo_h, int(title_blur) + h_title + 25 + h_desc + 20)
    header = Image.new("RGBA", (width, header_h), (8, 12, 22, 255))
    dh = ImageDraw.Draw(header)
    group_w = logo_w + 20 + max(w_title, w_desc) + 40
    gx = (width - group_w) // 2
    header.alpha_composite(logo, (gx, 0))
    tx = gx + logo_w + 40
    glow_text(header, (tx, int(title_blur)), title, f_title, C.GOLD, C.GOLD, blur=title_blur)
    dh.text((tx, int(title_blur) + h_title + 25), desc, font=f_desc, fill=(180, 190, 210))

    band_h = 280
    band = Image.new("RGBA", (width, band_h), (12, 18, 32, 255))
    db = ImageDraw.Draw(band)
    half = width // 2
    f_conf = ImageFont.truetype(C.F_BOLD, int(band_h * 0.35))
    for i, conf in enumerate(C.CONF_ORDER):
        x0 = i * half
        word = "AMERICAN" if conf == "AFC" else "NATIONAL"
        word_w = db.textbbox((0, 0), word, font=f_conf)[2]
        logo = fetch_image(CONF_LOGO[conf], int(band_h * 0.78), contain=True)
        lw, lh = logo.size if logo else (0, 0)
        gap = 40 if logo else 0
        group_w = lw + gap + word_w
        gx = x0 + (half - group_w) // 2
        if logo:
            band.alpha_composite(logo, (gx, (band_h - lh) // 2))
        dx0 = gx + lw + gap
        for ox, oy in ((2, 2), (-2, -2)):
            db.text((dx0 + ox, band_h // 2 + oy), word, font=f_conf, fill=C.GOLD, anchor="lm")
        db.text((dx0, band_h // 2), word, font=f_conf, fill=C.WHITE, anchor="lm")

    cards_h = CARD_H * drawn + GAP * max(drawn - 1, 0) + 1
    cards = Image.new("RGBA", (width, cards_h), (12, 18, 32, 255))
    dc = ImageDraw.Draw(cards)
    ascent, descent = f_name.getmetrics()
    cap_top = f_name.getbbox("Ag")[1]
    step = ascent + descent - int(NAME_PX * 0.12)
    cap_block = step + (ascent - cap_top)
    name_dy = -(cap_block // 2) - cap_top

    def draw_row(i, y, listing, x0, x1):
        if i >= len(listing):
            return
        entry = listing[i]
        mid = y + CARD_H // 2
        dc.rounded_rectangle([x0 + 10 + 4, y + 4, x1 - 10 + 4, y + CARD_H + 4],
                             radius=20, fill=(0, 0, 0, 80))
        dc.rounded_rectangle([x0 + 10, y, x1 - 10, y + CARD_H], radius=20, fill=CARD_BG)
        dc.rounded_rectangle([x0 + 10, y, x1 - 10, y + CARD_H], radius=20, outline=C.GOLD, width=2)
        rank = f"{i + 1}."
        dc.text((x0 + pad, mid), rank, font=f_rank, fill=C.WHITE, anchor="lm")
        lx = x0 + pad + rank_w + pad
        team_logo = fetch_image((C.team_meta().get(entry["team"]) or ["", "", "", ""])[3], BOX)
        if team_logo:
            cards.alpha_composite(team_logo, (lx, mid - BOX // 2))
        cursor = lx + BOX + pad // 2
        if scope == "player":
            head = fetch_image(entry.get("headshot") or "", BOX, circular=True)
            if head:
                cards.alpha_composite(head, (cursor, mid - BOX // 2))
            else:
                dc.rounded_rectangle([cursor, mid - BOX // 2, cursor + BOX, mid + BOX // 2],
                                     radius=15, outline=(90, 100, 120), width=2)
            cursor += BOX + pad
        stat = C.fmt_val(entry["value"], meta.get("fmt", "i0"))
        glow_text(cards, (x1 - pad - 10, mid), stat, f_stat, C.GOLD, C.GOLD,
                  blur=NAME_PX * 0.09, anchor="rm")
        if scope == "team":
            glow_text(cards, (cursor, mid), entry["name"], f_name, C.WHITE, C.GOLD,
                      blur=NAME_PX * 0.09, anchor="lm")
        else:
            first, last = split_name(entry["name"])
            top = mid + name_dy
            glow_text(cards, (cursor, top), first or last, f_name, C.WHITE, C.GOLD,
                      blur=NAME_PX * 0.09, anchor="la")
            if first:
                glow_text(cards, (cursor, top + step), last, f_name, C.WHITE, C.GOLD,
                          blur=NAME_PX * 0.09, anchor="la")

    for i in range(drawn):
        y = i * (CARD_H + GAP)
        draw_row(i, y, shown["AFC"], 0, half)
        draw_row(i, y, shown["NFC"], half, width)

    histogram = build_ranked_bars(width, rows, scope, meta)
    total_h = header_h + 20 + band_h + 20 + cards_h + 20 + histogram.height + 40
    canvas = Image.new("RGBA", (width, total_h), (8, 12, 22, 255))
    canvas.alpha_composite(header, (0, 0))
    canvas.alpha_composite(band, (0, header_h + 20))
    canvas.alpha_composite(cards, (0, header_h + 20 + band_h + 20))
    canvas.alpha_composite(histogram, (0, header_h + 20 + band_h + 20 + cards_h + 20))

    group_slug = str(meta.get("group", "misc")).lower().replace(" ", "_").replace("&", "and").replace("/", "_")
    name = filename or f"{scope}_{group_slug}_{category}.png"
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / name
    # optimize=True is lossless and matters here: a full 333-category sweep is
    # ~800 MB of PNGs, and the Space keeps up to 150 images per source.
    canvas.convert("RGB").save(path, optimize=True, compress_level=9)
    c_ok = "\033[32m"
    c_dim = "\033[2m"
    c_off = "\033[0m"
    print(f"{c_ok}[NFL-LEADERS  OK]{c_off} {scope}/{category}: {len(rows)} ranked, "
          f"{drawn} per conference, {c_dim}{width}x{total_h}{c_off} -> {path}", flush=True)
    return path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("category")
    ap.add_argument("--scope", default="team", choices=("team", "player"))
    ap.add_argument("--outdir", default=os.environ.get("ABET_LEADERS_OUTDIR", "proof_nfl_leaders"))
    ap.add_argument("--filename", default=None)
    args = ap.parse_args()
    render(args.scope, args.category, Path(args.outdir), args.filename)


if __name__ == "__main__":
    main()



