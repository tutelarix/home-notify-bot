from pathlib import Path

from app.bot.delivery import DeliveryResult, DeliveryStatus
from app.schedules.history import History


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


def test_corrupted_or_unwritable_storage_fails_closed(tmp_path: Path) -> None:
    import sqlite3

    import pytest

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
    import sqlite3

    import pytest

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
