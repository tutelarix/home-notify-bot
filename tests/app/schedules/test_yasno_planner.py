from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.schedules.yasno import Snapshot
from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus
from app.schedules.yasno_planner import Planner

_NOW = datetime(2026, 11, 16, 10, tzinfo=UTC)


def snapshot(
    status: ScheduleStatus = ScheduleStatus.APPLIES,
    *,
    group: str = "2.1",
    published: bool = False,
) -> Snapshot:
    """
    Construct fictional dated evidence for public planner tests.

    :param status: Explicit current-day state.
    :param group: Fictional selected group.
    :param published: Whether tomorrow has a published empty schedule.
    :return: Synthetic source snapshot, not a recorded emergency transition.
    """
    return Snapshot(
        group,
        _NOW,
        _NOW,
        DaySchedule(
            date(2026, 11, 16),
            status,
            (Interval(_NOW + timedelta(hours=1), _NOW + timedelta(hours=2)),)
            if status is ScheduleStatus.APPLIES
            else (),
        ),
        DaySchedule(
            date(2026, 11, 17),
            ScheduleStatus.NO_OUTAGES if published else ScheduleStatus.WAITING,
            (),
        ),
        (),
    )


def test_reminders_and_metadata_only_refresh(kyiv_zone: ZoneInfo) -> None:
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    assert planner.update(snapshot(), now=_NOW) == ()
    before = planner.due(now=_NOW + timedelta(minutes=30))
    assert len(before) == 1 and before[0].key == "schedule.before"
    assert planner.update(snapshot(), now=_NOW + timedelta(minutes=30)) == ()
    assert planner.due(now=_NOW + timedelta(minutes=30)) == ()
    at = planner.due(now=_NOW + timedelta(hours=1))
    assert len(at) == 1 and at[0].key == "schedule.at"


def test_synthetic_emergency_requires_positive_resumption(kyiv_zone: ZoneInfo) -> None:
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    assert (
        planner.update(snapshot(ScheduleStatus.EMERGENCY), now=_NOW)[0].key
        == "schedule.emergency"
    )
    assert planner.update(snapshot(ScheduleStatus.WAITING), now=_NOW) == ()
    assert planner.due(now=_NOW + timedelta(minutes=30)) == ()
    assert planner.update(snapshot(), now=_NOW)[0].key == "schedule.resumed"
    assert len(planner.due(now=_NOW + timedelta(minutes=30))) == 1


def test_failure_threshold_and_recovery(kyiv_zone: ZoneInfo) -> None:
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.failed(now=_NOW, elapsed=100)
    assert planner.health(elapsed=1299) == ()
    assert planner.health(elapsed=1300)[0].key == "schedule.source_failed"
    assert planner.health(elapsed=1900) == ()
    recovered = planner.update(snapshot(), now=_NOW)
    assert [item.key for item in recovered] == ["schedule.source_recovered"]
    assert planner.update(snapshot(), now=_NOW) == ()


def test_group_change_and_tomorrow_are_not_repeated(kyiv_zone: ZoneInfo) -> None:
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(snapshot(), now=_NOW)
    assert [item.key for item in planner.update(snapshot(group="3.1"), now=_NOW)] == [
        "schedule.group_changed"
    ]
    assert [
        item.key
        for item in planner.update(snapshot(group="3.1", published=True), now=_NOW)
    ] == ["schedule.tomorrow"]
    assert planner.update(snapshot(group="3.1", published=True), now=_NOW) == ()


def test_start_at_event_does_not_emit_both_reminders(kyiv_zone: ZoneInfo) -> None:
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(snapshot(), now=_NOW)
    messages = planner.due(now=_NOW + timedelta(hours=1))
    assert [item.key for item in messages] == ["schedule.at"]


def test_missing_current_day_does_not_resume_emergency(kyiv_zone: ZoneInfo) -> None:
    from dataclasses import replace

    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(snapshot(ScheduleStatus.EMERGENCY), now=_NOW)
    assert (
        planner.update(replace(snapshot(), today=None, issues=("today",)), now=_NOW)
        == ()
    )
    assert planner.emergency
    assert planner.due(now=_NOW + timedelta(minutes=30)) == ()
    assert (
        planner.update(snapshot(ScheduleStatus.NO_OUTAGES), now=_NOW)[0].key
        == "schedule.no_outages"
    )


def test_stale_reminders_and_partial_recovery(kyiv_zone: ZoneInfo) -> None:
    from dataclasses import replace

    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(snapshot(), now=_NOW)
    planner.failed(now=_NOW, elapsed=0)
    planner.health(elapsed=1200)
    assert (
        planner.update(
            replace(snapshot(), tomorrow=None, issues=("tomorrow",)), now=_NOW
        )
        == ()
    )
    assert planner.due(now=_NOW + timedelta(minutes=30))[0].stale
    assert planner.update(snapshot(), now=_NOW)[0].key == "schedule.source_recovered"


def test_removed_intervals_cancel_reminders(kyiv_zone: ZoneInfo) -> None:
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(snapshot(), now=_NOW)
    assert (
        planner.update(snapshot(ScheduleStatus.NO_OUTAGES), now=_NOW)[0].key
        == "schedule.changed"
    )
    assert planner.due(now=_NOW + timedelta(minutes=30)) == ()


def test_contiguous_midnight_outage_has_no_false_transition(
    kyiv_zone: ZoneInfo,
) -> None:
    from dataclasses import replace

    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    today = DaySchedule(
        date(2026, 11, 16),
        ScheduleStatus.APPLIES,
        (Interval(midnight - timedelta(hours=1), midnight),),
    )
    tomorrow = DaySchedule(
        date(2026, 11, 17),
        ScheduleStatus.APPLIES,
        (Interval(midnight, midnight + timedelta(hours=1)),),
    )
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(replace(snapshot(), today=today, tomorrow=tomorrow), now=_NOW)
    assert planner.due(now=midnight) == ()


def test_no_restored_schedule_or_past_replay(kyiv_zone: ZoneInfo) -> None:
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    assert planner.due(now=_NOW) == ()
    planner.update(snapshot(), now=_NOW + timedelta(hours=3))
    assert planner.due(now=_NOW + timedelta(hours=3)) == ()


def test_recovery_message_does_not_consume_due_reminder(kyiv_zone: ZoneInfo) -> None:
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(snapshot(), now=_NOW)
    planner.failed(now=_NOW, elapsed=0)
    planner.health(elapsed=1200)
    due = _NOW + timedelta(minutes=30)
    assert planner.update(snapshot(), now=due)[0].key == "schedule.source_recovered"
    assert planner.due(now=due)[0].key == "schedule.before"


def test_confirmed_group_change_cancels_old_reminders_without_new_schedule(
    kyiv_zone: ZoneInfo,
) -> None:
    from dataclasses import replace

    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(snapshot(), now=_NOW)
    missing = replace(snapshot(group="3.1"), today=None, issues=("today",))
    assert planner.update(missing, now=_NOW) == ()
    assert planner.due(now=_NOW + timedelta(minutes=30)) == ()
    assert planner.next_due(now=_NOW) is None
    assert (
        planner.update(snapshot(group="3.1"), now=_NOW)[0].key
        == "schedule.group_changed"
    )


def test_recreated_tomorrow_summary_does_not_consume_late_reminder(
    kyiv_zone: ZoneInfo,
) -> None:
    from dataclasses import replace

    now = datetime(2026, 11, 16, 23, 50, tzinfo=kyiv_zone)
    tomorrow = DaySchedule(
        date(2026, 11, 17),
        ScheduleStatus.APPLIES,
        (Interval(now + timedelta(minutes=20), now + timedelta(hours=1)),),
    )
    current = DaySchedule(now.date(), ScheduleStatus.NO_OUTAGES, ())
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    messages = planner.update(
        replace(snapshot(), today=current, tomorrow=tomorrow), now=now
    )
    assert messages[0].key == "schedule.tomorrow"
    assert planner.due(now=now)[0].key == "schedule.before"


@pytest.mark.parametrize(
    ("zone_name", "display_time"),
    [(None, "00:00"), ("UTC", "22:00")],
)
def test_midnight_refresh_keeps_due_restoration(
    kyiv_zone: ZoneInfo, zone_name: str | None, display_time: str
) -> None:
    from dataclasses import replace

    time_zone = ZoneInfo(zone_name) if zone_name is not None else None
    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    previous = DaySchedule(
        date(2026, 11, 16),
        ScheduleStatus.APPLIES,
        (Interval(midnight - timedelta(hours=1), midnight),),
    )
    current = DaySchedule(midnight.date(), ScheduleStatus.NO_OUTAGES, ())
    planner = Planner("fictional-household", source_zone=kyiv_zone, time_zone=time_zone)
    planner.update(
        replace(snapshot(), today=previous, tomorrow=current),
        now=midnight - timedelta(hours=2),
    )
    assert planner.due(now=midnight - timedelta(minutes=30))[0].key == "schedule.before"
    planner.update(
        replace(snapshot(), today=current, tomorrow=None, issues=("tomorrow",)),
        now=midnight,
    )
    messages = planner.due(now=midnight)
    assert len(messages) == 1
    assert messages[0].key == "schedule.at"
    assert messages[0].values["kind"] == "restoration"
    assert messages[0].values["date"] == "2026-11-17"
    assert messages[0].values["time"] == display_time


@pytest.mark.parametrize("published", [True, False])
def test_group_change_includes_tomorrow_in_one_message(
    kyiv_zone: ZoneInfo, published: bool
) -> None:
    from dataclasses import replace

    start = datetime(2026, 11, 17, 8, tzinfo=kyiv_zone)
    old = DaySchedule(
        start.date(),
        ScheduleStatus.APPLIES,
        (Interval(start, start + timedelta(hours=2)),),
    )
    new = (
        DaySchedule(
            start.date(),
            ScheduleStatus.APPLIES,
            (Interval(start + timedelta(hours=2), start + timedelta(hours=4)),),
        )
        if published
        else DaySchedule(start.date(), ScheduleStatus.WAITING, ())
    )
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(replace(snapshot(), tomorrow=old), now=_NOW)
    fresh = replace(snapshot(group="3.1"), tomorrow=new)
    messages = planner.update(fresh, now=_NOW)
    assert len(messages) == 1
    assert messages[0].key == "schedule.group_changed"
    assert messages[0].values["tomorrow_date"] == "2026-11-17"
    assert messages[0].values["tomorrow_status"] == new.status.value
    if published:
        assert messages[0].values["tomorrow_intervals"] == "10:00–12:00"
    assert planner.update(fresh, now=_NOW) == ()
    due = planner.due(now=_NOW + timedelta(minutes=30))
    assert due and all(item.values["group"] == "3.1" for item in due)


@pytest.mark.parametrize("kind,hours", [("outage", 1), ("restoration", 2)])
@pytest.mark.parametrize("delay", [1, 5])
def test_known_event_tolerates_short_timer_delay(
    kyiv_zone: ZoneInfo, kind: str, hours: int, delay: int
) -> None:
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(snapshot(), now=_NOW)
    event = _NOW + timedelta(hours=hours)
    planner.due(now=event - timedelta(minutes=30))
    messages = planner.due(now=event + timedelta(seconds=delay))
    assert len(messages) == 1
    assert messages[0].key == "schedule.at"
    assert messages[0].values["kind"] == kind
    assert planner.due(now=event + timedelta(seconds=delay)) == ()


def test_restart_does_not_replay_just_past_event(kyiv_zone: ZoneInfo) -> None:
    event = _NOW + timedelta(hours=1)
    restarted = Planner("fictional-household", source_zone=kyiv_zone)
    restarted.update(snapshot(), now=event + timedelta(seconds=1))
    assert restarted.due(now=event + timedelta(seconds=1)) == ()


def test_long_timer_delay_does_not_replay_event(kyiv_zone: ZoneInfo) -> None:
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(snapshot(), now=_NOW)
    assert planner.due(now=_NOW + timedelta(hours=1, minutes=1)) == ()


def test_refresh_preserves_known_event_during_timer_grace(kyiv_zone: ZoneInfo) -> None:
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(snapshot(), now=_NOW)
    late = _NOW + timedelta(hours=1, seconds=1)
    planner.update(snapshot(), now=late)
    assert planner.due(now=late)[0].key == "schedule.at"


def test_midnight_refresh_keeps_known_restoration_with_short_delay(
    kyiv_zone: ZoneInfo,
) -> None:
    from dataclasses import replace

    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    previous = DaySchedule(
        date(2026, 11, 16),
        ScheduleStatus.APPLIES,
        (Interval(midnight - timedelta(hours=1), midnight),),
    )
    current = DaySchedule(midnight.date(), ScheduleStatus.NO_OUTAGES, ())
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(
        replace(snapshot(), today=previous, tomorrow=current),
        now=midnight - timedelta(hours=2),
    )
    planner.due(now=midnight - timedelta(minutes=30))
    late = midnight + timedelta(seconds=1)
    planner.update(
        replace(snapshot(), today=current, tomorrow=None, issues=("tomorrow",)),
        now=late,
    )
    messages = planner.due(now=late)
    assert len(messages) == 1
    assert messages[0].key == "schedule.at"
    assert messages[0].values["kind"] == "restoration"
    assert planner.due(now=late) == ()


def test_future_change_does_not_hide_current_restoration(kyiv_zone: ZoneInfo) -> None:
    from dataclasses import replace

    clock = datetime(2026, 11, 16, 11, tzinfo=kyiv_zone)

    def _day(evening: int) -> DaySchedule:
        return DaySchedule(
            clock.date(),
            ScheduleStatus.APPLIES,
            (
                Interval(clock.replace(hour=12), clock.replace(hour=13)),
                Interval(clock.replace(hour=evening), clock.replace(hour=18)),
            ),
        )

    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(replace(snapshot(), today=_day(16)), now=clock)
    messages = planner.update(
        replace(snapshot(), today=_day(17)), now=clock.replace(hour=13)
    )
    assert len(messages) == 1
    assert any(
        item.key == "schedule.at"
        and item.values["kind"] == "restoration"
        and item.values["time"] == "13:00"
        for item in messages[0].included
    )


@pytest.mark.parametrize(
    "kind,start,end", [("outage", 13, 14), ("restoration", 12, 13)]
)
def test_change_includes_late_warning_without_consuming_at_event(
    kyiv_zone: ZoneInfo, kind: str, start: int, end: int
) -> None:
    from dataclasses import replace

    now = datetime(2026, 11, 16, 12, tzinfo=kyiv_zone)
    planner = Planner("fictional-household", source_zone=kyiv_zone)
    planner.update(replace(snapshot(ScheduleStatus.NO_OUTAGES)), now=now)
    fresh = replace(
        snapshot(),
        today=DaySchedule(
            now.date(),
            ScheduleStatus.APPLIES,
            (Interval(now.replace(hour=start), now.replace(hour=end)),),
        ),
    )
    messages = planner.update(fresh, now=now.replace(minute=45))
    assert len(messages) == 1
    included = messages[0].included
    assert len(included) == 1
    assert included[0].values["kind"] == kind
    assert included[0].values["minutes"] == "15"
    assert included[0].values["time"] == "13:00"
    assert planner.update(fresh, now=now.replace(minute=46)) == ()
    at_event = planner.due(now=now.replace(hour=13, minute=0))
    assert len(at_event) == 1
    assert at_event[0].key == "schedule.at"
    assert at_event[0].values["kind"] == kind
    assert at_event[0].values["time"] == "13:00"


def test_invalid_today_still_publishes_and_updates_tomorrow(
    kyiv_zone: ZoneInfo,
) -> None:
    from dataclasses import replace

    now = datetime(2026, 11, 16, 12, tzinfo=kyiv_zone)
    start = now.replace(day=17, hour=8)
    planner = Planner("fictional-household", emergency=True, source_zone=kyiv_zone)
    planner.update(replace(snapshot(ScheduleStatus.EMERGENCY)), now=now)
    fresh = replace(
        snapshot(),
        today=None,
        tomorrow=DaySchedule(
            start.date(),
            ScheduleStatus.APPLIES,
            (Interval(start, start + timedelta(hours=2)),),
        ),
        issues=("today",),
    )
    assert planner.update(fresh, now=now)[0].key == "schedule.tomorrow"
    moved = replace(
        fresh,
        tomorrow=DaySchedule(
            start.date(),
            ScheduleStatus.APPLIES,
            (Interval(start + timedelta(hours=2), start + timedelta(hours=4)),),
        ),
    )
    assert planner.update(moved, now=now)[0].key == "schedule.changed"
    assert planner.update(moved, now=now) == ()
    assert planner.emergency
    assert planner.due(now=now) == ()
