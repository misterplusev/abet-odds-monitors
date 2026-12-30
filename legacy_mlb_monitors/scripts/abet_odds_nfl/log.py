"""Console + file logging for the MLB monitor."""

from datetime import datetime, timezone

from .config import Colors, SYM, VERBOSE_LOGGING, SEND_DISCORD, _file_logger


def _ts():
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


def log_error(msg, exc=None, critical=False):
    full = f"{msg} - {exc}" if exc else msg
    print(f"{Colors.RED}{SYM['err']} [{_ts()}] ERROR: {msg}{Colors.RESET}")
    if exc:
        print(f"{Colors.RED}  Exception: {exc}{Colors.RESET}")
    _file_logger.error(full)
    if critical and SEND_DISCORD:
        from .discord import send_discord_alert
        send_discord_alert(f"🚨 **CRITICAL**: {msg}", is_error=True)


def log_ok(msg):
    _file_logger.info(msg)
    if VERBOSE_LOGGING:
        print(f"{Colors.GREEN}{SYM['ok']} [{_ts()}] {msg}{Colors.RESET}")


def log_warn(msg):
    _file_logger.warning(msg)
    if VERBOSE_LOGGING:
        print(f"{Colors.YELLOW}{SYM['warn']} [{_ts()}] {msg}{Colors.RESET}")


def log_info(msg):
    _file_logger.info(msg)
    if VERBOSE_LOGGING:
        print(f"{Colors.CYAN}{SYM['info']} [{_ts()}] {msg}{Colors.RESET}")
