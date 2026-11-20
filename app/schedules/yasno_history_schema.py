"""
Define and validate the SQLite layout shared by YASNO storage and deployment.
"""

import sqlite3
from itertools import product
from uuid import uuid4

from app.core.delivery_limits import MAX_DELIVERY_ATTEMPTS

_SCHEMA_VERSION = 1
_LEGACY_SCHEMA_VERSION = 0
_UNCONFIRMED_OUTCOME = "unconfirmed"
_INSERT_CLAIM = """
INSERT INTO notifications (identity, recipient, outcome) VALUES (?, ?, ?)
ON CONFLICT (identity, recipient) DO NOTHING
"""
_UPDATE_RESULT = """
UPDATE notifications SET outcome=?, attempts=? WHERE identity=? AND recipient=?
"""
_UPSERT_MARKER = """
INSERT INTO markers (name, value) VALUES (?, ?)
ON CONFLICT (name) DO UPDATE SET value=excluded.value
"""
_CREATE_NOTIFICATIONS = """
CREATE TABLE notifications (
    identity TEXT NOT NULL,
    recipient INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (identity, recipient)
)
"""
_CREATE_MARKERS = """
CREATE TABLE markers (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""
# SQLite reports the column index, name, type, NOT NULL flag, default,
# primary key position and whether the column is hidden or generated.
_ColumnLayout = tuple[int, str, str, int, str | None, int, int]
_NOTIFICATION_COLUMNS: list[_ColumnLayout] = [
    (0, "identity", "TEXT", 1, None, 1, 0),
    (1, "recipient", "INTEGER", 1, None, 2, 0),
    (2, "outcome", "TEXT", 1, None, 0, 0),
    (3, "attempts", "INTEGER", 1, "0", 0, 0),
]
_MARKER_COLUMNS: list[_ColumnLayout] = [
    (0, "name", "TEXT", 0, None, 1, 0),
    (1, "value", "TEXT", 1, None, 0, 0),
]


class HistorySchemaError(sqlite3.DatabaseError):
    """
    Indicate an unsupported version or incompatible history table layout.
    """


def reserve_notification(
    database: sqlite3.Connection,
    identity: str,
    recipient: int,
    *,
    covers: tuple[str, ...] = (),
) -> bool:
    """
    Reserve a notification and its covered reminders in the caller's transaction.

    :param database: Open SQLite connection.
    :param identity: Stable notification identity.
    :param recipient: Recipient identifier.
    :param covers: Reminder identities superseded by this reservation.
    :return: Whether a new notification reservation was made.
    :raises sqlite3.Error: If storage rejects the reservation.
    """
    cursor = database.execute(
        _INSERT_CLAIM, (identity, recipient, _UNCONFIRMED_OUTCOME)
    )
    if cursor.rowcount != 1:
        return False
    database.executemany(
        _INSERT_CLAIM,
        ((covered, recipient, _UNCONFIRMED_OUTCOME) for covered in covers),
    )
    return True


def write_history_marker(database: sqlite3.Connection, name: str, value: str) -> None:
    """
    Insert or update a schedule marker in the caller's transaction.

    :param database: Open SQLite connection.
    :param name: Namespaced marker key.
    :param value: Transition metadata.
    :raises sqlite3.Error: If storage rejects the marker.
    """
    database.execute(_UPSERT_MARKER, (name, value))


def record_notification_result(
    database: sqlite3.Connection,
    identity: str,
    recipient: int,
    *,
    outcome: str,
    attempts: int,
) -> None:
    """
    Update a notification reservation within the caller's transaction.

    :param database: Open SQLite connection.
    :param identity: Stable notification identity.
    :param recipient: Recipient identifier.
    :param outcome: Final delivery outcome to store.
    :param attempts: Total delivery attempts.
    :raises sqlite3.Error: If storage rejects the update.
    """
    database.execute(_UPDATE_RESULT, (outcome, attempts, identity, recipient))


def _validate_history_writes(
    database: sqlite3.Connection, *, has_markers: bool
) -> None:
    identity = uuid4().hex
    outcomes = ("confirmed", "rejected", _UNCONFIRMED_OUTCOME)
    results = [
        (_UNCONFIRMED_OUTCOME, 0),
        *product(outcomes, range(1, MAX_DELIVERY_ATTEMPTS + 1)),
    ]
    probe_results = [
        (recipient, outcome, attempts)
        for recipient, (outcome, attempts) in enumerate(results, start=1)
    ]
    error = "The history database cannot reserve notifications."
    database.execute("SAVEPOINT history_write_probe")
    try:
        if not all(
            reserve_notification(database, identity, recipient)
            for recipient, _, _ in probe_results
        ):
            raise HistorySchemaError(error)
        rows = database.execute(
            "SELECT recipient, outcome FROM notifications WHERE identity=? ORDER BY recipient",
            (identity,),
        ).fetchall()
        if rows != [
            (recipient, _UNCONFIRMED_OUTCOME) for recipient, _, _ in probe_results
        ]:
            raise HistorySchemaError(error)
        error = "The history database cannot record delivery results."
        for recipient, outcome, attempts in probe_results:
            record_notification_result(
                database, identity, recipient, outcome=outcome, attempts=attempts
            )
        rows = database.execute(
            "SELECT recipient, outcome, attempts FROM notifications WHERE identity=? ORDER BY recipient",
            (identity,),
        ).fetchall()
        if rows != probe_results:
            raise HistorySchemaError(error)
        if has_markers:
            error = "The history database cannot write schedule markers."
            for value in ("true", "false"):
                write_history_marker(database, identity, value)
                row = database.execute(
                    "SELECT value FROM markers WHERE name=?", (identity,)
                ).fetchone()
                if row != (value,):
                    raise HistorySchemaError(error)
    except sqlite3.IntegrityError:
        raise HistorySchemaError(error) from None
    finally:
        # A trigger may have rolled back the complete transaction already.
        if database.in_transaction:
            database.execute("ROLLBACK TO history_write_probe")
            database.execute("RELEASE history_write_probe")


def _matches_table(
    database: sqlite3.Connection, table: str, columns: list[_ColumnLayout]
) -> bool:
    actual = database.execute("SELECT * FROM pragma_table_xinfo(?)", (table,))
    if actual.fetchall() != columns:
        return False
    # An extra uniqueness constraint can reject otherwise distinct recipients.
    additional_unique_index = database.execute(
        """SELECT 1 FROM pragma_index_list(?) WHERE "unique" = 1 AND origin != 'pk'""",
        (table,),
    ).fetchone()
    return additional_unique_index is None


def _validate_history_layout(database: sqlite3.Connection, version: int) -> bool:
    if version not in (_LEGACY_SCHEMA_VERSION, _SCHEMA_VERSION):
        raise HistorySchemaError("The history database schema version is unsupported.")
    # Older releases created notifications before markers without a transaction.
    missing_legacy_markers = version == _LEGACY_SCHEMA_VERSION and database.execute(
        "SELECT type, name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
    ).fetchall() == [("table", "notifications")]
    if not _matches_table(database, "notifications", _NOTIFICATION_COLUMNS) or (
        not missing_legacy_markers
        and not _matches_table(database, "markers", _MARKER_COLUMNS)
    ):
        raise HistorySchemaError("The history database schema is incompatible.")
    _validate_history_writes(database, has_markers=not missing_legacy_markers)
    return missing_legacy_markers


def _can_initialize_empty_history(database: sqlite3.Connection, version: int) -> bool:
    return (
        version == _LEGACY_SCHEMA_VERSION
        and database.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None
    )


def validate_history_schema(database: sqlite3.Connection) -> None:
    """
    Check that the bot can initialize or write to the database.

    :param database: Open SQLite connection.
    :raises HistorySchemaError: If the history version or layout is incompatible.
    """
    version = database.execute("PRAGMA user_version").fetchone()[0]
    if not _can_initialize_empty_history(database, version):
        _validate_history_layout(database, version)


def initialize_history_database(database: sqlite3.Connection) -> None:
    """
    Initialize a database or complete an interrupted legacy setup in place.

    :param database: Open SQLite connection without an active transaction.
    :raises sqlite3.Error: If initialization or schema validation fails.
    """
    with database:
        database.execute("BEGIN IMMEDIATE")
        version = database.execute("PRAGMA user_version").fetchone()[0]
        if _can_initialize_empty_history(database, version):
            database.execute(_CREATE_NOTIFICATIONS)
            database.execute(_CREATE_MARKERS)
            database.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        elif _validate_history_layout(database, version):
            database.execute(_CREATE_MARKERS)
