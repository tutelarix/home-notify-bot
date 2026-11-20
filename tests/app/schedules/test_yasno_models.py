from datetime import date
from zoneinfo import ZoneInfo

import pytest

from app.schedules.yasno_models import DaySchedule, ScheduleStatus, decode_day


@pytest.mark.parametrize(
    "slots", [[], [{"start": 0, "end": 1440, "type": "NotPlanned"}]]
)
def test_waiting_slots_do_not_describe_a_schedule(
    kyiv_zone: ZoneInfo, slots: list[dict[str, object]]
) -> None:
    expected = date(2026, 11, 21)
    day = decode_day(
        {
            "date": "2026-11-21T00:00:00+02:00",
            "status": "WaitingForSchedule",
            "slots": slots,
        },
        expected,
        source_zone=kyiv_zone,
    )
    assert day == DaySchedule(expected, ScheduleStatus.WAITING, ())


@pytest.mark.parametrize(
    ("stamp", "slots"),
    [
        ("2026-11-20", [{"start": 0, "end": 1440, "type": "NotPlanned"}]),
        ("2026-11-21", [{"start": 0, "end": 1440, "type": "Definite"}]),
        ("2026-11-21", [{"start": 0, "end": 1439, "type": "NotPlanned"}]),
        ("2026-11-21", [{"start": False, "end": 1440, "type": "NotPlanned"}]),
        ("2026-11-21", [{"start": 0, "end": 1440.0, "type": "NotPlanned"}]),
        (
            "2026-11-21",
            [
                {"start": 0, "end": 1440, "type": "NotPlanned"},
                {"start": 30, "end": 60, "type": "Definite"},
            ],
        ),
    ],
)
def test_waiting_rejects_invalid_date_or_slots(
    kyiv_zone: ZoneInfo, stamp: str, slots: list[dict[str, object]]
) -> None:
    with pytest.raises(ValueError):
        decode_day(
            {
                "date": stamp + "T00:00:00+02:00",
                "status": "WaitingForSchedule",
                "slots": slots,
            },
            date(2026, 11, 21),
            source_zone=kyiv_zone,
        )


def test_adjacent_outages_are_merged(kyiv_zone: ZoneInfo) -> None:
    day = decode_day(
        {
            "date": "2026-11-16T00:00:00+02:00",
            "status": "ScheduleApplies",
            "slots": [
                {"start": 0, "end": 60, "type": "Definite"},
                {"start": 60, "end": 120, "type": "Definite"},
                {"start": 120, "end": 1440, "type": "NotPlanned"},
            ],
        },
        date(2026, 11, 16),
        source_zone=kyiv_zone,
    )
    assert len(day.outages) == 1
    assert day.outages[0].end.hour == 2


@pytest.mark.parametrize(
    "day,slots",
    [
        (
            date(2026, 3, 29),
            [
                {"start": 0, "end": 210, "type": "Definite"},
                {"start": 210, "end": 1440, "type": "NotPlanned"},
            ],
        ),
        (
            date(2026, 10, 25),
            [
                {"start": 0, "end": 210, "type": "Definite"},
                {"start": 210, "end": 1440, "type": "NotPlanned"},
            ],
        ),
    ],
)
def test_dst_boundaries_are_not_guessed(
    kyiv_zone: ZoneInfo, day: date, slots: list[dict[str, object]]
) -> None:
    with pytest.raises(ValueError):
        decode_day(
            {
                "date": day.isoformat()
                + ("T00:00:00+02:00" if day.month == 3 else "T00:00:00+03:00"),
                "status": "ScheduleApplies",
                "slots": slots,
            },
            day,
            source_zone=kyiv_zone,
        )


@pytest.mark.parametrize("status", [None, "Unexpected"])
def test_missing_or_unknown_status_is_not_normal(
    kyiv_zone: ZoneInfo, status: object
) -> None:
    with pytest.raises(ValueError):
        decode_day(
            {"date": "2026-11-16T00:00:00+02:00", "status": status, "slots": []},
            date(2026, 11, 16),
            source_zone=kyiv_zone,
        )


def test_incomplete_coverage_is_not_no_outages(kyiv_zone: ZoneInfo) -> None:
    with pytest.raises(ValueError):
        decode_day(
            {
                "date": "2026-11-16T00:00:00+02:00",
                "status": "ScheduleApplies",
                "slots": [],
            },
            date(2026, 11, 16),
            source_zone=kyiv_zone,
        )


def test_wrong_date_cannot_resume_schedule(kyiv_zone: ZoneInfo) -> None:
    with pytest.raises(ValueError):
        decode_day(
            {"date": "2026-11-15T00:00:00+02:00", "status": "NoOutages", "slots": []},
            date(2026, 11, 16),
            source_zone=kyiv_zone,
        )


def test_midnight_is_retained_as_coverage_boundary(kyiv_zone: ZoneInfo) -> None:
    result = decode_day(
        {
            "date": "2026-11-16T00:00:00+02:00",
            "status": "ScheduleApplies",
            "slots": [{"start": 0, "end": 1440, "type": "Definite"}],
        },
        date(2026, 11, 16),
        source_zone=kyiv_zone,
    )
    assert result.outages[0].end.date() == date(2026, 11, 17)
