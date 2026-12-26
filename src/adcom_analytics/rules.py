"""How events and results are classified. The website's rules.js has the same rules."""

from __future__ import annotations

import math
from datetime import datetime


# Shortest duration in hours of each event type, longest type first
EVENT_TYPE_HOURS = (200, 130, 72, 44, 0)

# Shortboard groups, in the order the site numbers them, starting at 1
SHORTBOARD_GROUPS = (
    "RANK_UPTO_18",
    "RANK_19_TO_29",
    "SPEND_LTE_2",
    "SPEND_2_TO_100",
    "SPEND_100_TO_500",
    "SPEND_GT_500",
    "default",
)

# The modern leaderboards reached every player on this day. Event 7 ran after it, but
# only on Android.
ATTENDANCE_STARTS = "2022-08-30"
NOT_FOR_ATTENDANCE = {7}

# Accounts with lower numbers are test accounts made years later
FIRST_REAL_PLAYER_NUMBER = 466

# Hardly any event of 2025 was saved in full, so retention cannot be told
QUARTERS_WITHOUT_RETENTION = range(12, 16)


def event_type(hours: float) -> int:
    """0 Supreme, 1 Mini Supreme, 2 Weekend, 3 Fusion, 4 Mini."""

    return next(i for i, shortest in enumerate(EVENT_TYPE_HOURS) if hours >= shortest)


def bracket_type(hours: float) -> int:
    """The same for the Bracket Score Sum, where both kinds of Supreme are one type."""

    return max(0, event_type(hours) - 1)


def bracket_score(place: int, players: int) -> float:
    """0 to 10: the whole part is the bracket, the decimals how far through it."""

    if place == 1:
        return 10.0
    share = place / players
    floor = math.floor
    if place <= 5:
        bracket, best, worst = 9, 1, 5
    elif place <= 25:
        bracket, best, worst = 8, 5, 25
    elif place <= 100:
        bracket, best, worst = 7, 25, 100
    elif share <= 0.01:
        bracket, best, worst = 6, 100, floor(players / 100)
    elif share <= 0.05:
        bracket, best, worst = 5, floor(players / 100), floor(players / 20)
    elif share <= 0.1:
        bracket, best, worst = 4, floor(players / 20), floor(players / 10)
    elif share <= 0.25:
        bracket, best, worst = 3, floor(players / 10), floor(players / 4)
    elif share <= 0.5:
        bracket, best, worst = 2, floor(players / 4), floor(players / 2)
    elif share <= 0.75:
        bracket, best, worst = 1, floor(players / 2), floor(players / (4 / 3))
    else:
        bracket, best, worst = 0, floor(players / (4 / 3)), players
    return bracket + (worst - place) / (worst - best)


def quarter_of(moment: datetime) -> int:
    """Quarters counted from 2022 Q1, which is 0."""

    return (moment.year - 2022) * 4 + (moment.month - 1) // 3


def quarter_name(quarter: int) -> str:
    return f"{2022 + quarter // 4} Q{quarter % 4 + 1}"


_ADJECTIVES = (
    "Supreme Super Glorious Marvelous Brilliant Great Prosperous Red Pink Crimson "
    "Scarlet Patriotic True Model Communistic Iron"
).split()
_NOUNS = (
    "Chicken Captain Communist Comrade Leader Guardian Guard Worker Pioneer Soldier "
    "Proletariat Revolutionist Socialist"
).split()
_NUMERALS = "IVXLCDM"


def player_name(number: int) -> str:
    """The game makes every name from the player's number, so many players share one."""

    return " ".join(
        (
            _ADJECTIVES[number % 16],
            _NOUNS[(number * 2 + 7) % 13],
            _NUMERALS[(number * 3 + 4) % 7],
        )
    )
