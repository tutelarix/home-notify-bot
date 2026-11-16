from datetime import date

import pytest

from app.schedules.yasno_models import decode_day


def test_adjacent_outages_are_merged() -> None:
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
    day: date, slots: list[dict[str, object]]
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
        )


@pytest.mark.parametrize("status", [None, "Unexpected"])
def test_missing_or_unknown_status_is_not_normal(status: object) -> None:
    with pytest.raises(ValueError):
        decode_day(
            {"date": "2026-11-16T00:00:00+02:00", "status": status, "slots": []},
            date(2026, 11, 16),
        )


def test_incomplete_coverage_is_not_no_outages() -> None:
    with pytest.raises(ValueError):
        decode_day(
            {
                "date": "2026-11-16T00:00:00+02:00",
                "status": "ScheduleApplies",
                "slots": [],
            },
            date(2026, 11, 16),
        )


def test_wrong_date_cannot_resume_schedule() -> None:
    with pytest.raises(ValueError):
        decode_day(
            {"date": "2026-11-15T00:00:00+02:00", "status": "NoOutages", "slots": []},
            date(2026, 11, 16),
        )


def test_midnight_is_retained_as_coverage_boundary() -> None:
    result = decode_day(
        {
            "date": "2026-11-16T00:00:00+02:00",
            "status": "ScheduleApplies",
            "slots": [{"start": 0, "end": 1440, "type": "Definite"}],
        },
        date(2026, 11, 16),
    )
    assert result.outages[0].end.date() == date(2026, 11, 17)
