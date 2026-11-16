"""
Persist atomic per-recipient claims without caching schedules or credentials.
"""

import json
import sqlite3
import uuid
from pathlib import Path
from types import TracebackType
from typing import Self

from app.bot.delivery import DeliveryResult


class History:
    """
    Keep durable claims; an unfinished claim is conservatively unconfirmed.
    """

    def __init__(self, path: Path) -> None:
        """
        Open a durable database, requiring an existing parent directory.

        :param path: Explicit database path.
        :raises sqlite3.Error: If storage cannot be opened or initialized.
        """
        self._connection = sqlite3.connect(path, timeout=1)
        try:
            self._connection.execute("PRAGMA synchronous=FULL")
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS notifications (identity TEXT NOT NULL, recipient INTEGER NOT NULL, outcome TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(identity, recipient))"
            )
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS markers (name TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            self._connection.commit()
        except sqlite3.Error:
            self._connection.close()
            raise

    def claim(
        self, identity: str, recipient: int, *, covers: tuple[str, ...] = ()
    ) -> bool:
        """
        Commit an exclusive reservation before any send request.

        :param identity: Stable logical notification identity.
        :param recipient: Recipient identifier.
        :param covers: Reminder identities superseded only by this new cycle.
        :return: Whether this caller created the reservation.
        :raises sqlite3.Error: If the reservation cannot be committed.
        """
        with self._connection:
            cursor = self._connection.execute(
                "INSERT OR IGNORE INTO notifications(identity,recipient,outcome) VALUES(?,?,?)",
                (identity, recipient, "unconfirmed"),
            )
            created = cursor.rowcount == 1
            if created:
                self._connection.executemany(
                    "INSERT OR IGNORE INTO notifications(identity,recipient,outcome) VALUES(?,?,?)",
                    [(covered, recipient, "unconfirmed") for covered in covers],
                )
        return created

    def finish(self, identity: str, recipient: int, result: DeliveryResult) -> None:
        """
        Record an existing delivery cycle's final outcome.

        :param identity: Reserved notification identity.
        :param recipient: Recipient identifier.
        :param result: Existing delivery policy result.
        :raises sqlite3.Error: If the outcome cannot be committed.
        """
        with self._connection:
            self._connection.execute(
                "UPDATE notifications SET outcome=?, attempts=? WHERE identity=? AND recipient=?",
                (result.status.value, result.attempts, identity, recipient),
            )

    def outcome(self, identity: str, recipient: int) -> str | None:
        """
        Read a recorded outcome without interpreting uncertainty as confirmation.

        :param identity: Notification identity.
        :param recipient: Recipient identifier.
        :return: Outcome, or None if no claim exists.
        :raises sqlite3.Error: If history cannot be read.
        """
        row = self._connection.execute(
            "SELECT outcome FROM notifications WHERE identity=? AND recipient=?",
            (identity, recipient),
        ).fetchone()
        return str(row[0]) if row else None

    def marker(self, name: str) -> str | None:
        """
        Read minimal transition metadata, never a saved schedule.

        :param name: Namespaced marker key.
        :return: Saved marker or None.
        :raises sqlite3.Error: If storage cannot be read.
        """
        row = self._connection.execute(
            "SELECT value FROM markers WHERE name=?", (name,)
        ).fetchone()
        return str(row[0]) if row else None

    def set_marker(self, name: str, value: str) -> None:
        """
        Commit minimal transition metadata.

        :param name: Namespaced marker key.
        :param value: Transition metadata without schedule contents.
        :raises sqlite3.Error: If storage cannot be written.
        """
        with self._connection:
            self._connection.execute(
                "INSERT INTO markers(name,value) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                (name, value),
            )

    def notification_identity(
        self,
        scope: str,
        fingerprint: str,
        *,
        state_marker: tuple[str, str] | None = None,
    ) -> str:
        """
        Retain a stable identity until a meaningful notification changes.

        :param scope: Household-specific transition or change family.
        :param fingerprint: Meaningful notification content without timestamps.
        :param state_marker: Optional observed-state marker committed atomically
            with the identity, including when an existing identity is reused.
        :return: Durable identity, renewed for a genuinely new transition.
        :raises sqlite3.Error: If storage cannot be safely read or written.
        """
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if state_marker is not None:
                self._connection.execute(
                    "INSERT INTO markers(name,value) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                    state_marker,
                )
            old = self.marker(scope)
            if old is not None:
                try:
                    content, identity = json.loads(old)
                except ValueError, TypeError:
                    raise sqlite3.DatabaseError(
                        "Invalid notification metadata."
                    ) from None
                if content == fingerprint and isinstance(identity, str):
                    return identity
            identity = uuid.uuid4().hex
            self._connection.execute(
                "INSERT INTO markers(name,value) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                (scope, json.dumps([fingerprint, identity])),
            )
        return identity

    def close(self) -> None:
        """
        Close database resources.
        """
        self._connection.close()

    def __enter__(self) -> Self:
        """
        Enter the resource context.

        :return: This open history.
        """
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """
        Close history on context exit.

        :param kind: Exception type, if any.
        :param error: Exception instance, if any.
        :param traceback: Exception traceback, if any.
        """
        self.close()
