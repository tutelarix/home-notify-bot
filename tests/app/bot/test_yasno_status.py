from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.bot.yasno_formatting import message_text_length
from app.bot.yasno_status import (
    StatusSnapshot,
    format_schedule_overview,
    format_status,
    format_status_messages,
)
from app.i18n.messages import translate
from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus


@pytest.fixture
def schedule_now(kyiv_zone: ZoneInfo) -> datetime:
    return datetime(2026, 11, 16, 14, tzinfo=kyiv_zone)


def _assert_no_next_event(text: str) -> None:
    for key in (
        "status.next.outage",
        "status.next.restoration",
        "status.next_date.outage",
        "status.next_date.restoration",
    ):
        assert translate(key).partition("{time}")[0] not in text


def test_status_keeps_source_day_and_displays_event_in_configured_zone(
    kyiv_zone: ZoneInfo,
) -> None:
    now = datetime(2026, 11, 17, 0, 15, tzinfo=kyiv_zone)
    outage = Interval(now.replace(minute=30), now.replace(hour=1, minute=30))
    day = DaySchedule(now.date(), ScheduleStatus.APPLIES, (outage,))
    snapshot = StatusSnapshot("2.1", (day,), now, now)
    display_zone = ZoneInfo("UTC")

    text = format_status(
        snapshot, now=now, source_zone=kyiv_zone, time_zone=display_zone
    )

    heading = translate("schedule.date").format(
        date="17.11.2026", weekday=translate("schedule.weekday.1")
    )
    assert heading in text
    assert "16.11.2026 о 22:30–23:30" in text
    assert translate("status.next.outage").format(time="22:30") in text


def test_confirmed_today_and_stale_tomorrow_are_distinguished_in_both_views(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    start = (schedule_now + timedelta(days=1)).replace(hour=8)
    today = DaySchedule(schedule_now.date(), ScheduleStatus.NO_OUTAGES, ())
    tomorrow = DaySchedule(
        start.date(), ScheduleStatus.APPLIES, (Interval(start, start.replace(hour=10)),)
    )
    snapshot = StatusSnapshot(
        "2.1",
        (today, tomorrow),
        schedule_now,
        schedule_now,
        failed=True,
        confirmed_today=today.day,
    )
    overview = format_schedule_overview(
        snapshot, now=schedule_now, source_zone=kyiv_zone
    )
    assert translate("status.check_failed_date").format(date="17.11") in overview
    assert "08:00" not in overview
    detailed = format_status(snapshot, now=schedule_now, source_zone=kyiv_zone)
    current, following = detailed.split("🗓", 1)
    assert translate("status.no_outages") in current
    assert translate("schedule.stale") not in current
    assert translate("schedule.stale") in following and "08:00–10:00" in following
    _assert_no_next_event(detailed)


@pytest.mark.parametrize("stopped", [True, False])
def test_cached_emergency_is_labeled_in_both_views(
    kyiv_zone: ZoneInfo, schedule_now: datetime, stopped: bool
) -> None:
    today = DaySchedule(schedule_now.date(), ScheduleStatus.EMERGENCY, ())
    snapshot = StatusSnapshot(
        "2.1",
        (today,),
        schedule_now,
        schedule_now,
        failed=not stopped,
        emergency=True,
        unavailable=stopped,
        confirmed_today=today.day if stopped else None,
    )
    for render in (format_schedule_overview, format_status):
        text = render(snapshot, now=schedule_now, source_zone=kyiv_zone)
        assert translate("overview.emergency_stale") in text
        assert translate("status.emergency") not in text
        _assert_no_next_event(text)


def test_failed_tomorrow_check_does_not_show_cached_emergency_forecast(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    now = schedule_now.replace(hour=19)
    today = DaySchedule(now.date(), ScheduleStatus.NO_OUTAGES, ())
    tomorrow = DaySchedule(today.day + timedelta(days=1), ScheduleStatus.EMERGENCY, ())
    snapshot = StatusSnapshot(
        "2.1", (today, tomorrow), checked_at=now, failed=True, confirmed_today=today.day
    )

    text = format_status(snapshot, now=now, source_zone=kyiv_zone)

    assert translate("status.check_failed_date").format(date="17.11") in text
    assert translate("status.emergency") not in text
    _, forecast = text.split("🗓", 1)
    assert translate("status.unknown") in forecast


def test_emergency_requires_confirmed_cancellation_before_claiming_next_event(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    start = schedule_now.replace(hour=15)
    today = DaySchedule(
        schedule_now.date(),
        ScheduleStatus.APPLIES,
        (Interval(start, start.replace(hour=17)),),
    )
    snapshot = StatusSnapshot(
        "2.1", (today,), schedule_now, schedule_now, failed=True, emergency=True
    )
    for render, key in (
        (format_schedule_overview, "overview.next.outage"),
        (format_status, "status.next.outage"),
    ):
        event = translate(key).format(time="15:00")
        stale = render(snapshot, now=schedule_now, source_zone=kyiv_zone)
        assert translate("overview.emergency_stale") in stale and event not in stale
        fresh = replace(snapshot, emergency=False, confirmed_today=today.day)
        assert event in render(fresh, now=schedule_now, source_zone=kyiv_zone)


def test_yesterdays_forecast_does_not_establish_current_emergency(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    yesterday = schedule_now - timedelta(days=1)
    previous = DaySchedule(yesterday.date(), ScheduleStatus.NO_OUTAGES, ())
    forecast = DaySchedule(schedule_now.date(), ScheduleStatus.EMERGENCY, ())
    snapshot = StatusSnapshot(
        "2.1",
        (previous, forecast),
        yesterday,
        yesterday,
        confirmed_today=previous.day,
        confirmed_tomorrow=forecast.day,
    )
    for render in (format_schedule_overview, format_status):
        text = render(snapshot, now=schedule_now, source_zone=kyiv_zone)
        assert translate("status.emergency") not in text
        assert translate("overview.emergency_stale") not in text


@pytest.mark.parametrize(
    "confirmation", ["forecast", "current", "current_with_partial_failure"]
)
def test_emergency_is_current_only_after_confirmation_for_today(
    kyiv_zone: ZoneInfo, schedule_now: datetime, confirmation: str
) -> None:
    now = schedule_now.replace(hour=0, minute=10)
    yesterday = now - timedelta(days=1)
    previous = DaySchedule(yesterday.date(), ScheduleStatus.EMERGENCY, ())
    current = DaySchedule(now.date(), ScheduleStatus.EMERGENCY, ())
    current_confirmed = confirmation != "forecast"
    view = StatusSnapshot(
        group="2.1",
        days=(previous, current),
        checked_at=now if current_confirmed else yesterday,
        successful_at=yesterday,
        failed=confirmation == "current_with_partial_failure",
        emergency=True,
        confirmed_today=current.day if current_confirmed else previous.day,
        confirmed_tomorrow=None if current_confirmed else current.day,
    )
    expected = "status.emergency" if current_confirmed else "overview.emergency_stale"
    unexpected = "overview.emergency_stale" if current_confirmed else "status.emergency"
    for render in (format_schedule_overview, format_status):
        text = render(view, now=now, source_zone=kyiv_zone)
        assert text.count(translate(expected)) == 1
        assert translate(unexpected) not in text
        _assert_no_next_event(text)


def test_next_outage_and_no_past_event(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    span = Interval(schedule_now.replace(hour=15), schedule_now.replace(hour=20))
    day = DaySchedule(schedule_now.date(), ScheduleStatus.APPLIES, (span,))
    snapshot = StatusSnapshot("2.1", (day,), schedule_now, schedule_now)
    text = format_status(snapshot, now=schedule_now, source_zone=kyiv_zone)
    lines = text.splitlines()
    assert lines[0] == translate("status.location").format(group="2.1")
    assert lines[2] == translate("schedule.basis")
    assert lines[1] == translate("status.today").format(
        date="16.11.2026", weekday=translate("schedule.weekday.0")
    )
    assert "    💡 00:00–15:00" in text
    assert "    ▪️ 15:00–20:00" in text
    assert "    💡 20:00–00:00" in text
    assert "<i>" not in text
    assert translate("status.next.outage").format(time="15:00") in text
    _assert_no_next_event(
        format_status(
            snapshot, now=schedule_now.replace(hour=21), source_zone=kyiv_zone
        )
    )


def test_today_unknown_does_not_hide_tomorrow(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    tomorrow = schedule_now + timedelta(days=1)
    day = DaySchedule(tomorrow.date(), ScheduleStatus.APPLIES, ())
    text = format_status(
        StatusSnapshot("2.1", (day,), failed=True),
        now=schedule_now,
        source_zone=kyiv_zone,
    )
    assert (
        translate("status.today").format(
            date="16.11.2026", weekday=translate("schedule.weekday.0")
        )
        + "\n"
        + translate("status.unknown")
        in text
    )
    assert (
        translate("status.tomorrow").format(
            date="17.11.2026", weekday=translate("schedule.weekday.1")
        )
        in text
    )
    assert translate("status.empty") in text
    _assert_no_next_event(text)


def test_schedule_reply_respects_caller_text_limit(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    start = schedule_now.replace(hour=0)
    outages = tuple(
        Interval(start + timedelta(hours=hour), start + timedelta(hours=hour + 1))
        for hour in range(0, 24, 2)
    )
    day = DaySchedule(start.date(), ScheduleStatus.APPLIES, outages)
    snapshot = StatusSnapshot("2.1", (day,), schedule_now, schedule_now)
    max_text_length = 200

    pages = format_status_messages(
        snapshot,
        now=schedule_now,
        max_text_length=max_text_length,
        source_zone=kyiv_zone,
    )

    assert len(pages) > 1
    assert all(message_text_length(page) <= max_text_length for page in pages)
    assert all("16.11.2026" in page for page in pages)
    assert sum(page.count("▪️") for page in pages) == len(outages)


def test_emergency_is_not_duplicated_or_resumed_by_waiting(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    day = DaySchedule(schedule_now.date(), ScheduleStatus.EMERGENCY, ())
    text = format_status(
        StatusSnapshot("2.1", (day,), emergency=True, confirmed_today=day.day),
        now=schedule_now,
        source_zone=kyiv_zone,
    )
    assert text.count(translate("status.emergency")) == 1
    waiting = DaySchedule(schedule_now.date(), ScheduleStatus.WAITING, ())
    text = format_status(
        StatusSnapshot("2.1", (waiting,), emergency=True, failed=True),
        now=schedule_now,
        source_zone=kyiv_zone,
    )
    assert translate("overview.emergency_stale") in text
    _assert_no_next_event(text)


def test_waiting_tomorrow_is_only_shown_from_19_kyiv_time(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    day = DaySchedule(
        (schedule_now + timedelta(days=1)).date(), ScheduleStatus.WAITING, ()
    )
    snapshot = StatusSnapshot("2.1", (day,), schedule_now, schedule_now)
    label = translate("status.tomorrow").format(
        date="17.11.2026", weekday=translate("schedule.weekday.1")
    )
    before = format_status(
        snapshot,
        now=schedule_now.replace(hour=18, minute=59),
        source_zone=kyiv_zone,
    )
    after = format_status(
        snapshot, now=schedule_now.replace(hour=19, minute=0), source_zone=kyiv_zone
    )
    waiting = translate("status.waiting_tomorrow")
    assert label not in before and waiting not in before
    assert label in after and waiting in after
    assert label not in format_status(
        snapshot, now=schedule_now.replace(hour=0, minute=7), source_zone=kyiv_zone
    )
    published = DaySchedule(day.day, ScheduleStatus.APPLIES, ())
    assert label in format_status(
        StatusSnapshot("2.1", (published,)),
        now=schedule_now,
        source_zone=kyiv_zone,
    )


def test_failed_tomorrow_check_hides_cached_waiting_after_19_kyiv_time(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    now = schedule_now.replace(hour=19)
    today = DaySchedule(now.date(), ScheduleStatus.NO_OUTAGES, ())
    tomorrow = DaySchedule(today.day + timedelta(days=1), ScheduleStatus.WAITING, ())
    snapshot = StatusSnapshot(
        "2.1",
        (today, tomorrow),
        checked_at=now,
        successful_at=now,
        confirmed_today=today.day,
        confirmed_tomorrow=tomorrow.day,
    )
    assert translate("status.waiting_tomorrow") in format_status(
        snapshot, now=now, source_zone=kyiv_zone
    )

    later = now + timedelta(minutes=10)
    failed = replace(snapshot, checked_at=later, failed=True, confirmed_tomorrow=None)
    text = format_status(failed, now=later, source_zone=kyiv_zone)

    assert translate("status.check_failed_date").format(date="17.11") in text
    assert translate("status.no_outages") in text
    assert translate("status.waiting_tomorrow") not in text
    assert "🗓" not in text


def test_each_day_has_schedule_basis_or_stale_label(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    day = DaySchedule(schedule_now.date(), ScheduleStatus.APPLIES, ())
    tomorrow = DaySchedule(
        (schedule_now + timedelta(days=1)).date(), ScheduleStatus.APPLIES, ()
    )
    text = format_status(
        StatusSnapshot("2.1", (day, tomorrow), schedule_now, schedule_now),
        now=schedule_now,
        source_zone=kyiv_zone,
    )
    assert text.count(translate("schedule.basis")) == 2
    failed = format_status(
        StatusSnapshot("2.1", (day, tomorrow), schedule_now, schedule_now, failed=True),
        now=schedule_now,
        source_zone=kyiv_zone,
    )
    assert translate("schedule.basis") not in failed
    assert failed.count(translate("schedule.stale")) == 2


def test_overview_dates_tomorrow_event_and_omits_it_when_suspended(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    now = schedule_now.replace(hour=23)
    tomorrow = now + timedelta(days=1)
    start = tomorrow.replace(hour=8)
    end = tomorrow.replace(hour=10)
    today = DaySchedule(now.date(), ScheduleStatus.NO_OUTAGES, ())
    next_day = DaySchedule(
        tomorrow.date(), ScheduleStatus.APPLIES, (Interval(start, end),)
    )
    snapshot = StatusSnapshot("2.1", (today, next_day), now, now)
    assert format_schedule_overview(
        snapshot, now=now, source_zone=kyiv_zone
    ) == translate("overview.next_date.outage").format(time="17.11.2026 о 08:00")
    assert format_schedule_overview(
        replace(snapshot, emergency=True), now=now, source_zone=kyiv_zone
    ) == translate("overview.emergency_stale")


def test_midnight_boundary_needs_following_day_evidence(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    now = schedule_now.replace(hour=23)
    midnight = (now + timedelta(days=1)).replace(hour=0)
    start = now.replace(hour=22)
    day = DaySchedule(now.date(), ScheduleStatus.APPLIES, (Interval(start, midnight),))
    snapshot = StatusSnapshot("2.1", (day,), now, now)
    _assert_no_next_event(format_status(snapshot, now=now, source_zone=kyiv_zone))
    assert format_schedule_overview(
        snapshot, now=now, source_zone=kyiv_zone
    ) == translate("overview.no_planned_event")


def test_overview_keeps_confirmed_emergency_when_tomorrow_check_fails(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    today = DaySchedule(schedule_now.date(), ScheduleStatus.EMERGENCY, ())
    start = (schedule_now + timedelta(days=1)).replace(hour=8)
    tomorrow = DaySchedule(
        start.date(), ScheduleStatus.APPLIES, (Interval(start, start.replace(hour=10)),)
    )
    snapshot = StatusSnapshot(
        "2.1",
        (today, tomorrow),
        schedule_now,
        schedule_now,
        failed=True,
        emergency=True,
        confirmed_today=today.day,
    )
    text = format_schedule_overview(snapshot, now=schedule_now, source_zone=kyiv_zone)
    assert translate("status.check_failed_date").format(date="17.11") in text
    assert translate("status.emergency") in text
    assert "08:00" not in text


def test_overview_omits_midnight_transition_if_tomorrow_check_failed(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    now = schedule_now.replace(hour=23)
    midnight = (now + timedelta(days=1)).replace(hour=0)
    today = DaySchedule(
        now.date(), ScheduleStatus.APPLIES, (Interval(now.replace(hour=22), midnight),)
    )
    cached_tomorrow = DaySchedule(midnight.date(), ScheduleStatus.NO_OUTAGES, ())
    snapshot = StatusSnapshot(
        "2.1",
        (today, cached_tomorrow),
        now,
        now,
        failed=True,
        confirmed_today=today.day,
    )
    assert format_schedule_overview(
        snapshot, now=now, source_zone=kyiv_zone
    ) == translate("status.check_failed_date").format(date="17.11")
