"""Team and league logo loading plus the chart header renderer."""

import os
import re
import sys
from io import BytesIO
from pathlib import Path

from .config import PROJECT_ROOT, SCRIPTS_DIR, TEAM_ABBR, _session
from .log import log_warn
from abet_book_logos import get_book_logo


# ==========================================================================
# TEAM LOGO UTILITIES FOR CHARTS
# ==========================================================================
_logo_utils_loaded = False
_logo_cache_mpl = {}  # {team_name: matplotlib-compatible image array or None}


def _ensure_logo_utils():
    """Lazy-load logo utilities from mlb_daily.py."""
    global _logo_utils_loaded
    if _logo_utils_loaded:
        return
    try:
        _script_dir = SCRIPTS_DIR
        if str(_script_dir) not in sys.path:
            sys.path.insert(0, str(_script_dir))
        _logo_utils_loaded = True
    except Exception:
        pass


# Team logos resolve straight off TEAM_ABBR against ESPN's per-league CDN, exactly as
# the NBA/NHL monitors do. The previous implementation resolved team ids through
# mlb_daily.TEAM_THEMES (MLB-only table) and Supabase (PAUSED), which returned None
# for every team. ESPN's URL path segment IS its own abbreviation; for 2 MLB teams
# that is NOT the value in TEAM_ABBR, so they are overridden below.
ESPN_NHL_LOGO = "https://a.espncdn.com/i/teamlogos/nhl/500/{abbr}.png"

ESPN_ABBR_OVERRIDE = {
    "Los Angeles Kings": "la",
    "San Jose Sharks": "sj",
    "Tampa Bay Lightning": "tb",}


def _get_team_logo_for_chart(team_name: str, size: int = 40):
    """Return an RGBA ndarray for matplotlib, or None. Never raises.

    Cached per team_name for the life of the process - a chart run draws the same
    handful of teams repeatedly and each miss is an HTTP round trip. A None result is
    cached too, so a dead team never re-fetches every panel.
    """
    if team_name in _logo_cache_mpl:
        return _logo_cache_mpl[team_name]

    logo = None
    try:
        abbr = ESPN_ABBR_OVERRIDE.get(team_name) or TEAM_ABBR.get(team_name)
        if abbr:
            import numpy as np
            from PIL import Image
            url = ESPN_NHL_LOGO.format(abbr=abbr.lower())
            r = _session.get(url, timeout=8)
            # Verify it is actually an image before trusting it. ESPN answers 200 with
            # an HTML error page for an unknown abbreviation, which would otherwise be
            # embedded as a broken smear in the title band.
            if r.status_code == 200 and len(r.content) > 1000:
                im = Image.open(BytesIO(r.content)).convert("RGBA")
                im = im.resize((size, size), Image.LANCZOS)
                logo = np.array(im)
            else:
                log_warn(f"Logo fetch for {team_name} ({abbr}): "
                         f"HTTP {r.status_code}, {len(r.content)} bytes")
    except Exception as e:
        log_warn(f"Logo load failed for {team_name}: {e}")

    _logo_cache_mpl[team_name] = logo
    return logo




# League logo for THIS monitor's sport, loaded lazily from assets/<league>_logo.png.
# The filename used to be hardcoded to "mlb_logo.png" in all four league monitors, so
# NBA and NHL rendered the MLB badge and NFL rendered no logo at all (no assets/ dir).
_LEAGUE_SLUG = "NHL"
_LEAGUE_LOGO = None
_LEAGUE_LOGO_LEAGUE = None


def _get_league_logo():
    """Return this sport's league logo cropped to its opaque ink (no transparent padding).

    The natural aspect ratio is preserved. NFL/NBA/NHL marks are portrait, so the old
    forced resize to a fixed 269x142 canvas stretched them badly. The header scales by
    height and derives width from the measured extent, so no resize is needed here.
    """
    global _LEAGUE_LOGO, _LEAGUE_LOGO_LEAGUE
    if _LEAGUE_LOGO is not None and _LEAGUE_LOGO_LEAGUE == _LEAGUE_SLUG:
        return _LEAGUE_LOGO
    _LEAGUE_LOGO = False
    _LEAGUE_LOGO_LEAGUE = _LEAGUE_SLUG
    try:
        import os
        from pathlib import Path
        import numpy as np
        from PIL import Image
        fname = "%s_logo.png" % _LEAGUE_SLUG.lower()
        # Candidate asset roots, in order. A monitor can live in a scripts/ subdir
        # (HF Space: <repo>/scripts/x.py, so parent.parent IS the repo) or at a repo
        # root (the NFL GitHub Actions lane: <repo>/x.py, so parent IS the repo).
        # Checking only parent.parent made the NFL lane miss assets/ entirely.
        cands = []
        base = os.environ.get("ABET_BASE_DIR")
        if base:
            cands.append(Path(base))
        cands.append(PROJECT_ROOT)
        cands.append(SCRIPTS_DIR)
        p = None
        for c in cands:
            cand = c / "assets" / fname
            if cand.exists():
                p = cand
                break
        if p is None:
            log_warn(f"League logo asset missing: {fname} (looked in "
                     + ", ".join(str(c / "assets") for c in cands) + ")")
            return _LEAGUE_LOGO
        img = Image.open(p).convert("RGBA")
        ys, xs = np.where(np.array(img)[..., 3] > 8)
        if len(xs) == 0:
            log_warn(f"League logo has no opaque pixels: {fname}")
            return _LEAGUE_LOGO
        ink = img.crop((int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1))
        _LEAGUE_LOGO = np.array(ink)
    except Exception as e:
        log_warn(f"League logo load failed ({_LEAGUE_SLUG}): {e}")
    return _LEAGUE_LOGO

def _add_logo_title(fig, away_team: str, home_team: str, title_text: str, game_time: str,
                     legend_handles=None, legend_labels=None):
    """Borderless header: MLB logo LEFT, team logos CENTERED, date/time stacked RIGHT.

    No boxes, no pills, no band spines - just the elements on the band background.
    Element sizes are MEASURED on a throwaway probe axes built with the band's exact
    geometry, then discarded: matplotlib's rendered extent does not match the analytic
    arr*zoom*(dpi/72) formula, and measuring on the real band leaves stray artists
    behind. Because the probe matches the band, measured px widths convert straight to
    band fractions and every final position is computed once.
    Call AFTER the final plt.tight_layout().
    """
    try:
        from matplotlib.offsetbox import OffsetImage, AnnotationBbox
        from matplotlib.textpath import TextPath
        from matplotlib.font_manager import FontProperties
        import numpy as np
        import re
        league = _LEAGUE_SLUG
        axes = fig.get_axes()
        if not axes:
            return
        left = axes[0].get_position().x0

        BAND_H = 0.13
        BAND_TOP = 0.87
        PAD_PX = 12.0
        GAP_PX = 14.0
        STACK_GAP_PX = 3.0
        GOLD = '#FFD700'

        fig_w, fig_h, dpi = fig.get_figwidth(), fig.get_figheight(), float(fig.dpi)
        band_w_px = (1.0 - left) * fig_w * dpi
        band_h_px = BAND_H * fig_h * dpi
        pad_x, gap_x = PAD_PX / band_w_px, GAP_PX / band_w_px
        # Right-align the date/time to the CHART's right edge, not the band's: the band
        # spans to the figure edge but the plot area stops short of it.
        pad_fig = 0.0                      # exact alignment to the chart edge
        text_right_b = ((axes[0].get_position().x1 - pad_fig) - left) / (1.0 - left)
        stack_gap = STACK_GAP_PX / band_h_px
        logo_h_b = (BAND_H * fig_h * dpi - 4.0) / band_h_px

        band = fig.add_axes([left, BAND_TOP, 1.0 - left, BAND_H])
        band.set_in_layout(False)
        band.set_xlim(0, 1); band.set_ylim(0, 1)
        band.set_facecolor('#0F1419')
        band.set_xticks([]); band.set_yticks([])
        for side in band.spines.values():
            side.set_visible(False)

        probe = fig.add_axes([left, BAND_TOP, 1.0 - left, BAND_H])
        probe.set_xlim(0, 1); probe.set_ylim(0, 1)
        probe.set_axis_off()
        probe.patch.set_visible(False)

        def measure_logo(arr):
            if not isinstance(arr, np.ndarray) or arr.ndim != 3 or arr.shape[2] != 4:
                return None, 0.0, 0.0
            ys, xs = np.where(arr[..., 3] > 8)
            if len(xs) == 0:
                return None, 0.0, 0.0
            arr = arr[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
            z = (logo_h_b * band_h_px) * 72.0 / (arr.shape[0] * dpi)
            a = AnnotationBbox(OffsetImage(arr, zoom=z), (0, 0.5), frameon=False,
                               xycoords='axes fraction', box_alignment=(0, 0.5), pad=0)
            probe.add_artist(a)
            fig.canvas.draw()
            e = a.get_window_extent()
            a.remove()
            return arr, z, e.width / band_w_px

        def measure_text(txt, fsz):
            t = probe.text(0, 0.5, txt, transform=probe.transAxes, fontsize=fsz,
                           fontweight='bold', ha='left', va='center')
            fig.canvas.draw()
            e = t.get_window_extent()
            w_b, h_b = e.width / band_w_px, e.height / band_h_px
            t.remove()
            return w_b, h_b

        def put_logo(arr, z, x):
            if arr is None:
                return
            a = AnnotationBbox(OffsetImage(arr, zoom=z), (x, 0.5), frameon=False,
                               xycoords='axes fraction', box_alignment=(0, 0.5),
                               pad=0, clip_on=True)
            a.set_clip_path(band.patch)
            band.add_artist(a)

        def font_for(txt, ratio):
            return (logo_h_b * band_h_px * ratio) / max(
                float(TextPath((0, 0), txt, size=1.0).get_extents().height), 1e-6)

        bb_at = TextPath((0, 0), '@', size=1.0,
                         prop=FontProperties(weight='bold')).get_extents()
        fs_at = (logo_h_b * band_h_px * 0.42) / (float(bb_at.height) or 1.0)

        mlb_arr, mlb_z, mlb_w = measure_logo(_get_league_logo())
        away_arr, away_z, away_w = measure_logo(_get_team_logo_for_chart(away_team, size=256))
        home_arr, home_z, home_w = measure_logo(_get_team_logo_for_chart(home_team, size=256))
        at_w, at_h = measure_text('@', fs_at)
        grp_w = away_w + gap_x + at_w + gap_x + home_w

        date_s, time_s = '', ''
        if game_time:
            mm = re.match(r'^\s*(\d{2}/\d{2})\s+(.+?)\s*$', game_time)
            if mm:
                date_s, time_s = mm.group(1), mm.group(2)
            else:
                date_s = game_time

        fs_d = fs_t = None
        d_w = d_h = t_w = t_h = 0.0
        if date_s or time_s:
            fs_d = font_for(date_s or time_s, 0.22)
            fs_t = font_for(time_s or date_s, 0.17)
            # The stack must stay inside the band; shrink both until it does.
            for _ in range(12):
                if date_s:
                    d_w, d_h = measure_text(date_s, fs_d)
                if time_s:
                    t_w, t_h = measure_text(time_s, fs_t)
                if (d_h + stack_gap + t_h) <= 0.92 or fs_d <= 6.0:
                    break
                fs_d *= 0.92
                fs_t *= 0.92
        stack_h = d_h + stack_gap + t_h
        y_date = 0.5 + (stack_h - d_h) / 2.0
        y_time = 0.5 - stack_h / 2.0 + t_h / 2.0
        text_left = text_right_b - max(d_w, t_w)
        legend_left = None
        legend_w = 0.0
        _books = []
        _avg_color = None
        _fair_color = None
        _avg_label = 'AVG'
        _fair_label = 'FAIR'
        _color_by_label = {}
        for _h, _l in zip(legend_handles or [], legend_labels or []):
            try:
                _c = _h.get_color()
            except Exception:
                try:
                    _c = _h.get_facecolor()[0]
                except Exception:
                    _c = '#CBD5E1'
            _color_by_label[_l] = _c
        for _lab in legend_labels or []:
            _c = _color_by_label.get(_lab, '#CBD5E1')
            if _lab.startswith('AVERAGE'):
                _avg_color = _c
                _m = re.search(r'(\d+/\d+)', _lab)
                _avg_label = f'AVG {_m.group(1)}' if _m else 'AVG'
                continue
            if _lab.startswith('FAIR'):
                _fair_color = _c
                _m = re.search(r'(\d+/\d+)', _lab)
                _fair_label = f'FAIR {_m.group(1)}' if _m else 'FAIR'
                continue
            if len(_books) >= 10:
                continue
            _books.append((_lab, get_book_logo(_lab, 22), _c))
        _cell_w_px = 42.0
        _cell_gap_px = 5.0
        _tile_h_px = 27.0
        _row_gap_px = 4.0
        _rows = 2 if len(_books) > 5 else 1
        _grid_w_px = 5.0 * _cell_w_px + 4.0 * _cell_gap_px
        _avail_px = (text_left - gap_x - (pad_x + mlb_w + gap_x)) * band_w_px
        _scale = min(1.0, max(0.55, _avail_px / max(_grid_w_px, 1.0)))
        legend_w = _grid_w_px * _scale / band_w_px
        legend_left = max(text_left - gap_x - legend_w, pad_x + mlb_w + gap_x)
        if legend_left >= text_left - gap_x:
            legend_left = None

        mlb_x = pad_x
        put_logo(mlb_arr, mlb_z, mlb_x)

        if away_arr is not None:
            avail_l = mlb_x + mlb_w + gap_x
            avail_r = (legend_left - gap_x) if legend_left is not None else (text_left - gap_x)
            if avail_r <= avail_l:
                avail_r = text_left - gap_x
                legend_left = None
            gx = max((avail_l + avail_r) / 2.0 - grp_w / 2.0, avail_l)
            put_logo(away_arr, away_z, gx)
            band.text(gx + away_w + gap_x, 0.5, '@', transform=band.transAxes,
                      fontsize=fs_at, color='#9CA3AF', fontweight='bold',
                      ha='left', va='center', clip_on=True)
            put_logo(home_arr, home_z, gx + away_w + gap_x + at_w + gap_x)

        if legend_left is not None and _books:
            from matplotlib.patches import FancyBboxPatch
            _cw = (_cell_w_px * _scale) / band_w_px
            _cg = (_cell_gap_px * _scale) / band_w_px
            _th = (_tile_h_px * _scale) / band_h_px
            _rg = (_row_gap_px * _scale) / band_h_px
            _tw = ((_cell_w_px - 4.0) * _scale) / band_w_px
            _top = 0.5 + ((_rows * _th) + ((_rows - 1) * _rg)) / 2.0
            for _idx, (_lab, _arr, _clr) in enumerate(_books):
                _row = _idx // 5
                _col = _idx % 5
                _x = legend_left + _col * (_cw + _cg)
                _y = _top - _row * (_th + _rg) - _th
                band.add_patch(FancyBboxPatch(
                    (_x, _y), _tw, _th,
                    boxstyle='round,pad=0,rounding_size=0.01',
                    facecolor='none', edgecolor=_clr, linewidth=1.4,
                    transform=band.transAxes, clip_on=True))
                if _arr is not None:
                    _lh = 19.0 * _scale
                    _lw = _arr.shape[1] / _arr.shape[0] * _lh
                    _maxw = (_cell_w_px - 8.0) * _scale
                    if _lw > _maxw:
                        _lh *= _maxw / _lw
                    _z = _lh * 72.0 / (_arr.shape[0] * fig.dpi)
                    _ab = AnnotationBbox(OffsetImage(_arr, zoom=_z),
                                         (_x + _tw / 2.0, _y + _th * 0.54), frameon=False,
                                         xycoords='axes fraction', box_alignment=(0.5, 0.5), pad=0)
                    _ab.set_clip_path(band.patch)
                    band.add_artist(_ab)
                else:
                    band.text(_x + _tw / 2.0, _y + _th * 0.58, _lab[:7],
                              transform=band.transAxes, fontsize=5.0 * _scale,
                              color='#E5E7EB', ha='center', va='center', clip_on=True)
            _avg_y = _top - _rows * _th - ((_rows - 1) * _rg) - 7.0 * _scale / band_h_px
            _key_x = legend_left
            for _key_label, _key_color, _key_style in ((_avg_label, _avg_color, '--'), (_fair_label, _fair_color, (0, (1, 2)))):
                if _key_color is None:
                    continue
                _key_x1 = _key_x + 45.0 * _scale / band_w_px
                band.plot([_key_x, _key_x1], [_avg_y, _avg_y], color=_key_color,
                          linestyle=_key_style, linewidth=3.0 * _scale,
                          transform=band.transAxes, clip_on=True, zorder=5)
                band.text(_key_x1 + 4.0 * _scale / band_w_px, _avg_y, _key_label,
                          transform=band.transAxes, fontsize=7.0 * _scale,
                          color=GOLD if _key_label.startswith('AVG') else '#00E5FF',
                          fontweight='bold', ha='left', va='center', clip_on=True)
                _key_x = _key_x1 + 82.0 * _scale / band_w_px

        if date_s:
            band.text(text_right_b, y_date, date_s, transform=band.transAxes,
                      fontsize=fs_d, color=GOLD, fontweight='bold',
                      ha='right', va='center', clip_on=True)
        if time_s:
            band.text(text_right_b, y_time, time_s, transform=band.transAxes,
                      fontsize=fs_t, color='#9CA3AF', fontweight='bold',
                      ha='right', va='center', clip_on=True)
        probe.remove()
    except Exception as e:
        log_warn(f"Logo title failed: {e}")
