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


@pytest.fixture
def schedule_now(kyiv_zone: ZoneInfo) -> datetime:
    return datetime(2026, 11, 17, 6, tzinfo=kyiv_zone)


def _snapshot(schedule_now: datetime) -> Snapshot:
    day = DaySchedule(
        schedule_now.date(),
        ScheduleStatus.APPLIES,
        (
            Interval(
                schedule_now.replace(hour=6, minute=30),
                schedule_now.replace(hour=11, minute=30),
            ),
            Interval(
                schedule_now.replace(hour=15), schedule_now.replace(hour=20, minute=30)
            ),
        ),
    )
    return Snapshot("2.1", schedule_now, schedule_now, day, None, ())


def test_yasno_partial_checks_warn_about_incomplete_verification(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    from dataclasses import replace

    today = DaySchedule(schedule_now.date(), ScheduleStatus.NO_OUTAGES, ())
    tomorrow = DaySchedule(today.day + timedelta(days=1), ScheduleStatus.WAITING, ())
    full = Snapshot("2.1", schedule_now, schedule_now, today, tomorrow, ())
    planner = Planner("fictional", source_zone=kyiv_zone)
    planner.reconcile(full, now=schedule_now, elapsed=0)

    for elapsed in (10, 610, 1209):
        at = schedule_now + timedelta(seconds=elapsed)
        partial = replace(
            full, retrieved_at=at, updated_at=at, tomorrow=None, issues=("tomorrow",)
        )
        accepted, messages = planner.reconcile(partial, now=at, elapsed=elapsed)
        assert accepted.today == today
        assert messages == ()
        assert planner.health(elapsed=elapsed) == ()
    (warning,) = planner.health(elapsed=1210)
    assert planner.health(elapsed=1220) == ()

    at = schedule_now + timedelta(seconds=1810)
    restored = replace(full, retrieved_at=at, updated_at=at)
    _, (recovery,) = planner.reconcile(restored, now=at, elapsed=1810)
    assert planner.reconcile(restored, now=at, elapsed=1810)[1] == ()
    assert [
        format_notification(message, source_zone=kyiv_zone)
        for message in (warning, recovery)
    ] == [
        translate("schedule.source_failed"),
        translate("schedule.source_recovered"),
    ]


def test_interval_rows_cover_full_day_with_indented_outages_and_electricity(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    day = _snapshot(schedule_now).today
    assert day is not None
    assert format_intervals(day, source_zone=kyiv_zone).splitlines() == [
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


def test_event_messages_show_period_and_previous_duration_without_duplicate_times(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    planner = Planner("fictional", source_zone=kyiv_zone)
    planner.update(_snapshot(schedule_now), now=schedule_now)
    before = planner.due(now=schedule_now.replace(hour=11))[0]
    text = format_notification(before, source_zone=kyiv_zone)
    assert (
        translate("schedule.before").format(
            kind=translate("schedule.label.restoration").lower(), minutes="30"
        )
        in text
    )
    assert "💡 11:30–15:00" in text
    assert translate("schedule.qualifier").casefold() in text.splitlines()[1].casefold()
    assert "YASNO" not in text and "<i>" not in text
    at = planner.due(now=schedule_now.replace(hour=11, minute=30))[0]
    text = format_notification(at, source_zone=kyiv_zone)
    assert text.count("<b>") == 1
    assert translate("schedule.qualifier") in text.splitlines()[1]
    assert translate("schedule.qualifier") not in text.splitlines()[-1]
    assert (
        translate("schedule.previous.restoration").format(
            duration=translate("schedule.hours").format(count=5)
        )
        in text
    )
    assert "15:00" in text and text.count("15:00") == 1
    outage = planner.due(now=schedule_now.replace(hour=15))[0]
    text = format_notification(outage, source_zone=kyiv_zone)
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
    last_restoration = planner.due(now=schedule_now.replace(hour=20, minute=30))[0]
    text = format_notification(last_restoration, source_zone=kyiv_zone)
    assert text.count("20:30") == 1
    assert "💡 20:30" not in text


def test_unknown_previous_period_is_omitted_and_group_is_escaped(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    from dataclasses import replace

    planner = Planner("fictional", source_zone=kyiv_zone)
    planner.update(replace(_snapshot(schedule_now), group="<house>&"), now=schedule_now)
    message = planner.due(now=schedule_now.replace(minute=30))[0]
    text = format_notification(message, source_zone=kyiv_zone)
    assert "&lt;house&gt;&amp;" in text and "<house>" not in text
    assert translate("schedule.previous.outage").partition("{duration}")[0] not in text


def test_next_day_event_has_date_and_real_elapsed_duration_handles_dst(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    from dataclasses import replace

    tomorrow = schedule_now + timedelta(days=1)
    day = DaySchedule(
        tomorrow.date(),
        ScheduleStatus.APPLIES,
        (Interval(tomorrow.replace(hour=0, minute=10), tomorrow.replace(hour=2)),),
    )
    planner = Planner("fictional", source_zone=kyiv_zone)
    planner.update(replace(_snapshot(schedule_now), tomorrow=day), now=schedule_now)
    messages = planner.due(now=schedule_now.replace(hour=23, minute=50))
    assert len(messages) == 1
    text = format_notification(messages[0], source_zone=kyiv_zone)
    assert "18.11.2026" in text and "00:10–02:00" in text
    start = datetime(2026, 10, 25, 2, tzinfo=kyiv_zone)
    end = datetime(2026, 10, 25, 4, tzinfo=kyiv_zone)
    assert format_duration(start, end) == translate("schedule.hours").format(count=3)


@pytest.mark.parametrize("kind", ["outage", "restoration"])
def test_changed_summary_has_inline_weekday_and_no_repeated_event_interval(
    kyiv_zone: ZoneInfo,
    schedule_now: datetime,
    kind: str,
) -> None:
    from dataclasses import replace

    now = schedule_now.replace(hour=12, minute=45)
    planner = Planner("fictional", source_zone=kyiv_zone)
    planner.update(
        replace(
            _snapshot(schedule_now),
            today=DaySchedule(now.date(), ScheduleStatus.NO_OUTAGES, ()),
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
    messages = planner.update(replace(_snapshot(schedule_now), today=day), now=now)
    assert len(messages) == 1 and len(messages[0].included) == 1
    text = format_notification(messages[0], source_zone=kyiv_zone)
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
    kyiv_zone: ZoneInfo,
    schedule_now: datetime,
    hour: int,
) -> None:
    day = _snapshot(schedule_now).today
    assert day is not None
    text = format_intervals(
        day, after=schedule_now.replace(hour=hour), source_zone=kyiv_zone
    )
    assert "00:00–06:30" not in text
    assert "06:30–11:30" not in text
    assert "00:00–15:00" not in text
    assert "20:30–00:00" in text
    assert ("11:30–15:00" in text) is (hour == 12)


def test_midnight_outage_bounds_do_not_add_empty_electricity_periods(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    start = schedule_now.replace(hour=0)
    day = DaySchedule(
        start.date(),
        ScheduleStatus.APPLIES,
        (Interval(start, start + timedelta(days=1)),),
    )
    rows = format_intervals(day, source_zone=kyiv_zone).splitlines()
    assert len(rows) == 1
    assert "▪️ 00:00–00:00" in rows[0]
    assert "💡" not in rows[0]


def test_repeated_display_hour_distinguishes_outage_boundaries(
    kyiv_zone: ZoneInfo,
) -> None:
    time_zone = ZoneInfo("America/Toronto")
    start = datetime(2026, 11, 1, 7, 45, tzinfo=kyiv_zone)
    end = start + timedelta(minutes=30)
    day = DaySchedule(start.date(), ScheduleStatus.APPLIES, (Interval(start, end),))
    snapshot = Snapshot("2.1", start, start, day, None, ())
    period = "01:45 (UTC-04:00)–01:15 (UTC-05:00)"
    duration = translate("schedule.minutes").format(count=30)
    row = f"▪️ {period} ({duration})"

    rows = format_intervals(day, source_zone=kyiv_zone, time_zone=time_zone)
    assert row in rows

    planner = Planner("fictional", source_zone=kyiv_zone)
    planner.update(snapshot, now=start - timedelta(hours=1))
    before = planner.due(now=start - timedelta(minutes=30))[0]
    at = planner.due(now=start)[0]
    assert row in format_notification(
        before, source_zone=kyiv_zone, time_zone=time_zone
    )
    notice = format_notification(at, source_zone=kyiv_zone, time_zone=time_zone)
    assert (
        translate("schedule.at").format(
            icon="🔴", kind=translate("schedule.label.outage")
        )
        in notice
    )


@pytest.mark.parametrize(
    "key", ["schedule.changed", "schedule.tomorrow", "schedule.group_changed"]
)
def test_daily_notifications_include_first_and_last_planned_electricity_periods(
    kyiv_zone: ZoneInfo,
    schedule_now: datetime,
    key: str,
) -> None:
    from dataclasses import replace

    day = _snapshot(schedule_now).today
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
            "after": schedule_now.isoformat(),
        },
        days=(day, tomorrow),
    )
    text = format_notification(message, source_zone=kyiv_zone)
    count = 2 if key == "schedule.group_changed" else 1
    assert text.count("💡 00:00–06:30") == count
    assert text.count("💡 20:30–00:00") == count
    assert translate("schedule.basis") in text
