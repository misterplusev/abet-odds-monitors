"""Discord alert and chart delivery."""

import os
import time
from urllib.parse import quote
from datetime import datetime, timezone
from pathlib import Path

import pytz

from .config import (DISCORD_WEBHOOK_MONEYLINE, SCRIPT_VERSION, SEND_DISCORD, SIGNATURE, SYM,
                     _session, covert_signature, signed_author, signed_footer, _post_receipt)
from .log import log_error, log_ok, log_warn


# ==========================================================================
# DISCORD
# ==========================================================================

def send_discord_alert(message: str, is_error: bool = False):
    if not SEND_DISCORD:
        return
    color = 0xFF0000 if is_error else 0x00FF00
    title = f"{'⚠️' if is_error else '🏀'} NBA Odds Monitor v{SCRIPT_VERSION}"
    payload = {
        "username": signed_author(),
        "embeds": [{
            "title": title,
            "description": message,
            "color": color,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "footer": {"text": signed_footer()}
        }]
    }
    try:
        resp = _session.post(DISCORD_WEBHOOK_MONEYLINE, json=payload, timeout=10)
        if resp.status_code in (200, 204):
            _post_receipt("alert" if is_error else "text_embed",
                          "#nba-moneylines", title)
            try:
                from discord_post_logger import log_post
                log_post("nba_odds_monitor", "#nba-moneylines",
                         "alert" if is_error else "text_embed",
                         title=title, description=message, color=color,
                         footer=signed_footer())
            except Exception:
                pass
    except Exception:
        pass


def post_chart_to_discord(chart_path: Path, title: str, webhook_url: str,
                          game_info: dict = None) -> bool:
    """Post chart to Discord with rich matchup text.
    game_info: optional dict with away_team, home_team, commence_time
    """
    if not SEND_DISCORD or not webhook_url:
        return False
    try:
        with open(chart_path, 'rb') as f:
            files = {'file': (chart_path.name, f, 'image/png')}

            # Build rich content text
            now_et = datetime.now(timezone.utc).astimezone(pytz.timezone('US/Eastern'))
            time_str = now_et.strftime('%I:%M %p ET').lstrip('0')

            # Persist first: the dashboard link can then point at the exact image
            # even after the Discord post falls out of the /posts ring buffer.
            _title_l = str(title or '').lower()
            _market = 'ml' if 'moneyline' in _title_l else 'sp' if 'spread' in _title_l else 'tot' if 'total' in _title_l else 'other'
            _sport = str(title or 'MLB').split(' ')[0].lower()
            if _sport not in {'mlb', 'nba', 'nhl', 'nfl'}:
                _sport = 'mlb'
            _img_source = f"odds_{_sport}_{_market}"
            _save_label = chart_path.stem
            try:
                _ct = game_info.get('commence_time', '') if game_info else ''
                if _ct:
                    _dt = datetime.fromisoformat(_ct.replace('Z', '+00:00'))
                    _save_label = f"{_dt.strftime('%Y%m%dT%H%M')}_{chart_path.stem}"
            except Exception:
                pass
            _img_url = None
            try:
                from discord_post_logger import save_image
                _img_url = save_image(_img_source, str(chart_path), _save_label)
            except Exception:
                pass

            if game_info:
                away = game_info.get('away_team', '?')
                home = game_info.get('home_team', '?')
                ct = game_info.get('commence_time', '')

                # Format game time
                try:
                    gt = datetime.fromisoformat(ct.replace('Z', '+00:00'))
                    gt_et = gt.astimezone(pytz.timezone('US/Eastern'))
                    game_time = gt_et.strftime('%I:%M %p ET').lstrip('0')
                except Exception:
                    game_time = 'TBD'

                content_text = (
                    f"**{SYM['chart']} {away} @ {home}** — {game_time}\n"
                    f"*{title}* • Updated {time_str} • `{SIGNATURE}`"
                )
            else:
                content_text = (f"**{SYM['chart']} {title}**\n"
                                f"`{time_str}` • `{SIGNATURE}`")

            _dash = os.getenv('ABET_DASHBOARD_URL', 'https://abet-dashboard.vercel.app').rstrip('/')
            _chart = quote(chart_path.name, safe='')
            _image_q = f'&image={quote(_img_url, safe="")}' if _img_url else ''
            dashboard_url = f'{_dash}/?section=theodds&tab=odds-monitors&sport={_sport}&chart={_chart}{_image_q}'
            content_text += f'\n[View this chart on the dashboard]({dashboard_url})'
            data = {"content": content_text + covert_signature(SIGNATURE),
                    "username": signed_author()}
            # STALE-CONNECTION RETRY (ported from MLB v009, 2026-10-15 1320 MDT).
            # Proven in production Space logs: after ~60 min idle the pooled
            # keep-alive connection dies; the FIRST post of every cycle fails
            # with ConnectionResetError(104) and the chart was silently lost.
            # Retry once on a fresh connection so the first chart survives.
            resp = None
            for _attempt in (1, 2):
                try:
                    if _attempt > 1:
                        try:
                            f.seek(0)
                            _session.close()
                        except Exception:
                            pass
                        time.sleep(2)
                    resp = _session.post(webhook_url, files=files, data=data, timeout=20)
                    if resp.status_code in (200, 204):
                        break
                except OSError as _ce:      # ConnectionResetError / requests.ConnectionError
                    if _attempt == 2:
                        raise
                    log_warn(f"Discord post retry for {chart_path.name}: {_ce}")
            if resp is not None and resp.status_code in (200, 204):
                log_ok(f"Posted: {chart_path.name}")
                # Determine channel from webhook URL
                channel = "#nba-moneylines"
                if webhook_url == os.getenv("DISCORD_WEBHOOK_NBA_ODDS_SPREADS", ""):
                    channel = "#nba-spreads"
                elif webhook_url == os.getenv("DISCORD_WEBHOOK_NBA_ODDS_TOTALS", ""):
                    channel = "#nba-totals"
                _post_receipt("chart", channel, chart_path.name)
                try:
                    from discord_post_logger import log_post, save_image
                    img_url = _img_url or save_image(_img_source, str(chart_path), _save_label)
                    log_post("nba_odds_monitor", channel, "chart",
                             title=title, content=content_text,
                             has_image=True, image_name=chart_path.name,
                             image_url=img_url)
                except Exception:
                    pass
                return True
            else:
                log_warn(f"Discord {resp.status_code} for {chart_path.name}")
                return False
    except Exception as e:
        log_error("Discord post failed", e)
        return False
