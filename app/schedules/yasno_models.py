"""
Validate dated YASNO evidence without inferring physical power transitions.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

_KYIV = ZoneInfo("Europe/Kyiv")
_MINUTES_PER_DAY = 1440


class ScheduleStatus(StrEnum):
    """
    Represent explicit upstream group/day statuses.
    """

    NO_OUTAGES = "NoOutages"
    APPLIES = "ScheduleApplies"
    EMERGENCY = "EmergencyShutdowns"
    WAITING = "WaitingForSchedule"


@dataclass(frozen=True)
class Interval:
    """
    Represent a half-open interval; date coverage bounds are not transitions.
    """

    start: datetime
    end: datetime


@dataclass(frozen=True)
class DaySchedule:
    """
    Retain validated evidence for one calendar date.
    """

    day: date
    status: ScheduleStatus
    outages: tuple[Interval, ...]


def _boundary(day: date, minutes: int) -> datetime:
    naive = datetime.combine(day, time()) + timedelta(minutes=minutes)
    candidates = {
        value.astimezone(UTC)
        for fold in (0, 1)
        if (value := naive.replace(tzinfo=_KYIV, fold=fold))
        .astimezone(UTC)
        .astimezone(_KYIV)
        .replace(tzinfo=None)
        == naive
    }
    if len(candidates) != 1:
        raise ValueError("Ambiguous or nonexistent schedule boundary.")
    return candidates.pop().astimezone(_KYIV)


def decode_day(raw: object, expected: date) -> DaySchedule:
    """
    Decode one day using conservative coverage and local-time policies.

    :param raw: JSON day object.
    :param expected: Required Kyiv calendar date.
    :return: Validated group/day evidence.
    :raises ValueError: If status, date, coverage or boundaries are invalid.
    """
    try:
        if not isinstance(raw, dict):
            raise TypeError("Invalid day object.")
        stamp = datetime.fromisoformat(raw["date"])
        if stamp.tzinfo is None or stamp != _boundary(expected, 0):
            raise ValueError("Invalid schedule date.")
        status = ScheduleStatus(raw["status"])
        slots = raw["slots"]
        if not isinstance(slots, list):
            raise TypeError("Invalid slots.")
        if status is not ScheduleStatus.APPLIES:
            if slots:
                raise ValueError("Unexpected slots for inactive schedule.")
            return DaySchedule(expected, status, ())
        cursor = 0
        spans: list[tuple[int, int]] = []
        for slot in slots:
            start, end, kind = slot["start"], slot["end"], slot["type"]
            if type(start) is not int or type(end) is not int:
                raise ValueError("Invalid interval units.")
            if start != cursor or not start < end <= _MINUTES_PER_DAY:
                raise ValueError("Invalid interval coverage.")
            if kind not in ("Definite", "NotPlanned"):
                raise ValueError("Unsupported interval type.")
            _boundary(expected, start)
            _boundary(expected, end)
            if kind == "Definite":
                if spans and spans[-1][1] == start:
                    spans[-1] = (spans[-1][0], end)
                else:
                    spans.append((start, end))
            cursor = end
        if cursor != _MINUTES_PER_DAY:
            raise ValueError("Incomplete day coverage.")
        return DaySchedule(
            expected,
            status,
            tuple(
                Interval(_boundary(expected, a), _boundary(expected, b))
                for a, b in spans
            ),
        )
    except (KeyError, TypeError, OverflowError) as error:
        raise ValueError("Malformed schedule day.") from error
