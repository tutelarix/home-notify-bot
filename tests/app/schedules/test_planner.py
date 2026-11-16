from datetime import UTC, date, datetime, timedelta

from app.schedules.planner import Planner
from app.schedules.yasno import Snapshot
from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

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


def test_reminders_and_metadata_only_refresh() -> None:
    planner = Planner("fictional-household")
    assert planner.update(snapshot(), now=_NOW) == ()
    before = planner.due(now=_NOW + timedelta(minutes=30))
    assert len(before) == 1 and before[0].key == "schedule.before"
    assert planner.update(snapshot(), now=_NOW + timedelta(minutes=30)) == ()
    assert planner.due(now=_NOW + timedelta(minutes=30)) == ()
    at = planner.due(now=_NOW + timedelta(hours=1))
    assert len(at) == 1 and at[0].key == "schedule.at"


def test_synthetic_emergency_requires_positive_resumption() -> None:
    planner = Planner("fictional-household")
    assert (
        planner.update(snapshot(ScheduleStatus.EMERGENCY), now=_NOW)[0].key
        == "schedule.emergency"
    )
    assert planner.update(snapshot(ScheduleStatus.WAITING), now=_NOW) == ()
    assert planner.due(now=_NOW + timedelta(minutes=30)) == ()
    assert planner.update(snapshot(), now=_NOW)[0].key == "schedule.resumed"
    assert len(planner.due(now=_NOW + timedelta(minutes=30))) == 1


def test_failure_threshold_and_recovery() -> None:
    planner = Planner("fictional-household")
    planner.failed(now=_NOW, elapsed=100)
    assert planner.health(elapsed=1299) == ()
    assert planner.health(elapsed=1300)[0].key == "schedule.source_failed"
    assert planner.health(elapsed=1900) == ()
    recovered = planner.update(snapshot(), now=_NOW)
    assert [item.key for item in recovered] == ["schedule.source_recovered"]
    assert planner.update(snapshot(), now=_NOW) == ()


def test_group_change_and_tomorrow_are_not_repeated() -> None:
    planner = Planner("fictional-household")
    planner.update(snapshot(), now=_NOW)
    assert [item.key for item in planner.update(snapshot(group="3.1"), now=_NOW)] == [
        "schedule.group_changed"
    ]
    assert [
        item.key
        for item in planner.update(snapshot(group="3.1", published=True), now=_NOW)
    ] == ["schedule.tomorrow"]
    assert planner.update(snapshot(group="3.1", published=True), now=_NOW) == ()


def test_start_at_event_does_not_emit_both_reminders() -> None:
    planner = Planner("fictional-household")
    planner.update(snapshot(), now=_NOW)
    messages = planner.due(now=_NOW + timedelta(hours=1))
    assert [item.key for item in messages] == ["schedule.at"]


def test_missing_current_day_does_not_resume_emergency() -> None:
    from dataclasses import replace

    planner = Planner("fictional-household")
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


def test_stale_reminders_and_partial_recovery() -> None:
    from dataclasses import replace

    planner = Planner("fictional-household")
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


def test_removed_intervals_cancel_reminders() -> None:
    planner = Planner("fictional-household")
    planner.update(snapshot(), now=_NOW)
    assert (
        planner.update(snapshot(ScheduleStatus.NO_OUTAGES), now=_NOW)[0].key
        == "schedule.changed"
    )
    assert planner.due(now=_NOW + timedelta(minutes=30)) == ()


def test_contiguous_midnight_outage_has_no_false_transition() -> None:
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    kyiv = ZoneInfo("Europe/Kyiv")
    midnight = datetime(2026, 11, 17, tzinfo=kyiv)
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
    planner = Planner("fictional-household")
    planner.update(replace(snapshot(), today=today, tomorrow=tomorrow), now=_NOW)
    assert planner.due(now=midnight) == ()


def test_no_restored_schedule_or_past_replay() -> None:
    planner = Planner("fictional-household")
    assert planner.due(now=_NOW) == ()
    planner.update(snapshot(), now=_NOW + timedelta(hours=3))
    assert planner.due(now=_NOW + timedelta(hours=3)) == ()


def test_recovery_message_does_not_consume_due_reminder() -> None:
    planner = Planner("fictional-household")
    planner.update(snapshot(), now=_NOW)
    planner.failed(now=_NOW, elapsed=0)
    planner.health(elapsed=1200)
    due = _NOW + timedelta(minutes=30)
    assert planner.update(snapshot(), now=due)[0].key == "schedule.source_recovered"
    assert planner.due(now=due)[0].key == "schedule.before"


def test_restart_uses_fresh_data_but_history_prevents_duplicate(
    tmp_path: object,
) -> None:
    from pathlib import Path

    from app.schedules.history import History

    assert isinstance(tmp_path, Path)
    deadline = _NOW + timedelta(minutes=30)
    path = tmp_path / "history.sqlite"
    first = Planner("fictional-household")
    first.update(snapshot(), now=_NOW)
    notification = first.due(now=deadline)[0]
    with History(path) as history:
        assert history.claim(notification.identity, 123)
    restarted = Planner("fictional-household")
    assert restarted.due(now=deadline) == ()
    restarted.update(snapshot(), now=deadline)
    notification = restarted.due(now=deadline)[0]
    with History(path) as history:
        assert not history.claim(notification.identity, 123)
        assert history.claim(notification.identity, 456)


def test_confirmed_group_change_cancels_old_reminders_without_new_schedule() -> None:
    from dataclasses import replace

    planner = Planner("fictional-household")
    planner.update(snapshot(), now=_NOW)
    missing = replace(snapshot(group="3.1"), today=None, issues=("today",))
    assert planner.update(missing, now=_NOW) == ()
    assert planner.due(now=_NOW + timedelta(minutes=30)) == ()
    assert planner.next_due(now=_NOW) is None
    assert (
        planner.update(snapshot(group="3.1"), now=_NOW)[0].key
        == "schedule.group_changed"
    )


def test_recreated_tomorrow_summary_does_not_consume_late_reminder() -> None:
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    now = datetime(2026, 11, 16, 23, 50, tzinfo=ZoneInfo("Europe/Kyiv"))
    tomorrow = DaySchedule(
        date(2026, 11, 17),
        ScheduleStatus.APPLIES,
        (Interval(now + timedelta(minutes=20), now + timedelta(hours=1)),),
    )
    current = DaySchedule(now.date(), ScheduleStatus.NO_OUTAGES, ())
    planner = Planner("fictional-household")
    messages = planner.update(
        replace(snapshot(), today=current, tomorrow=tomorrow), now=now
    )
    assert messages[0].key == "schedule.tomorrow"
    assert planner.due(now=now)[0].key == "schedule.before"


def test_midnight_refresh_keeps_due_restoration() -> None:
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    midnight = datetime(2026, 11, 17, tzinfo=ZoneInfo("Europe/Kyiv"))
    previous = DaySchedule(
        date(2026, 11, 16),
        ScheduleStatus.APPLIES,
        (Interval(midnight - timedelta(hours=1), midnight),),
    )
    current = DaySchedule(midnight.date(), ScheduleStatus.NO_OUTAGES, ())
    planner = Planner("fictional-household")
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
