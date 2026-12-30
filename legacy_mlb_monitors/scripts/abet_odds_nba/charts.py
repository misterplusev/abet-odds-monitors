"""Moneyline, spread and totals movement chart rendering."""

import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

import pandas as pd
import pytz

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.ticker import FuncFormatter

from .config import BOOKMAKER_COLORS, CHARTS_DIR, DB_PATH, SPORTSBOOK_LIMIT_KEYS
from .log import log_error, log_info, log_ok
from .logos import _add_logo_title, _ensure_logo_utils
from .odds_math import abbreviate_team, american_to_decimal


# ==========================================================================
# CHART HELPERS
# ==========================================================================

def _setup_axes(ax):
    """Common dark-theme axis styling."""
    ax.set_facecolor('#1A1F2E')
    ax.tick_params(axis='x', colors='#CCCCCC', which='both')
    ax.tick_params(axis='y', colors='#CCCCCC', which='both')
    for spine in ax.spines.values():
        spine.set_edgecolor('#4A5568')
    ax.grid(True, alpha=0.3, axis='y', color='#4A5568')
    ax.grid(True, alpha=0.1, axis='x', color='#4A5568')


def _format_x_axis(ax, book_df, bottom=False):
    """Tick every captured iteration; label dates gold and times white."""
    if book_df.empty:
        return
    eastern = pytz.timezone('US/Eastern')
    ts = pd.to_datetime(book_df['created_at'].astype(str).str.replace('T', ' ', regex=False).str.slice(0, 19), utc=True)
    unique_ts = ts.dt.floor('min').drop_duplicates().sort_values()
    all_positions = [t.to_pydatetime() for t in unique_ts]
    label_count = min(10, len(all_positions))
    if len(all_positions) > 20:
        label_positions = [all_positions[int(round(i * (len(all_positions) - 1) / (label_count - 1)))]
                           for i in range(label_count)]
    else:
        label_positions = all_positions
    ax.set_xticks(label_positions)
    ax.tick_params(axis='x', which='major', labelbottom=False)
    if bottom:
        for position in label_positions:
            stamp = pd.Timestamp(position).tz_convert(eastern)
            ax.annotate(stamp.strftime('%m/%d'), (position, 0), xycoords=('data', 'axes fraction'),
                        xytext=(-4, -4), textcoords='offset points', rotation=45,
                        rotation_mode='anchor', ha='right', va='top', color='#FFD700', fontsize=7,
                        annotation_clip=False)
            ax.annotate(stamp.strftime('%I:%M%p'), (position, 0), xycoords=('data', 'axes fraction'),
                        xytext=(7, -4), textcoords='offset points', rotation=45,
                        rotation_mode='anchor', ha='right', va='top', color='#FFFFFF', fontsize=7,
                        annotation_clip=False)


def _add_color_legend(fig, handles, labels):
    if not handles or not labels:
        return
    fig.legend(handles, labels, loc='lower center', bbox_to_anchor=(0.5, 0.01),
               ncol=min(6, len(labels)), fontsize=8, frameon=True,
               facecolor='#1A1F2E', edgecolor='#4A5568', labelcolor='#CCCCCC',
               handlelength=2.4, columnspacing=1.2, borderpad=0.4)


def _american_formatter(y, pos):
    """Y-axis formatter: decimal odds → American label."""
    try:
        if y >= 2.0:
            return f"+{int((y-1)*100)}"
        elif y > 1.0:
            return f"{int(-100/(y-1))}"
    except Exception:
        pass
    return ""


def _plot_book_lines(ax, book_df, avg_df, fair_df=None):
    """Plot individual bookmaker lines + average line on an axis.
    Limits (point values) are plotted as dashed lines on a secondary left axis."""
    eastern = pytz.timezone('US/Eastern')

    # Check if we have bet_limit data
    has_limits = False
    if not book_df.empty and 'bet_limit' in book_df.columns:
        _lim = book_df[book_df['bookmaker_key'].isin(SPORTSBOOK_LIMIT_KEYS)]
        pts = _lim['bet_limit'].dropna()
        has_limits = len(pts) > 0 and not pts.isna().all()

    # Secondary axis for limits (left side)
    ax_limits = None
    if has_limits:
        ax_limits = ax.twinx()
        ax_limits.set_autoscaley_on(False)
        ax_limits.yaxis.set_ticks_position('left')
        ax_limits.yaxis.set_label_position('left')
        ax_limits.spines['left'].set_position(('outward', 0))
        ax_limits.spines['right'].set_visible(False)

    # Average line
    if not avg_df.empty:
        avg_df = avg_df.copy()
        avg_df['created_at'] = pd.to_datetime(avg_df['created_at'].astype(str).str.replace('T', ' ', regex=False).str.slice(0, 19), utc=True).dt.tz_convert(eastern)
        avg_df['price_decimal'] = avg_df['price_american'].apply(american_to_decimal)

        match = re.search(r'\((\d+)(?:/(\d+))? books?\)', str(avg_df['bookmaker_title'].iloc[-1]))
        if match and match.group(2):
            avg_label = f'AVERAGE ({match.group(1)}/{match.group(2)} books)'
        else:
            nbooks = int(match.group(1)) if match else None
            noun = 'book' if nbooks == 1 else 'books'
            avg_label = f'AVERAGE ({nbooks} {noun})' if nbooks is not None else 'AVERAGE (? books)'

        if len(avg_df) > 1:
            ax.plot(avg_df['created_at'], avg_df['price_decimal'],
                    label=avg_label, color='#FFD700',
                    linewidth=3.5, linestyle='--', alpha=0.9, zorder=10)
            ax.scatter(avg_df['created_at'].iloc[0], avg_df['price_decimal'].iloc[0],
                       color='#FFD700', s=80, zorder=20, edgecolor='white', linewidth=2, marker='s')
            ax.scatter(avg_df['created_at'].iloc[-1], avg_df['price_decimal'].iloc[-1],
                       color='#FFD700', s=80, zorder=20, edgecolor='yellow', linewidth=2, marker='^')
        else:
            ax.scatter(avg_df['created_at'].iloc[0], avg_df['price_decimal'].iloc[0],
                       label=avg_label, color='#FFD700',
                       s=140, marker='D', edgecolor='white', linewidth=2, zorder=10)

    # No-vig FAIR consensus (per-book de-vig, all complete books)
    if fair_df is not None and not fair_df.empty:
        fair_df = fair_df.copy()
        fair_df['created_at'] = pd.to_datetime(fair_df['created_at'].astype(str).str.replace('T', ' ', regex=False).str.slice(0, 19), utc=True).dt.tz_convert(eastern)
        fair_df['price_decimal'] = fair_df['price_american'].apply(american_to_decimal)
        fair_label = str(fair_df['bookmaker_title'].iloc[-1])
        if len(fair_df) > 1:
            ax.plot(fair_df['created_at'], fair_df['price_decimal'],
                    label=fair_label, color='#00E5FF', linewidth=2.4,
                    linestyle=(0, (1, 2)), zorder=11)
        else:
            ax.scatter(fair_df['created_at'].iloc[0], fair_df['price_decimal'].iloc[0],
                       label=fair_label, color='#00E5FF', s=45, marker='D',
                       edgecolor='white', linewidth=1.5, zorder=11)

    # Individual bookmakers
    if not book_df.empty:
        book_df = book_df.copy()
        # BetRivers removed by operator order 2026-10-21: old history rows
        # must not draw even though they remain in the table (no deletes).
        book_df = book_df[~book_df['bookmaker_key'].isin(['betrivers', 'circa'])]
        book_df['created_at'] = pd.to_datetime(book_df['created_at'].astype(str).str.replace('T', ' ', regex=False).str.slice(0, 19), utc=True).dt.tz_convert(eastern)
        book_df['price_decimal'] = book_df['price_american'].apply(american_to_decimal)

        for bk in book_df['bookmaker_key'].unique():
            bd = book_df[book_df['bookmaker_key'] == bk].sort_values('created_at')
            clr = BOOKMAKER_COLORS.get(bk, '#888888')
            if len(bd) > 1:
                ax.plot(bd['created_at'], bd['price_decimal'],
                        label=bd['bookmaker_title'].iloc[0], color=clr,
                        linewidth=2, marker='o', markersize=3, alpha=0.9, zorder=12,
                        markeredgecolor='white', markeredgewidth=0.5)
            else:
                ax.scatter(bd['created_at'].iloc[0], bd['price_decimal'].iloc[0],
                           label=bd['bookmaker_title'].iloc[0], color=clr,
                           s=40, marker='o', edgecolor='white', linewidth=2, zorder=15)

            # Plot limits (point values) as dashed lines on secondary axis
            if ax_limits is not None and bk in SPORTSBOOK_LIMIT_KEYS and 'bet_limit' in bd.columns:
                pts = bd.dropna(subset=['bet_limit'])
                if not pts.empty and pts['bet_limit'].notna().any():
                    ax_limits.plot(pts['created_at'], pts['bet_limit'],
                                   color=clr, linestyle='--', linewidth=2.0, alpha=0.25, zorder=8)

    # Y-axis range for odds (right)
    all_dec = list(book_df['price_decimal']) if not book_df.empty else []
    if not avg_df.empty:
        all_dec.extend(list(avg_df['price_decimal']))
    if fair_df is not None and not fair_df.empty:
        all_dec.extend(list(fair_df['price_decimal']))
    if all_dec:
        ymin, ymax = min(all_dec), max(all_dec)
        pad = abs(ymax - ymin) * 0.15 or 0.05
        # Odds axis is driven only by odds/average values.
        ax.set_autoscaley_on(False)
        ax.set_ylim(ymax + pad, ymin - pad)

    ax.yaxis.set_major_formatter(FuncFormatter(_american_formatter))
    ax.yaxis.tick_right()
    ax.yaxis.set_label_position('right')
    ax.set_ylabel('American Odds', fontsize=10, color='#CCCCCC')

    # Y-axis range for limits (left) - LOG scale.
    # bet_limit spans $1 (prophetx) to >$2,700,000 (kalshi). Linear crushes everything.
    if ax_limits is not None:
        _lim = book_df[book_df['bookmaker_key'].isin(SPORTSBOOK_LIMIT_KEYS)] if not book_df.empty else book_df
        all_pts = [p for p in (_lim['bet_limit'].dropna() if 'bet_limit' in _lim.columns else []) if p > 0]
        if all_pts:
            pmin, pmax = min(all_pts), max(all_pts)
            if pmin == pmax:
                pmin, pmax = pmin * 0.5, pmax * 2.0
            ax_limits.set_yscale('log')
            ax_limits.set_autoscaley_on(False)
            ax_limits.set_ylim(pmin / 2.5, pmax * 2.5)
            ax_limits.set_ylabel('Sportsbook Limit (USD, log)', fontsize=8, color='#6B7280')
            ax_limits.tick_params(axis='y', labelcolor='#6B7280', labelsize=7)
            ax_limits.yaxis.set_major_locator(__import__('matplotlib').ticker.LogLocator(base=10, numticks=4))
            ax_limits.yaxis.set_minor_locator(__import__('matplotlib').ticker.NullLocator())
            ax_limits.yaxis.set_major_formatter(__import__('matplotlib').ticker.FuncFormatter(
                lambda v, pos: ('$' + format(int(v), ',d')) if v >= 1 else ''))
        else:
            ax_limits.set_visible(False)

def _add_odds_header(ax, book_df, avg_df, fair_df=None, prefix: str = "", label: str = ""):
    """Add MIN/AVG/MAX header text to chart panel."""
    if book_df.empty:
        return
    latest = book_df[book_df['created_at'] == book_df['created_at'].max()]['price_american'].values
    if len(latest) == 0:
        return
    lo, hi = min(latest), max(latest)
    parts = [label] if label else []
    if prefix:
        parts.append(prefix)
    parts.append(f"MIN: {lo:+d}")
    if not avg_df.empty:
        parts.append(f"AVG: {avg_df.iloc[-1]['price_american']:+d}")
    if fair_df is not None and not fair_df.empty:
        parts.append(f"FAIR: {fair_df.iloc[-1]['price_american']:+d}")
    parts.append(f"MAX: {hi:+d}")
    txt = "  •  ".join(parts)
    import matplotlib.patheffects as _pe
    ax.text(0.5, 0.98, txt, transform=ax.transAxes, fontsize=11, color='#FFD700',
            weight='bold', va='top', ha='center',
            path_effects=[_pe.SimpleLineShadow(offset=(2, -2), alpha=0.6, rho=0.3), _pe.Normal()],
            bbox=dict(boxstyle='round,pad=0.4', facecolor='#1A1F2E',
                      edgecolor='#FFD700', linewidth=2, alpha=0.9))


def _game_title(game_row) -> str:
    """Format game date/time for chart title."""
    try:
        dt = pd.to_datetime(game_row['commence_time'])
        if dt.tzinfo is None:
            dt = pytz.UTC.localize(dt)
        return dt.astimezone(pytz.timezone('US/Eastern')).strftime('%m/%d %I:%M%p ET')
    except Exception:
        return ""


# ==========================================================================
# MONEYLINE CHARTS
# ==========================================================================

def generate_moneyline_charts() -> List[Tuple[Path, dict]]:
    """Generate moneyline charts. Returns list of (path, game_info) tuples."""
    log_info("Generating moneyline charts...")
    charts = []
    try:
        conn = sqlite3.connect(DB_PATH)
        games = pd.read_sql_query("""
            SELECT DISTINCT g.game_id, g.home_team, g.away_team, g.commence_time
            FROM games g JOIN odds_history oh ON g.game_id = oh.game_id
            WHERE g.sport_key='basketball_nba'
            AND datetime(g.commence_time) > datetime('now', '-6 hours')
            AND oh.market_key='h2h' AND oh.bookmaker_key != '_average'
            GROUP BY g.game_id ORDER BY g.commence_time
        """, conn)

        # Load team logos for chart titles
        _ensure_logo_utils()

        for _, row in games.iterrows():
            gid = row['game_id']
            fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(14, 9), sharex=True)
            legend_handles, legend_labels = [], []
            fig.patch.set_facecolor('#0F1419')

            for ax, team in zip([ax1, ax2], [row['away_team'], row['home_team']]):
                _setup_axes(ax)
                bdf = pd.read_sql_query(
                    "SELECT strftime('%Y-%m-%d %H:%M:%S', created_at) AS created_at, bookmaker_key, bookmaker_title, price_american, point, bet_limit "
                    "FROM odds_history WHERE game_id=? AND outcome_name=? AND market_key='h2h' "
                    "AND bookmaker_key NOT IN ('_average','_fair') ORDER BY strftime('%Y-%m-%d %H:%M:%S', created_at)",
                    conn, params=(gid, team))
                adf = pd.read_sql_query(
                    "SELECT strftime('%Y-%m-%d %H:%M:%S', created_at) AS created_at, price_american, point, bet_limit, bookmaker_title "
                    "FROM odds_history WHERE game_id=? AND outcome_name=? AND market_key='h2h' "
                    "AND bookmaker_key='_average' ORDER BY strftime('%Y-%m-%d %H:%M:%S', created_at)",
                    conn, params=(gid, team))
                fdf = pd.read_sql_query(
                    "SELECT strftime('%Y-%m-%d %H:%M:%S', created_at) AS created_at, price_american, point, bet_limit, bookmaker_title "
                    "FROM odds_history WHERE game_id=? AND outcome_name=? AND market_key='h2h' "
                    "AND bookmaker_key='_fair' ORDER BY strftime('%Y-%m-%d %H:%M:%S', created_at)",
                    conn, params=(gid, team))
                _plot_book_lines(ax, bdf, adf, fdf)
                _add_odds_header(ax, bdf, adf, fdf, label=f'{abbreviate_team(team)} MONEYLINE')
                if ax == ax1 and not bdf.empty:
                    legend_handles, legend_labels = ax.get_legend_handles_labels()
                _format_x_axis(ax, bdf, bottom=(ax is ax2))

            gt = _game_title(row)
            # Enhanced title with team logos
            title_text = f"{row['away_team']} @ {row['home_team']} MONEYLINE — {gt}"
            ax2.set_xlabel('Time', fontsize=10, color='#CCCCCC', labelpad=30)
            for lbl in ax2.xaxis.get_ticklabels():
                lbl.set_rotation(90); lbl.set_ha('center'); lbl.set_color('#FFD700')
            plt.tight_layout(rect=[0, 0.10, 1, 0.87])
            _add_logo_title(fig, row['away_team'], row['home_team'], title_text, gt,
                            legend_handles=legend_handles, legend_labels=legend_labels)

            path = CHARTS_DIR / f"{gid[:8]}_ml_{datetime.now().strftime('%H%M%S')}.png"
            plt.savefig(path, dpi=130, facecolor='#0F1419', bbox_inches='tight')
            plt.close()

            game_info = {
                'away_team': row['away_team'], 'home_team': row['home_team'],
                'commence_time': row['commence_time'],
            }
            charts.append((path, game_info))
            log_ok(f"ML: {row['away_team']} @ {row['home_team']}")

        conn.close()
    except Exception as e:
        log_error("Moneyline chart generation failed", e)
        plt.close('all')
    return charts


# ==========================================================================
# SPREAD CHARTS
# ==========================================================================

def generate_spread_charts() -> List[Tuple[Path, dict]]:
    """Generate spread charts. Returns list of (path, game_info) tuples."""
    log_info("Generating spread charts...")
    charts = []
    try:
        conn = sqlite3.connect(DB_PATH)
        games = pd.read_sql_query("""
            SELECT DISTINCT g.game_id, g.home_team, g.away_team, g.commence_time,
                oh1.point as home_spread, oh2.point as away_spread
            FROM games g
            JOIN odds_history oh1 ON g.game_id=oh1.game_id AND oh1.outcome_name=g.home_team
            JOIN odds_history oh2 ON g.game_id=oh2.game_id AND oh2.outcome_name=g.away_team
            WHERE g.sport_key='basketball_nba'
            AND datetime(g.commence_time) > datetime('now', '-6 hours')
            AND oh1.market_key='spreads' AND oh2.market_key='spreads'
            AND oh1.created_at=oh2.created_at AND oh1.bookmaker_key=oh2.bookmaker_key
            AND oh1.bookmaker_key!='_average'
            GROUP BY g.game_id, oh1.point, oh2.point
            ORDER BY g.commence_time, oh1.point
        """, conn)

        _ensure_logo_utils()

        for _, row in games.iterrows():
            gid = row['game_id']
            fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(14, 9), sharex=True)
            legend_handles, legend_labels = [], []
            fig.patch.set_facecolor('#0F1419')

            for ax, team, spread in zip([ax1, ax2],
                                         [row['home_team'], row['away_team']],
                                         [row['home_spread'], row['away_spread']]):
                _setup_axes(ax)
                bdf = pd.read_sql_query(
                    "SELECT strftime('%Y-%m-%d %H:%M:%S', created_at) AS created_at, bookmaker_key, bookmaker_title, price_american, point, bet_limit "
                    "FROM odds_history WHERE game_id=? AND outcome_name=? AND point=? "
                    "AND market_key='spreads' AND bookmaker_key NOT IN ('_average','_fair') ORDER BY strftime('%Y-%m-%d %H:%M:%S', created_at)",
                    conn, params=(gid, team, spread))
                adf = pd.read_sql_query(
                    "SELECT strftime('%Y-%m-%d %H:%M:%S', created_at) AS created_at, price_american, point, bet_limit, bookmaker_title "
                    "FROM odds_history WHERE game_id=? AND outcome_name=? AND point=? "
                    "AND market_key='spreads' AND bookmaker_key='_average' ORDER BY strftime('%Y-%m-%d %H:%M:%S', created_at)",
                    conn, params=(gid, team, spread))
                fdf = pd.read_sql_query(
                    "SELECT strftime('%Y-%m-%d %H:%M:%S', created_at) AS created_at, price_american, point, bet_limit, bookmaker_title "
                    "FROM odds_history WHERE game_id=? AND outcome_name=? AND point=? "
                    "AND market_key='spreads' AND bookmaker_key='_fair' ORDER BY strftime('%Y-%m-%d %H:%M:%S', created_at)",
                    conn, params=(gid, team, spread))
                _plot_book_lines(ax, bdf, adf, fdf)
                sp_txt = f"+{spread}" if spread > 0 else str(spread)
                _add_odds_header(ax, bdf, adf, fdf, prefix=f"SPREAD: {sp_txt}", label=f'{abbreviate_team(team)} SPREAD')
                if ax == ax1 and not bdf.empty:
                    legend_handles, legend_labels = ax.get_legend_handles_labels()
                _format_x_axis(ax, bdf, bottom=(ax is ax2))

            hs = row['home_spread']
            label = "RUN LINE" if abs(hs) == 1.5 else f"SPREAD {hs:+g}/{row['away_spread']:+g}"
            gt = _game_title(row)
            title_text = f"{row['away_team']} @ {row['home_team']} {label} — {gt}"
            ax2.set_xlabel('Time', fontsize=10, color='#CCCCCC', labelpad=30)
            for lbl in ax2.xaxis.get_ticklabels():
                lbl.set_rotation(90); lbl.set_ha('center'); lbl.set_color('#FFD700')
            plt.tight_layout(rect=[0, 0.10, 1, 0.87])
            _add_logo_title(fig, row['away_team'], row['home_team'], title_text, gt,
                            legend_handles=legend_handles, legend_labels=legend_labels)

            hs_s = str(hs).replace('.', '_').replace('-', 'neg')
            path = CHARTS_DIR / f"{gid[:8]}_sp_{hs_s}_{datetime.now().strftime('%H%M%S')}.png"
            plt.savefig(path, dpi=130, facecolor='#0F1419', bbox_inches='tight')
            plt.close()

            game_info = {
                'away_team': row['away_team'], 'home_team': row['home_team'],
                'commence_time': row['commence_time'],
            }
            charts.append((path, game_info))
            log_ok(f"SP: {row['away_team']} @ {row['home_team']} {label}")

        conn.close()
    except Exception as e:
        log_error("Spread chart generation failed", e)
        plt.close('all')
    return charts


# ==========================================================================
# TOTALS CHARTS
# ==========================================================================

def generate_totals_charts() -> List[Tuple[Path, dict]]:
    """Generate totals charts. Returns list of (path, game_info) tuples."""
    log_info("Generating totals charts...")
    charts = []
    try:
        conn = sqlite3.connect(DB_PATH)
        games = pd.read_sql_query("""
            SELECT DISTINCT g.game_id, g.home_team, g.away_team, g.commence_time,
                oh.point as total_line
            FROM games g JOIN odds_history oh ON g.game_id=oh.game_id
            WHERE g.sport_key='basketball_nba'
            AND datetime(g.commence_time) > datetime('now', '-6 hours')
            AND oh.market_key='totals' AND oh.bookmaker_key!='_average'
            GROUP BY g.game_id, oh.point
            ORDER BY g.commence_time, oh.point
        """, conn)

        _ensure_logo_utils()

        for _, row in games.iterrows():
            gid = row['game_id']
            total = row['total_line']
            fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(14, 9), sharex=True)
            legend_handles, legend_labels = [], []
            fig.patch.set_facecolor('#0F1419')

            for ax, outcome in zip([ax1, ax2], ['Over', 'Under']):
                _setup_axes(ax)
                bdf = pd.read_sql_query(
                    "SELECT strftime('%Y-%m-%d %H:%M:%S', created_at) AS created_at, bookmaker_key, bookmaker_title, price_american, point, bet_limit "
                    "FROM odds_history WHERE game_id=? AND outcome_name=? AND point=? "
                    "AND market_key='totals' AND bookmaker_key NOT IN ('_average','_fair') ORDER BY strftime('%Y-%m-%d %H:%M:%S', created_at)",
                    conn, params=(gid, outcome, total))
                adf = pd.read_sql_query(
                    "SELECT strftime('%Y-%m-%d %H:%M:%S', created_at) AS created_at, price_american, point, bet_limit, bookmaker_title "
                    "FROM odds_history WHERE game_id=? AND outcome_name=? AND point=? "
                    "AND market_key='totals' AND bookmaker_key='_average' ORDER BY strftime('%Y-%m-%d %H:%M:%S', created_at)",
                    conn, params=(gid, outcome, total))
                fdf = pd.read_sql_query(
                    "SELECT strftime('%Y-%m-%d %H:%M:%S', created_at) AS created_at, price_american, point, bet_limit, bookmaker_title "
                    "FROM odds_history WHERE game_id=? AND outcome_name=? AND point=? "
                    "AND market_key='totals' AND bookmaker_key='_fair' ORDER BY strftime('%Y-%m-%d %H:%M:%S', created_at)",
                    conn, params=(gid, outcome, total))
                _plot_book_lines(ax, bdf, adf, fdf)
                _add_odds_header(ax, bdf, adf, fdf, prefix=f"TOTAL: {total}", label=f'{outcome} TOTAL')
                if ax == ax1 and not bdf.empty:
                    legend_handles, legend_labels = ax.get_legend_handles_labels()
                _format_x_axis(ax, bdf, bottom=(ax is ax2))

            gt = _game_title(row)
            title_text = f"{row['away_team']} @ {row['home_team']} TOTAL {total} — {gt}"
            ax2.set_xlabel('Time', fontsize=10, color='#CCCCCC', labelpad=30)
            for lbl in ax2.xaxis.get_ticklabels():
                lbl.set_rotation(90); lbl.set_ha('center'); lbl.set_color('#FFD700')
            plt.tight_layout(rect=[0, 0.10, 1, 0.87])
            _add_logo_title(fig, row['away_team'], row['home_team'], title_text, gt,
                            legend_handles=legend_handles, legend_labels=legend_labels)

            ts = str(total).replace('.', '_')
            path = CHARTS_DIR / f"{gid[:8]}_tot_{ts}_{datetime.now().strftime('%H%M%S')}.png"
            plt.savefig(path, dpi=130, facecolor='#0F1419', bbox_inches='tight')
            plt.close()

            game_info = {
                'away_team': row['away_team'], 'home_team': row['home_team'],
                'commence_time': row['commence_time'],
            }
            charts.append((path, game_info))
            log_ok(f"TO: {row['away_team']} @ {row['home_team']} O/U {total}")

        conn.close()
    except Exception as e:
        log_error("Totals chart generation failed", e)
        plt.close('all')
    return charts
