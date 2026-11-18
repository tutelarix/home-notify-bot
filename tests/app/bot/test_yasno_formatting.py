from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.bot.yasno_formatting import (
    format_intervals,
    format_notification,
)
from app.i18n.messages import translate
from app.schedules.yasno import Snapshot
from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus
from app.schedules.yasno_planner import Notification, Planner
from app.utils.duration import format_duration

_KYIV = ZoneInfo("Europe/Kyiv")
_NOW = datetime(2026, 11, 17, 6, tzinfo=_KYIV)


def _snapshot() -> Snapshot:
    day = DaySchedule(
        _NOW.date(),
        ScheduleStatus.APPLIES,
        (
            Interval(_NOW.replace(hour=6, minute=30), _NOW.replace(hour=11, minute=30)),
            Interval(_NOW.replace(hour=15), _NOW.replace(hour=20, minute=30)),
        ),
    )
    return Snapshot("2.1", _NOW, _NOW, day, None, ())


def test_interval_rows_cover_full_day_with_indented_outages_and_electricity() -> None:
    day = _snapshot().today
    assert day is not None
    assert format_intervals(day).splitlines() == [
        "    💡 00:00–06:30 ("
        + translate("schedule.hours").format(count=6)
        + " "
        + translate("schedule.minutes").format(count=30)
        + ")",
        "    ▪️ 06:30–11:30 (" + translate("schedule.hours").format(count=5) + ")",
        "    💡 11:30–15:00 ("
        + translate("schedule.hours").format(count=3)
        + " "
        + translate("schedule.minutes").format(count=30)
        + ")",
        "    ▪️ 15:00–20:30 ("
        + translate("schedule.hours").format(count=5)
        + " "
        + translate("schedule.minutes").format(count=30)
        + ")",
        "    💡 20:30–00:00 ("
        + translate("schedule.hours").format(count=3)
        + " "
        + translate("schedule.minutes").format(count=30)
        + ")",
    ]


def test_event_messages_show_period_and_previous_duration_without_duplicate_times() -> (
    None
):
    planner = Planner("fictional")
    planner.update(_snapshot(), now=_NOW)
    before = planner.due(now=_NOW.replace(hour=11))[0]
    text = format_notification(before)
    assert (
        translate("schedule.before").format(
            kind=translate("schedule.label.restoration"), minutes="30"
        )
        in text
    )
    assert "💡 11:30–15:00" in text
    assert translate("schedule.qualifier") in text.splitlines()[1]
    assert "YASNO" not in text and "<i>" not in text
    at = planner.due(now=_NOW.replace(hour=11, minute=30))[0]
    text = format_notification(at)
    assert text.count("<b>") == 1
    assert translate("schedule.qualifier") in text.splitlines()[1]
    assert (
        translate("schedule.qualifier").casefold() in text.splitlines()[-1].casefold()
    )
    assert (
        translate("schedule.previous.restoration").format(
            duration=translate("schedule.hours").format(count=5)
        )
        in text
    )
    assert "15:00" in text and text.count("15:00") == 1
    outage = planner.due(now=_NOW.replace(hour=15))[0]
    text = format_notification(outage)
    assert "▪️ 15:00–20:30" in text
    assert (
        translate("schedule.previous.outage").format(
            duration=translate("schedule.hours").format(count=3)
            + " "
            + translate("schedule.minutes").format(count=30)
        )
        in text
    )
    assert text.count("20:30") == 1
    last_restoration = planner.due(now=_NOW.replace(hour=20, minute=30))[0]
    text = format_notification(last_restoration)
    assert text.count("20:30") == 1
    assert "💡 20:30" not in text


def test_unknown_previous_period_is_omitted_and_group_is_escaped() -> None:
    from dataclasses import replace

    planner = Planner("fictional")
    planner.update(replace(_snapshot(), group="<house>&"), now=_NOW)
    message = planner.due(now=_NOW.replace(minute=30))[0]
    text = format_notification(message)
    assert "&lt;house&gt;&amp;" in text and "<house>" not in text
    assert translate("schedule.previous.outage").partition("{duration}")[0] not in text


def test_next_day_event_has_date_and_real_elapsed_duration_handles_dst() -> None:
    from dataclasses import replace

    tomorrow = _NOW + timedelta(days=1)
    day = DaySchedule(
        tomorrow.date(),
        ScheduleStatus.APPLIES,
        (Interval(tomorrow.replace(hour=0, minute=10), tomorrow.replace(hour=2)),),
    )
    planner = Planner("fictional")
    planner.update(replace(_snapshot(), tomorrow=day), now=_NOW)
    messages = planner.due(now=_NOW.replace(hour=23, minute=50))
    assert len(messages) == 1
    text = format_notification(messages[0])
    assert "18.11.2026" in text and "00:10–02:00" in text
    start = datetime(2026, 10, 25, 2, tzinfo=_KYIV)
    end = datetime(2026, 10, 25, 4, tzinfo=_KYIV)
    assert format_duration(start, end) == translate("schedule.hours").format(count=3)


@pytest.mark.parametrize("kind", ["outage", "restoration"])
def test_changed_summary_has_inline_weekday_and_no_repeated_event_interval(
    kind: str,
) -> None:
    from dataclasses import replace

    now = _NOW.replace(hour=12, minute=45)
    planner = Planner("fictional")
    planner.update(
        replace(
            _snapshot(), today=DaySchedule(now.date(), ScheduleStatus.NO_OUTAGES, ())
        ),
        now=now.replace(minute=0),
    )
    spans = (
        (Interval(now.replace(hour=13, minute=0), now.replace(hour=14, minute=0)),)
        if kind == "outage"
        else (
            Interval(now.replace(hour=12, minute=0), now.replace(hour=13, minute=0)),
            Interval(now.replace(hour=15, minute=0), now.replace(hour=16, minute=0)),
        )
    )
    day = DaySchedule(now.date(), ScheduleStatus.APPLIES, spans)
    messages = planner.update(replace(_snapshot(), today=day), now=now)
    assert len(messages) == 1 and len(messages[0].included) == 1
    text = format_notification(messages[0])
    heading = translate("status.today").format(
        date="17.11.2026", weekday=translate("schedule.weekday.1")
    )
    assert heading + "\n" + translate("schedule.basis") in text
    interval = "13:00–14:00" if kind == "outage" else "13:00–15:00"
    assert text.count(interval) == 1
    assert (
        translate("schedule.before.compact").format(
            kind=translate("schedule.label." + kind), minutes="15"
        )
        in text
    )
    assert messages[0].covers == (messages[0].included[0].identity,)


@pytest.mark.parametrize("hour", [12, 21])
def test_summary_intervals_omit_completed_periods_without_inventing_midnight_gap(
    hour: int,
) -> None:
    day = _snapshot().today
    assert day is not None
    text = format_intervals(day, after=_NOW.replace(hour=hour))
    assert "00:00–06:30" not in text
    assert "06:30–11:30" not in text
    assert "00:00–15:00" not in text
    assert "20:30–00:00" in text
    assert ("11:30–15:00" in text) is (hour == 12)


def test_midnight_outage_bounds_do_not_add_empty_electricity_periods() -> None:
    start = _NOW.replace(hour=0)
    day = DaySchedule(
        start.date(),
        ScheduleStatus.APPLIES,
        (Interval(start, start + timedelta(days=1)),),
    )
    rows = format_intervals(day).splitlines()
    assert len(rows) == 1
    assert "▪️ 00:00–00:00" in rows[0]
    assert "💡" not in rows[0]


@pytest.mark.parametrize(
    "key", ["schedule.changed", "schedule.tomorrow", "schedule.group_changed"]
)
def test_daily_notifications_include_first_and_last_planned_electricity_periods(
    key: str,
) -> None:
    from dataclasses import replace

    day = _snapshot().today
    assert day is not None
    tomorrow = replace(
        day,
        day=day.day + timedelta(days=1),
        outages=tuple(
            Interval(span.start + timedelta(days=1), span.end + timedelta(days=1))
            for span in day.outages
        ),
    )
    message = Notification(
        "fictional",
        key,
        {
            "group": "2.1",
            "date": day.day.isoformat(),
            "tomorrow_date": tomorrow.day.isoformat(),
            "after": _NOW.isoformat(),
        },
        days=(day, tomorrow),
    )
    text = format_notification(message)
    count = 2 if key == "schedule.group_changed" else 1
    assert text.count("💡 00:00–06:30") == count
    assert text.count("💡 20:30–00:00") == count
    assert translate("schedule.basis") in text
