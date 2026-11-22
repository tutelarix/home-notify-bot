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


@pytest.mark.parametrize(
    ("state", "message_key", "expected_time"),
    [
        ("failed", "status.last_successful_check", "20.11.2026 о 13:43"),
        ("unavailable", "status.last_successful_check", "20.11.2026 о 13:43"),
        ("successful", "status.checked", "20.11.2026 о 15:52"),
        ("never_successful", "status.never_checked", None),
    ],
)
def test_power_schedule_labels_last_success_after_failed_checks(
    kyiv_zone: ZoneInfo, state: str, message_key: str, expected_time: str | None
) -> None:
    checked = datetime(2026, 11, 20, 15, 52, tzinfo=kyiv_zone)
    earlier = checked.replace(hour=13, minute=43)
    day = DaySchedule(checked.date(), ScheduleStatus.NO_OUTAGES, ())
    successful_at = {
        "failed": earlier,
        "unavailable": earlier,
        "successful": checked,
        "never_successful": None,
    }[state]
    snapshot = StatusSnapshot(
        "2.1",
        (day,) if successful_at is not None else (),
        checked_at=checked,
        successful_at=successful_at,
        failed=state in ("failed", "never_successful"),
        unavailable=state == "unavailable",
    )
    (message,) = format_status_messages(
        snapshot, now=checked, source_zone=kyiv_zone, max_text_length=4096
    )
    assert message.splitlines()[-1] == translate(message_key).format(time=expected_time)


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
    assert translate("status.check_failed_section") in following
    assert "08:00–10:00" in following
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
        assert translate("overview.emergency") not in text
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
    for render, label, event in (
        (format_schedule_overview, "overview.emergency_stale", "15:00–17:00"),
        (
            format_status,
            "overview.emergency_stale",
            translate("status.next.outage").format(time="15:00"),
        ),
    ):
        stale = render(snapshot, now=schedule_now, source_zone=kyiv_zone)
        assert translate(label) in stale and event not in stale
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
    for render, active, stale in (
        (
            format_schedule_overview,
            "overview.emergency",
            "overview.emergency_stale",
        ),
        (format_status, "status.emergency", "overview.emergency_stale"),
    ):
        expected, unexpected = (active, stale) if current_confirmed else (stale, active)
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
    assert failed.count(translate("status.prior_schedule")) == 2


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
    ).splitlines()[-2:] == [
        translate("overview.following.outage"),
        translate("schedule.period").format(
            indent="",
            icon="▪️",
            start="17.11.2026 · 08:00",
            end="10:00",
            duration=translate("schedule.hours").format(count=2),
        ),
    ]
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
    compact = format_schedule_overview(snapshot, now=now, source_zone=kyiv_zone)
    assert compact.splitlines() == [
        translate("overview.current.outage"),
        translate("overview.outage_from").format(time="22:00"),
    ]


@pytest.mark.parametrize("restoration_known", [True, False])
def test_overview_after_startup_does_not_infer_an_outage_start_at_midnight(
    kyiv_zone: ZoneInfo,
    schedule_now: datetime,
    restoration_known: bool,
) -> None:
    midnight = schedule_now.replace(hour=0, minute=0)
    now = midnight + timedelta(minutes=15)
    end = midnight + (timedelta(hours=2) if restoration_known else timedelta(days=1))
    today = DaySchedule(now.date(), ScheduleStatus.APPLIES, (Interval(midnight, end),))
    snapshot = StatusSnapshot("2.1", (today,), now, now, confirmed_today=today.day)
    text = format_schedule_overview(snapshot, now=now, source_zone=kyiv_zone)
    expected = [translate("overview.current.outage")]
    if restoration_known:
        expected.append(translate("overview.next.restoration").format(time="02:00"))
    assert text.splitlines() == expected


def test_overview_preserves_confirmed_outage_duration_after_midnight(
    kyiv_zone: ZoneInfo, schedule_now: datetime
) -> None:
    before = schedule_now.replace(hour=23, minute=59)
    midnight = (before + timedelta(days=1)).replace(hour=0, minute=0)
    yesterday = DaySchedule(
        before.date(),
        ScheduleStatus.APPLIES,
        (Interval(before.replace(hour=22, minute=0), midnight),),
    )
    current = DaySchedule(
        midnight.date(),
        ScheduleStatus.APPLIES,
        (Interval(midnight, midnight.replace(hour=2)),),
    )
    snapshot = StatusSnapshot(
        "2.1",
        (yesterday, current),
        before,
        before,
        confirmed_today=yesterday.day,
        confirmed_tomorrow=current.day,
    )
    after = midnight + timedelta(minutes=1)
    refreshed = replace(
        snapshot,
        days=(current,),
        checked_at=after,
        successful_at=after,
        confirmed_today=current.day,
        confirmed_tomorrow=None,
        previous_day=yesterday,
    )
    for view, now, expected_start in (
        (snapshot, before, "22:00"),
        (snapshot, after, "16.11.2026 · 22:00"),
        (refreshed, after, "16.11.2026 · 22:00"),
    ):
        text = format_schedule_overview(view, now=now, source_zone=kyiv_zone)
        assert (
            translate("schedule.period").format(
                indent="",
                icon="▪️",
                start=expected_start,
                end="17.11.2026 о 02:00",
                duration=translate("schedule.hours").format(count=4),
            )
            in text
        )


@pytest.mark.parametrize("published_no_outages", [False, True])
def test_overview_names_the_reason_when_no_transition_is_scheduled(
    kyiv_zone: ZoneInfo, schedule_now: datetime, published_no_outages: bool
) -> None:
    now = schedule_now.replace(hour=23)
    if published_no_outages:
        day = DaySchedule(now.date(), ScheduleStatus.NO_OUTAGES, ())
        expected = translate("overview.no_outages")
    else:
        day = DaySchedule(
            now.date(),
            ScheduleStatus.APPLIES,
            (Interval(now.replace(hour=13), now.replace(hour=15)),),
        )
        expected = translate("overview.tomorrow_unpublished")
    tomorrow = DaySchedule(now.date() + timedelta(days=1), ScheduleStatus.WAITING, ())
    snapshot = StatusSnapshot("2.1", (day, tomorrow), now, now)
    assert (
        format_schedule_overview(snapshot, now=now, source_zone=kyiv_zone) == expected
    )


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
    assert translate("overview.emergency") in text
    assert translate("overview.emergency_stale") not in text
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
    text = format_schedule_overview(snapshot, now=now, source_zone=kyiv_zone)
    assert text.splitlines() == [
        translate("status.check_failed_date").format(date="17.11"),
        translate("overview.current.outage"),
        translate("overview.outage_from").format(time="22:00"),
    ]
