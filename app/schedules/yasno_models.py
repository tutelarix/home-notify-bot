"""
Validate dated YASNO evidence without inferring physical power transitions.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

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


def schedule_periods(
    day: DaySchedule, *, source_zone: ZoneInfo
) -> tuple[tuple[Interval, bool], ...]:
    """
    Derive alternating outage and supply periods from a confirmed schedule.

    :param day: Validated schedule evidence for one source calendar date.
    :param source_zone: Zone used to establish the day's boundaries.
    :return: Each known interval paired with whether it represents an outage.
    """
    if day.status not in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES):
        return ()
    start = datetime.combine(day.day, time(), tzinfo=source_zone)
    finish = datetime.combine(day.day + timedelta(days=1), time(), tzinfo=source_zone)
    periods = []
    for outage in day.outages:
        if start.astimezone(UTC) < outage.start.astimezone(UTC):
            periods.append((Interval(start, outage.start), False))
        periods.append((outage, True))
        start = outage.end
    if start.astimezone(UTC) < finish.astimezone(UTC):
        periods.append((Interval(start, finish), False))
    return tuple(periods)


def _boundary(day: date, minutes: int, source_zone: ZoneInfo) -> datetime:
    naive = datetime.combine(day, time()) + timedelta(minutes=minutes)
    candidates = {
        value.astimezone(UTC)
        for fold in (0, 1)
        if (value := naive.replace(tzinfo=source_zone, fold=fold))
        .astimezone(UTC)
        .astimezone(source_zone)
        .replace(tzinfo=None)
        == naive
    }
    if len(candidates) != 1:
        raise ValueError("Ambiguous or nonexistent schedule boundary.")
    return candidates.pop().astimezone(source_zone)


def decode_day(raw: object, expected: date, *, source_zone: ZoneInfo) -> DaySchedule:
    """
    Decode one day using conservative coverage and local-time policies.

    :param raw: JSON day object.
    :param expected: Required Kyiv calendar date.
    :param source_zone: Zone of the upstream calendar and slot boundaries.
    :return: Validated group/day evidence.
    :raises ValueError: If status, date, coverage or boundaries are invalid.
    """
    try:
        if not isinstance(raw, dict):
            raise TypeError("Invalid day object.")
        stamp = datetime.fromisoformat(raw["date"])
        if stamp.tzinfo is None or stamp != _boundary(expected, 0, source_zone):
            raise ValueError("Invalid schedule date.")
        status = ScheduleStatus(raw["status"])
        slots = raw["slots"]
        if not isinstance(slots, list):
            raise TypeError("Invalid slots.")
        if status is ScheduleStatus.WAITING:
            # The source may represent pending publication with an all-day placeholder.
            match slots:
                case [{"start": slot_start, "end": slot_end, "type": "NotPlanned"}] if (
                    type(slot_start) is int
                    and type(slot_end) is int
                    and slot_start == 0
                    and slot_end == _MINUTES_PER_DAY
                ):
                    slots = []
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
            _boundary(expected, start, source_zone)
            _boundary(expected, end, source_zone)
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
                Interval(
                    _boundary(expected, a, source_zone),
                    _boundary(expected, b, source_zone),
                )
                for a, b in spans
            ),
        )
    except (KeyError, TypeError, OverflowError) as error:
        raise ValueError("Malformed schedule day.") from error
