"""Odds conversion, averaging and small MLB helpers."""

from datetime import datetime, timezone
from typing import List

from .config import TEAM_ABBR


def decimal_to_american(d: float) -> int:
    try:
        return round((d - 1) * 100) if d >= 2.0 else round(-100 / (d - 1))
    except Exception:
        return 0


def american_to_decimal(a: int) -> float:
    try:
        return (a / 100) + 1 if a > 0 else (100 / abs(a)) + 1
    except Exception:
        return 1.0


def american_to_probability(odds: int) -> float:
    if odds == 0:
        return 0
    return 100 / (odds + 100) * 100 if odds > 0 else abs(odds) / (abs(odds) + 100) * 100


def probability_to_american(prob: float) -> int:
    if prob <= 0 or prob >= 100:
        return 0
    return int(100 / (prob / 100) - 100) if prob < 50 else int(-(prob / (100 - prob)) * 100)


def calculate_average_odds(odds_list: List[int]) -> int:
    """Average American odds via implied probability (proper method)."""
    probs = [american_to_probability(o) for o in odds_list if o != 0]
    if not probs:
        return 0
    return probability_to_american(sum(probs) / len(probs))


def abbreviate_team(name: str) -> str:
    return TEAM_ABBR.get(name, name[:3].upper())


def is_game_live(commence_time_str: str) -> bool:
    try:
        t = datetime.fromisoformat(commence_time_str.replace('Z', '+00:00'))
        return datetime.now(timezone.utc) > t
    except Exception:
        return False
