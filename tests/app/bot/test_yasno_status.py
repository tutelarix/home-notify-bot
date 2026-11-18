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

_KYIV = ZoneInfo("Europe/Kyiv")
_NOW = datetime(2026, 11, 16, 14, tzinfo=_KYIV)


def _assert_no_next_event(text: str) -> None:
    for key in (
        "status.next.outage",
        "status.next.restoration",
        "status.next_date.outage",
        "status.next_date.restoration",
    ):
        assert translate(key).partition("{time}")[0] not in text


def test_confirmed_today_and_stale_tomorrow_are_distinguished_in_both_views() -> None:
    start = (_NOW + timedelta(days=1)).replace(hour=8)
    today = DaySchedule(_NOW.date(), ScheduleStatus.NO_OUTAGES, ())
    tomorrow = DaySchedule(
        start.date(), ScheduleStatus.APPLIES, (Interval(start, start.replace(hour=10)),)
    )
    snapshot = StatusSnapshot(
        "2.1", (today, tomorrow), _NOW, _NOW, failed=True, confirmed_today=today.day
    )
    overview = format_schedule_overview(snapshot, now=_NOW)
    assert translate("status.check_failed") in overview and "08:00" not in overview
    detailed = format_status(snapshot, now=_NOW)
    current, following = detailed.split("🗓", 1)
    assert translate("status.no_outages") in current
    assert translate("schedule.stale") not in current
    assert translate("schedule.stale") in following and "08:00–10:00" in following
    _assert_no_next_event(detailed)


@pytest.mark.parametrize("stopped", [True, False])
def test_cached_emergency_is_labeled_in_both_views(stopped: bool) -> None:
    today = DaySchedule(_NOW.date(), ScheduleStatus.EMERGENCY, ())
    snapshot = StatusSnapshot(
        "2.1",
        (today,),
        _NOW,
        _NOW,
        failed=not stopped,
        emergency=True,
        unavailable=stopped,
        confirmed_today=today.day if stopped else None,
    )
    for render in (format_schedule_overview, format_status):
        text = render(snapshot, now=_NOW)
        assert translate("overview.emergency_stale") in text
        assert translate("status.emergency") not in text
        _assert_no_next_event(text)


def test_emergency_requires_confirmed_cancellation_before_claiming_next_event() -> None:
    start = _NOW.replace(hour=15)
    today = DaySchedule(
        _NOW.date(), ScheduleStatus.APPLIES, (Interval(start, start.replace(hour=17)),)
    )
    snapshot = StatusSnapshot("2.1", (today,), _NOW, _NOW, failed=True, emergency=True)
    for render, key in (
        (format_schedule_overview, "overview.next.outage"),
        (format_status, "status.next.outage"),
    ):
        event = translate(key).format(time="15:00")
        stale = render(snapshot, now=_NOW)
        assert translate("overview.emergency_stale") in stale and event not in stale
        fresh = replace(snapshot, emergency=False, confirmed_today=today.day)
        assert event in render(fresh, now=_NOW)


def test_next_outage_and_no_past_event() -> None:
    span = Interval(_NOW.replace(hour=15), _NOW.replace(hour=20))
    day = DaySchedule(_NOW.date(), ScheduleStatus.APPLIES, (span,))
    snapshot = StatusSnapshot("2.1", (day,), _NOW, _NOW)
    text = format_status(snapshot, now=_NOW)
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
    _assert_no_next_event(format_status(snapshot, now=_NOW.replace(hour=21)))


def test_today_unknown_does_not_hide_tomorrow() -> None:
    tomorrow = _NOW + timedelta(days=1)
    day = DaySchedule(tomorrow.date(), ScheduleStatus.APPLIES, ())
    text = format_status(StatusSnapshot("2.1", (day,), failed=True), now=_NOW)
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


def test_schedule_reply_respects_caller_text_limit() -> None:
    start = _NOW.replace(hour=0)
    outages = tuple(
        Interval(start + timedelta(hours=hour), start + timedelta(hours=hour + 1))
        for hour in range(0, 24, 2)
    )
    day = DaySchedule(start.date(), ScheduleStatus.APPLIES, outages)
    snapshot = StatusSnapshot("2.1", (day,), _NOW, _NOW)
    max_text_length = 200

    pages = format_status_messages(snapshot, now=_NOW, max_text_length=max_text_length)

    assert len(pages) > 1
    assert all(message_text_length(page) <= max_text_length for page in pages)
    assert all("16.11.2026" in page for page in pages)
    assert sum(page.count("▪️") for page in pages) == len(outages)


def test_emergency_is_not_duplicated_or_resumed_by_waiting() -> None:
    day = DaySchedule(_NOW.date(), ScheduleStatus.EMERGENCY, ())
    text = format_status(StatusSnapshot("2.1", (day,), emergency=True), now=_NOW)
    assert text.count(translate("status.emergency")) == 1
    waiting = DaySchedule(_NOW.date(), ScheduleStatus.WAITING, ())
    text = format_status(
        StatusSnapshot("2.1", (waiting,), emergency=True, failed=True), now=_NOW
    )
    assert translate("overview.emergency_stale") in text
    _assert_no_next_event(text)


def test_waiting_tomorrow_is_only_shown_from_19_kyiv_time() -> None:
    day = DaySchedule((_NOW + timedelta(days=1)).date(), ScheduleStatus.WAITING, ())
    snapshot = StatusSnapshot("2.1", (day,), _NOW, _NOW)
    label = translate("status.tomorrow").format(
        date="17.11.2026", weekday=translate("schedule.weekday.1")
    )
    assert label not in format_status(snapshot, now=_NOW.replace(hour=18, minute=59))
    assert label in format_status(snapshot, now=_NOW.replace(hour=19))
    assert label not in format_status(snapshot, now=_NOW.replace(hour=0, minute=7))
    published = DaySchedule(day.day, ScheduleStatus.APPLIES, ())
    assert label in format_status(StatusSnapshot("2.1", (published,)), now=_NOW)


def test_each_day_has_schedule_basis_or_stale_label() -> None:
    day = DaySchedule(_NOW.date(), ScheduleStatus.APPLIES, ())
    tomorrow = DaySchedule(
        (_NOW + timedelta(days=1)).date(), ScheduleStatus.APPLIES, ()
    )
    text = format_status(StatusSnapshot("2.1", (day, tomorrow), _NOW, _NOW), now=_NOW)
    assert text.count(translate("schedule.basis")) == 2
    failed = format_status(
        StatusSnapshot("2.1", (day, tomorrow), _NOW, _NOW, failed=True), now=_NOW
    )
    assert translate("schedule.basis") not in failed
    assert failed.count(translate("schedule.stale")) == 2


def test_overview_dates_tomorrow_event_and_omits_it_when_suspended() -> None:
    now = _NOW.replace(hour=23)
    tomorrow = now + timedelta(days=1)
    start = tomorrow.replace(hour=8)
    end = tomorrow.replace(hour=10)
    today = DaySchedule(now.date(), ScheduleStatus.NO_OUTAGES, ())
    next_day = DaySchedule(
        tomorrow.date(), ScheduleStatus.APPLIES, (Interval(start, end),)
    )
    snapshot = StatusSnapshot("2.1", (today, next_day), now, now)
    assert format_schedule_overview(snapshot, now=now) == translate(
        "overview.next_date.outage"
    ).format(time="17.11.2026 о 08:00")
    assert format_schedule_overview(
        replace(snapshot, emergency=True), now=now
    ) == translate("overview.emergency_stale")


def test_midnight_boundary_needs_following_day_evidence() -> None:
    now = _NOW.replace(hour=23)
    midnight = (now + timedelta(days=1)).replace(hour=0)
    start = now.replace(hour=22)
    day = DaySchedule(now.date(), ScheduleStatus.APPLIES, (Interval(start, midnight),))
    snapshot = StatusSnapshot("2.1", (day,), now, now)
    _assert_no_next_event(format_status(snapshot, now=now))
    assert format_schedule_overview(snapshot, now=now) == translate(
        "overview.no_planned_event"
    )


def test_overview_keeps_confirmed_emergency_when_tomorrow_check_fails() -> None:
    today = DaySchedule(_NOW.date(), ScheduleStatus.EMERGENCY, ())
    start = (_NOW + timedelta(days=1)).replace(hour=8)
    tomorrow = DaySchedule(
        start.date(), ScheduleStatus.APPLIES, (Interval(start, start.replace(hour=10)),)
    )
    snapshot = StatusSnapshot(
        "2.1",
        (today, tomorrow),
        _NOW,
        _NOW,
        failed=True,
        emergency=True,
        confirmed_today=today.day,
    )
    text = format_schedule_overview(snapshot, now=_NOW)
    assert translate("status.check_failed") in text
    assert translate("status.emergency") in text
    assert "08:00" not in text


def test_overview_omits_midnight_transition_if_tomorrow_check_failed() -> None:
    now = _NOW.replace(hour=23)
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
    assert format_schedule_overview(snapshot, now=now) == translate(
        "status.check_failed"
    )
