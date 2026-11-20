import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.bot.delivery import DeliveryResult, DeliveryStatus
from app.bot.yasno_history import History
from app.schedules.yasno import Snapshot
from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus
from app.schedules.yasno_planner import Planner


def test_claim_survives_restart_and_is_per_recipient(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite"
    with History(path) as history:
        assert history.claim("event", 123)
        assert not history.claim("event", 123)
        history.finish("event", 123, DeliveryResult(DeliveryStatus.UNCONFIRMED, 3))
        assert history.claim("interrupted", 123)
    with History(path) as history:
        assert not history.claim("event", 123)
        assert not history.claim("interrupted", 123)
        assert history.claim("event", 456)
        assert history.outcome("interrupted", 123) == "unconfirmed"


def test_claim_surfaces_a_storage_constraint_added_after_opening(
    tmp_path: Path,
) -> None:
    path = tmp_path / "history.sqlite"
    with History(path) as history:
        assert history.claim("event", 123)
        with closing(sqlite3.connect(path)) as database:
            database.execute(
                "CREATE UNIQUE INDEX identity_only ON notifications(identity)"
            )

        with pytest.raises(sqlite3.IntegrityError):
            history.claim("event", 456)

        assert history.outcome("event", 123) == "unconfirmed"
        assert history.outcome("event", 456) is None


def test_new_history_is_versioned_and_legacy_history_keeps_its_data(
    tmp_path: Path,
) -> None:
    path = tmp_path / "history.sqlite"
    with History(path) as history:
        assert history.claim("event", 123)
    with closing(sqlite3.connect(path)) as database:
        assert database.execute("PRAGMA user_version").fetchone() == (1,)
        # Reproduce the metadata of a database produced before schema versioning.
        database.execute("PRAGMA user_version = 0")
    with History(path) as history:
        assert not history.claim("event", 123)
    with closing(sqlite3.connect(path)) as database:
        assert database.execute("PRAGMA user_version").fetchone() == (0,)


def test_restart_uses_fresh_schedule_but_history_prevents_duplicate(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 16, 10, tzinfo=UTC)
    span = Interval(now + timedelta(hours=1), now + timedelta(hours=2))
    today = DaySchedule(now.date(), ScheduleStatus.APPLIES, (span,))
    snapshot = Snapshot("2.1", now, now, today, None, ())
    deadline = now + timedelta(minutes=30)
    path = tmp_path / "history.sqlite"
    first = Planner("fictional-household", source_zone=kyiv_zone)
    first.update(snapshot, now=now)
    notification = first.due(now=deadline)[0]
    with History(path) as history:
        assert history.claim(notification.identity, 123)

    restarted = Planner("fictional-household", source_zone=kyiv_zone)
    assert restarted.due(now=deadline) == ()
    restarted.update(snapshot, now=deadline)
    notification = restarted.due(now=deadline)[0]
    with History(path) as history:
        assert not history.claim(notification.identity, 123)
        assert history.claim(notification.identity, 456)


def test_corrupted_or_unwritable_storage_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "corrupt.sqlite"
    path.write_bytes(b"fictional invalid database")
    with pytest.raises(sqlite3.Error):
        History(path)
    with pytest.raises(sqlite3.Error):
        History(tmp_path / "missing" / "history.sqlite")


def test_meaningful_transition_identity_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite"
    with History(path) as history:
        emergency = history.notification_identity("household:state", "emergency:2.1")
    with History(path) as history:
        assert (
            history.notification_identity("household:state", "emergency:2.1")
            == emergency
        )
        resumed = history.notification_identity("household:state", "resumed:2.1")
        assert resumed != emergency
        assert history.notification_identity(
            "household:state", "emergency:2.1"
        ) not in (emergency, resumed)


def test_only_new_summary_cycle_covers_reminders_per_recipient(tmp_path: Path) -> None:
    with History(tmp_path / "history.sqlite") as history:
        assert history.claim("tomorrow-summary", 123)
        assert not history.claim("tomorrow-summary", 123, covers=("late-reminder",))
        assert history.claim("late-reminder", 123)
        assert history.claim("tomorrow-summary", 456, covers=("late-reminder",))
        assert not history.claim("late-reminder", 456)


def test_state_and_identity_are_persisted_together(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite"
    with History(path) as history:
        identity = history.notification_identity(
            "household:state", "emergency", state_marker=("household:emergency", "true")
        )
        assert history.claim(identity, 123)
    with History(path) as history:
        assert history.marker("household:emergency") == "true"
        assert (
            history.notification_identity(
                "household:state",
                "emergency",
                state_marker=("household:emergency", "true"),
            )
            == identity
        )
        assert not history.claim(identity, 123)
        assert history.claim(identity, 456)


def test_invalid_identity_rolls_back_observed_state(tmp_path: Path) -> None:
    with History(tmp_path / "history.sqlite") as history:
        history.set_marker("household:state", "invalid JSON")
        history.set_marker("household:emergency", "false")
        with pytest.raises(sqlite3.DatabaseError):
            history.notification_identity(
                "household:state",
                "emergency",
                state_marker=("household:emergency", "true"),
            )
        assert history.marker("household:emergency") == "false"
