import asyncio
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from _fixtures import bot_app as _bot_app  # noqa: F401 - register pytest fixture
from telegram import Update
from telegram.error import BadRequest, TimedOut
from telegram.request import HTTPXRequest, RequestData

from app.bot.delivery import DeliveryResult, DeliveryStatus
from app.bot.yasno_monitor import Monitor
from app.bot.yasno_status import (
    format_schedule_overview,
    format_status,
    format_status_messages,
)
from app.core.config import Config, YasnoConfig
from app.i18n.messages import translate

_MAX_TEXT_LENGTH = 4096
_REAL_SLEEP = asyncio.sleep


@pytest.mark.asyncio
async def test_monitor_sends_emergency_offline_and_deduplicates_restart(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
) -> None:
    sent = asyncio.Event()
    acquired = asyncio.Event()
    calls: list[tuple[int, str]] = []
    today = datetime.now(kyiv_zone).date()

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        data: object
        if path.endswith("/regions"):
            data = [
                {"value": "Київ", "id": 25, "hasCities": False, "dsos": [{"id": 902}]}
            ]
        elif path.endswith("/streets"):
            data = [{"value": "Fictional Street", "id": 5}]
        elif path.endswith("/houses"):
            data = [{"value": "7", "id": 8}]
        elif path.endswith("/group"):
            data = {"group": 2, "subgroup": 1}
        else:
            midnight = datetime.combine(today, datetime.min.time(), kyiv_zone)
            data = {
                "2.1": {
                    "updatedOn": "2001-01-01T00:00:00+00:00",
                    "today": {
                        "date": midnight.isoformat(),
                        "status": "EmergencyShutdowns",
                        "slots": [],
                    },
                    "tomorrow": {
                        "date": (midnight + timedelta(days=1)).isoformat(),
                        "status": "WaitingForSchedule",
                        "slots": [],
                    },
                }
            }
            acquired.set()
        return httpx.Response(200, json=data)

    async def send(recipient: int, *, text: str, parse_mode: str) -> object:
        assert parse_mode == "HTML"
        calls.append((recipient, text))
        sent.set()
        return object()

    config = YasnoConfig("Fictional Street", "7", tmp_path / "history.sqlite")
    recipient_ids = (123,)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monitor = Monitor(
            config,
            send,
            recipient_ids=recipient_ids,
            max_text_length=_MAX_TEXT_LENGTH,
            client=client,
            source_zone=kyiv_zone,
        )
        initial = monitor.status
        assert initial.days == () and initial.successful_at is None
        monitor.start()
        monitor.start()
        await asyncio.wait_for(sent.wait(), timeout=5)
        view = monitor.status
        assert view.group == "2.1"
        assert view.successful_at is not None
        assert view.successful_at.year == datetime.now(UTC).year
        assert initial.days == ()
        await monitor.stop()
        for render in (format_schedule_overview, format_status):
            text = render(
                monitor.status,
                now=view.successful_at,
                source_zone=kyiv_zone,
            )
            assert translate("overview.emergency_stale") in text
            assert translate("status.emergency") not in text
        assert not client.is_closed
        assert len(calls) == 1
        assert "екстрені" in calls[0][1].casefold()


@pytest.mark.asyncio
async def test_history_failure_preserves_event_loop_and_sends_nothing(
    kyiv_zone: ZoneInfo, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "history.sqlite"
    path.write_bytes(b"not a database")
    send = AsyncMock()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        monitor = Monitor(
            YasnoConfig("Fictional Street", "7", path),
            send,
            recipient_ids=(123,),
            max_text_length=_MAX_TEXT_LENGTH,
            client=client,
            source_zone=kyiv_zone,
        )
        monitor.start()
        # Give resource initialization a turn without real network activity.
        await asyncio.sleep(0)
        await monitor.stop()
    send.assert_not_called()
    assert "notification history is unavailable" in caplog.text
    assert "FICTIONAL" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("unexpected", [False, True])
async def test_source_failure_and_unexpected_failure_remain_distinct(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unexpected: bool,
) -> None:
    from app.schedules.yasno import SourceError, YasnoClient

    failure = ValueError("FICTIONAL_SECRET") if unexpected else SourceError("network")
    fetch = AsyncMock(side_effect=failure)
    monkeypatch.setattr(YasnoClient, "fetch", fetch)
    send = AsyncMock()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        monitor = Monitor(
            YasnoConfig("Fictional Street", "7", tmp_path / "history.sqlite"),
            send,
            recipient_ids=(123,),
            max_text_length=_MAX_TEXT_LENGTH,
            client=client,
            source_zone=kyiv_zone,
        )
        monitor.start()
        try:
            async with asyncio.timeout(5):
                while not (monitor.status.failed or monitor.status.unavailable):
                    await asyncio.sleep(0.01)
            assert monitor.status.unavailable is unexpected
            assert monitor.status.failed is not unexpected
            assert monitor.status.successful_at is None
            assert fetch.await_count == 1
        finally:
            await monitor.stop()
        assert not client.is_closed
    send.assert_not_called()
    assert "FICTIONAL_SECRET" not in caplog.text
    assert ("unexpected failure" if unexpected else "category=network") in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_tomorrow_revision_survives_restart_without_schedule_cache(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed: bool,
) -> None:
    from unittest.mock import Mock

    now = datetime(2026, 11, 16, 12, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr("app.bot.yasno_monitor.datetime", clock)
    calls: list[tuple[int, str]] = []
    hour = 8
    revision = 0

    def _respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        data: object
        if path.endswith("/regions"):
            data = [
                {"value": "Київ", "id": 25, "hasCities": False, "dsos": [{"id": 902}]}
            ]
        elif path.endswith("/streets"):
            data = [{"value": "Fictional Street", "id": 5}]
        elif path.endswith("/houses"):
            data = [{"value": "7", "id": 8}]
        elif path.endswith("/group"):
            data = {"group": 2, "subgroup": 1}
        else:
            data = {
                "2.1": {
                    "updatedOn": f"2026-11-16T0{revision}:00:00+00:00",
                    "today": {
                        "date": "2026-11-16T00:00:00+02:00",
                        "status": "NoOutages",
                        "slots": [],
                    },
                    "tomorrow": {
                        "date": "2026-11-17T00:00:00+02:00",
                        "status": "ScheduleApplies",
                        "slots": [
                            {"start": 0, "end": hour * 60, "type": "NotPlanned"},
                            {
                                "start": hour * 60,
                                "end": (hour + 2) * 60,
                                "type": "Definite",
                            },
                            {
                                "start": (hour + 2) * 60,
                                "end": 1440,
                                "type": "NotPlanned",
                            },
                        ],
                    },
                }
            }
        return httpx.Response(200, json=data)

    async def _send(recipient: int, *, text: str, parse_mode: str) -> object:
        assert parse_mode == "HTML"
        calls.append((recipient, text))
        return object()

    config = YasnoConfig("Fictional Street", "7", tmp_path / "history.sqlite")
    recipient_ids = (123, 456)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_respond)) as client:
        for revision in range(3):
            if revision and changed:
                hour = 10
            monitor = Monitor(
                config,
                _send,
                recipient_ids=recipient_ids,
                max_text_length=_MAX_TEXT_LENGTH,
                client=client,
                source_zone=kyiv_zone,
            )
            assert monitor.status.days == ()
            monitor.start()
            try:
                async with asyncio.timeout(5):
                    while monitor.status.successful_at is None:
                        await asyncio.sleep(0.01)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            finally:
                await monitor.stop()
            assert len(calls) == 2 * (2 if changed and revision else 1)
    intervals = "10:00–12:00" if changed else "08:00–10:00"
    assert intervals in calls[-1][1]
    assert "17.11.2026" in calls[-1][1]
    assert {recipient for recipient, _ in calls} == {123, 456}


@pytest.mark.asyncio
@pytest.mark.parametrize("published", [False, True])
async def test_group_transition_delivers_one_combined_schedule(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    published: bool,
) -> None:
    from unittest.mock import Mock, PropertyMock

    from app.i18n.messages import translate
    from app.schedules.yasno_planner import Planner

    clock = Mock()
    clock.now.return_value = datetime(2026, 11, 16, 12, tzinfo=UTC)
    monkeypatch.setattr("app.bot.yasno_monitor.datetime", clock)
    monkeypatch.setattr(Planner, "next_refresh_seconds", PropertyMock(return_value=0))
    cycles = 0
    calls: list[tuple[int, str]] = []

    def _respond(request: httpx.Request) -> httpx.Response:
        nonlocal cycles
        path = request.url.path
        data: object
        group = 2 if cycles == 0 else 3
        if path.endswith("/regions"):
            data = [
                {"value": "Київ", "id": 25, "hasCities": False, "dsos": [{"id": 902}]}
            ]
        elif path.endswith("/streets"):
            data = [{"value": "Fictional Street", "id": 5}]
        elif path.endswith("/houses"):
            data = [{"value": "7", "id": 8}]
        elif path.endswith("/group"):
            data = {"group": group, "subgroup": 1}
        else:
            start = 480 if group == 2 else 600
            available = group == 2 or published
            data = {
                f"{group}.1": {
                    "updatedOn": "2026-11-16T00:00:00+00:00",
                    "today": {
                        "date": "2026-11-16T00:00:00+02:00",
                        "status": "NoOutages",
                        "slots": [],
                    },
                    "tomorrow": {
                        "date": "2026-11-17T00:00:00+02:00",
                        "status": "ScheduleApplies"
                        if available
                        else "WaitingForSchedule",
                        "slots": [
                            {"start": 0, "end": start, "type": "NotPlanned"},
                            {"start": start, "end": start + 120, "type": "Definite"},
                            {"start": start + 120, "end": 1440, "type": "NotPlanned"},
                        ]
                        if available
                        else [],
                    },
                }
            }
            cycles += 1
        return httpx.Response(200, json=data)

    async def _send(recipient: int, *, text: str, parse_mode: str) -> object:
        assert parse_mode == "HTML"
        calls.append((recipient, text))
        return object()

    async with httpx.AsyncClient(transport=httpx.MockTransport(_respond)) as client:
        monitor = Monitor(
            YasnoConfig("Fictional Street", "7", tmp_path / "history.sqlite"),
            _send,
            recipient_ids=(123, 456),
            max_text_length=_MAX_TEXT_LENGTH,
            client=client,
            source_zone=kyiv_zone,
        )
        monitor.start()
        try:
            async with asyncio.timeout(10):
                while cycles < 3:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
        finally:
            await monitor.stop()
    assert len(calls) == 4
    assert [recipient for recipient, _ in calls[-2:]] == [123, 456]
    assert calls[-2][1] == calls[-1][1]
    assert (
        translate("schedule.group_changed")
        .splitlines()[0]
        .format(previous_group="2.1", group="3.1")
        in calls[-1][1]
    )
    assert "16.11.2026" in calls[-1][1] and "17.11.2026" in calls[-1][1]
    assert translate("status.no_outages") in calls[-1][1]
    assert (
        "10:00–12:00" if published else translate("schedule.tomorrow_unpublished")
    ) in calls[-1][1]


@pytest.mark.asyncio
async def test_group_notification_distinguishes_previous_groups_after_partial_check(
    kyiv_zone: ZoneInfo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, ScheduleStatus

    start = datetime(2026, 11, 17, 12, tzinfo=kyiv_zone)
    today = DaySchedule(start.date(), ScheduleStatus.NO_OUTAGES, ())
    tomorrow = DaySchedule(start.date() + timedelta(days=1), ScheduleStatus.WAITING, ())
    sequence: list[tuple[datetime, object]] = []
    for minute, group, current, following, issues in (
        (0, "51.3", today, tomorrow, ()),
        (1, "49.1", today, tomorrow, ()),
        (2, "52.2", None, None, ("today", "tomorrow")),
        (3, "49.1", today, tomorrow, ()),
    ):
        at = start + timedelta(minutes=minute)
        sequence.append((at, Snapshot(group, at, at, current, following, issues)))
    calls, _ = await _run_notification_sequence(
        tmp_path, monkeypatch, sequence, kyiv_zone=kyiv_zone
    )
    title = translate("schedule.group_changed").splitlines()[0]
    for recipient in (123, 456):
        titles = [text.splitlines()[1] for target, text in calls if target == recipient]
        assert titles == [
            title.format(previous_group="51.3", group="49.1"),
            title.format(previous_group="52.2", group="49.1"),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("normal_status", ["ScheduleApplies", "NoOutages"])
async def test_group_changes_preserve_new_emergency_notification(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    normal_status: str,
) -> None:
    from unittest.mock import Mock, PropertyMock

    from app.i18n.messages import translate
    from app.schedules.yasno import Snapshot, YasnoClient
    from app.schedules.yasno_models import DaySchedule, ScheduleStatus
    from app.schedules.yasno_planner import Planner

    now = datetime(2026, 11, 16, 12, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr("app.bot.yasno_monitor.datetime", clock)
    monkeypatch.setattr(Planner, "next_refresh_seconds", PropertyMock(return_value=0))
    sequence = [
        ("2.1", "EmergencyShutdowns"),
        ("3.1", normal_status),
        ("2.1", normal_status),
        ("2.1", "EmergencyShutdowns"),
        ("2.1", "EmergencyShutdowns"),
    ]
    received = 0
    calls: list[tuple[int, str]] = []

    async def _fetch(
        address: object, *, now: datetime, source_zone: ZoneInfo
    ) -> Snapshot:
        nonlocal received
        group, status = sequence[min(received, len(sequence) - 1)]
        received += 1
        checked = now + timedelta(minutes=1)
        clock.now.return_value = checked
        return Snapshot(
            group,
            checked,
            checked,
            DaySchedule(checked.date(), ScheduleStatus(status), ()),
            DaySchedule(checked.date() + timedelta(days=1), ScheduleStatus.WAITING, ()),
            (),
        )

    async def _send(recipient: int, *, text: str, parse_mode: str) -> object:
        assert parse_mode == "HTML"
        calls.append((recipient, text))
        return object()

    monkeypatch.setattr(YasnoClient, "fetch", AsyncMock(side_effect=_fetch))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        monitor = Monitor(
            YasnoConfig("Fictional Street", "7", tmp_path / "history.sqlite"),
            _send,
            recipient_ids=(123, 456),
            max_text_length=_MAX_TEXT_LENGTH,
            client=client,
            source_zone=kyiv_zone,
        )
        monitor.start()
        try:
            async with asyncio.timeout(15):
                while monitor.status.checked_at != now + timedelta(minutes=5):
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
        finally:
            await monitor.stop()
        restarted = Monitor(
            YasnoConfig("Fictional Street", "7", tmp_path / "history.sqlite"),
            _send,
            recipient_ids=(123, 456),
            max_text_length=_MAX_TEXT_LENGTH,
            client=client,
            source_zone=kyiv_zone,
        )
        assert restarted.status.days == ()
        restarted.start()
        try:
            async with asyncio.timeout(5):
                while restarted.status.successful_at is None:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
        finally:
            await restarted.stop()
    emergency = (
        translate("status.location").format(group="2.1")
        + "\n"
        + translate("schedule.emergency").format(group="2.1")
    )
    assert len(calls) == 8
    for recipient in (123, 456):
        texts = [text for target, text in calls if target == recipient]
        assert texts[0] == texts[-1] == emergency
        assert texts.count(emergency) == 2
        assert len(texts) == 4


@pytest.mark.asyncio
async def test_interrupted_resumption_does_not_suppress_next_emergency(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    from unittest.mock import Mock, PropertyMock

    from app.bot.yasno_history import History
    from app.i18n.messages import translate
    from app.schedules.yasno import Snapshot, YasnoClient
    from app.schedules.yasno_models import DaySchedule, ScheduleStatus
    from app.schedules.yasno_planner import Planner

    path = tmp_path / "history.sqlite"
    scope = hashlib.sha256(b"Fictional Street:7").hexdigest()
    namespace = hashlib.sha256("Київ:Fictional Street:7".encode()).hexdigest()
    with History(path) as history:
        old_identity = history.notification_identity(
            scope + ":state", "schedule.emergency:2.1"
        )
        assert history.claim(old_identity, 123)
        assert history.claim(old_identity, 456)
        history.finish(old_identity, 123, DeliveryResult(DeliveryStatus.CONFIRMED, 1))
        history.finish(old_identity, 456, DeliveryResult(DeliveryStatus.UNCONFIRMED, 3))
        # Simulate the existing crash window before resumption delivery was claimed.
        history.set_marker(namespace + ":emergency", "false")
    initial = datetime(2026, 11, 16, 12, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = initial
    monkeypatch.setattr("app.bot.yasno_monitor.datetime", clock)
    monkeypatch.setattr(Planner, "next_refresh_seconds", PropertyMock(return_value=0))
    count = 0
    calls: list[tuple[int, str]] = []

    async def _fetch(
        address: object, *, now: datetime, source_zone: ZoneInfo
    ) -> Snapshot:
        nonlocal count
        count += 1
        checked = initial + timedelta(minutes=count)
        clock.now.return_value = checked
        state = ScheduleStatus.NO_OUTAGES if count == 1 else ScheduleStatus.EMERGENCY
        return Snapshot(
            "2.1",
            checked,
            checked,
            DaySchedule(checked.date(), state, ()),
            DaySchedule(checked.date() + timedelta(days=1), ScheduleStatus.WAITING, ()),
            (),
        )

    async def _send(recipient: int, *, text: str, parse_mode: str) -> object:
        assert parse_mode == "HTML"
        calls.append((recipient, text))
        return object()

    monkeypatch.setattr(YasnoClient, "fetch", AsyncMock(side_effect=_fetch))
    config = YasnoConfig("Fictional Street", "7", path)
    recipient_ids = (123, 456)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        monitor = Monitor(
            config,
            _send,
            recipient_ids=recipient_ids,
            max_text_length=_MAX_TEXT_LENGTH,
            client=client,
            source_zone=kyiv_zone,
        )
        monitor.start()
        try:
            async with asyncio.timeout(10):
                while monitor.status.checked_at != initial + timedelta(minutes=3):
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
        finally:
            await monitor.stop()
        restarted = Monitor(
            config,
            _send,
            recipient_ids=recipient_ids,
            max_text_length=_MAX_TEXT_LENGTH,
            client=client,
            source_zone=kyiv_zone,
        )
        assert restarted.status.days == ()
        restarted.start()
        try:
            async with asyncio.timeout(5):
                while restarted.status.successful_at is None:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
        finally:
            await restarted.stop()
    expected = (
        translate("status.location").format(group="2.1")
        + "\n"
        + translate("schedule.emergency").format(group="2.1")
    )
    assert calls == [(123, expected), (456, expected)]


async def _run_notification_sequence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sequence: Sequence[tuple[datetime, object]],
    *,
    kyiv_zone: ZoneInfo,
    time_zone: ZoneInfo | None = None,
    reject: Callable[[int, str], bool] | None = None,
    defer_refresh_at: datetime | None = None,
) -> tuple[list[tuple[int, str]], object]:
    from unittest.mock import Mock, PropertyMock

    from app.schedules.yasno import YasnoClient
    from app.schedules.yasno_planner import Planner

    clock = Mock()
    clock.now.return_value = sequence[0][0]
    monkeypatch.setattr("app.bot.yasno_monitor.datetime", clock)
    monkeypatch.setattr(Planner, "next_refresh_seconds", PropertyMock(return_value=0))
    count = 0
    calls: list[tuple[int, str]] = []
    timer_sent = asyncio.Event()

    async def _fetch(
        address: object, *, now: datetime, source_zone: ZoneInfo
    ) -> object:
        nonlocal count
        stamp, evidence = sequence[min(count, len(sequence) - 1)]
        count += 1
        clock.now.return_value = stamp
        if stamp == defer_refresh_at:
            await timer_sent.wait()
        if isinstance(evidence, Exception):
            raise evidence
        return evidence

    async def _send(recipient: int, *, text: str, parse_mode: str) -> None:
        assert parse_mode == "HTML"
        calls.append((recipient, text))
        if clock.now.return_value == defer_refresh_at:
            timer_sent.set()
        if reject is not None and reject(recipient, text):
            raise BadRequest("Fictional rejection")

    monkeypatch.setattr(YasnoClient, "fetch", AsyncMock(side_effect=_fetch))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        monitor = Monitor(
            YasnoConfig("Fictional Street", "7", tmp_path / "history.sqlite"),
            _send,
            recipient_ids=(123, 456),
            max_text_length=_MAX_TEXT_LENGTH,
            client=client,
            source_zone=kyiv_zone,
            time_zone=time_zone,
        )
        monitor.start()
        try:
            async with asyncio.timeout(20):
                while (
                    count < len(sequence)
                    or monitor.status.checked_at != sequence[-1][0]
                ):
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            status = monitor.status
        finally:
            await monitor.stop()
    return calls, status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "timer_first"),
    [
        ("confirmed", False),
        ("confirmed", True),
        ("cancelled", False),
        ("continuous", False),
        ("rollover_continuous", False),
        ("rollover_partial", False),
        ("rollover_missing_new_day", False),
        ("rollover_confirmed", False),
        ("rollover_older", False),
        ("rollover_older_missing_previous", False),
        ("rollover_newer_previous", False),
        ("rollover_newer_current", False),
    ],
)
async def test_midnight_outage_requires_a_confirmed_transition(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    timer_first: bool,
) -> None:
    from dataclasses import replace

    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    initial = midnight - timedelta(minutes=45)
    reminder = midnight - timedelta(minutes=30)
    previous = DaySchedule(initial.date(), ScheduleStatus.NO_OUTAGES, ())
    if mode == "continuous":
        previous = DaySchedule(
            initial.date(),
            ScheduleStatus.APPLIES,
            (Interval(initial - timedelta(hours=1), midnight),),
        )
    upcoming = DaySchedule(
        midnight.date(),
        ScheduleStatus.APPLIES,
        (Interval(midnight, midnight + timedelta(hours=2)),),
    )
    current = (
        DaySchedule(midnight.date(), ScheduleStatus.NO_OUTAGES, ())
        if mode == "cancelled"
        else upcoming
    )
    earlier = Snapshot("2.1", initial, initial, previous, upcoming, ())
    at_reminder = earlier
    if mode == "rollover_newer_previous":
        at_reminder = replace(
            earlier, updated_at=reminder, today=None, issues=("today",)
        )
    if mode == "rollover_newer_current":
        at_reminder = replace(
            earlier, updated_at=reminder, tomorrow=None, issues=("tomorrow",)
        )
    refreshed = Snapshot("2.1", midnight, midnight, current, None, ("tomorrow",))
    if mode.startswith("rollover"):
        yesterday = previous
        missing_previous = mode in (
            "rollover_partial",
            "rollover_older_missing_previous",
        )
        missing_current = mode == "rollover_missing_new_day"
        mixed_versions = mode in ("rollover_newer_previous", "rollover_newer_current")
        if mode == "rollover_continuous" or mixed_versions:
            yesterday = DaySchedule(
                initial.date(),
                ScheduleStatus.APPLIES,
                (Interval(initial, midnight),),
            )
        revision = midnight
        if "older" in mode:
            revision = initial - timedelta(minutes=1)
        elif mixed_versions:
            revision = initial + timedelta(minutes=1)
        refreshed = Snapshot(
            "2.1",
            midnight - timedelta(seconds=1),
            revision,
            None if missing_previous else yesterday,
            None if missing_current else upcoming,
            ("today",)
            if missing_previous
            else ("tomorrow",)
            if missing_current
            else (),
        )
    calls, view = await _run_notification_sequence(
        tmp_path,
        monkeypatch,
        [
            (initial, earlier),
            (reminder, at_reminder),
            (midnight, refreshed),
            (midnight + timedelta(seconds=1), refreshed),
        ],
        kyiv_zone=kyiv_zone,
        defer_refresh_at=midnight if timer_first else None,
    )
    if mode == "continuous":
        from app.bot.yasno_status import StatusSnapshot

        assert isinstance(view, StatusSnapshot)
        assert view.previous_day == previous
        text = format_schedule_overview(
            view, now=midnight + timedelta(seconds=1), source_zone=kyiv_zone
        )
        duration = " ".join(
            (
                translate("schedule.hours").format(count=3),
                translate("schedule.minutes").format(count=45),
            )
        )
        assert (
            translate("schedule.period").format(
                indent="",
                icon="▪️",
                start="16.11.2026 · 22:15",
                end="17.11.2026 о 02:00",
                duration=duration,
            )
            in text
        )
    kind = translate("schedule.label.outage")
    before = translate("schedule.before").format(kind=kind.lower(), minutes="30")
    at = translate("schedule.at").format(icon="🔴", kind=kind)
    for recipient in (123, 456):
        events = [
            label
            for target, text in calls
            if target == recipient
            for label in (before, at)
            if label in text
        ]
        expected = {
            "confirmed": [before, at],
            "cancelled": [before],
            "continuous": [],
            "rollover_continuous": [before],
            "rollover_partial": [before],
            "rollover_missing_new_day": [before],
            "rollover_confirmed": [before, at],
            "rollover_older": [before, at],
            "rollover_older_missing_previous": [before, at],
            "rollover_newer_previous": [before],
            "rollover_newer_current": [before, at],
        }
        assert events == expected[mode]


@pytest.mark.asyncio
async def test_refresh_crossing_midnight_keeps_dated_schedule_as_unconfirmed(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.bot.yasno_status import StatusSnapshot
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    started = midnight - timedelta(seconds=1)
    finished = midnight + timedelta(seconds=1)
    previous = DaySchedule(started.date(), ScheduleStatus.EMERGENCY, ())
    start = midnight.replace(hour=8)
    upcoming = DaySchedule(
        midnight.date(),
        ScheduleStatus.APPLIES,
        (Interval(start, start + timedelta(hours=2)),),
    )
    first = Snapshot("2.1", started, started, previous, None, ("tomorrow",))
    crossed = Snapshot("2.1", started, started, previous, upcoming, ())
    calls, view = await _run_notification_sequence(
        tmp_path,
        monkeypatch,
        [(started, first), (finished, crossed)],
        kyiv_zone=kyiv_zone,
    )

    assert isinstance(view, StatusSnapshot)
    (text,) = format_status_messages(
        view,
        now=finished,
        max_text_length=_MAX_TEXT_LENGTH,
        source_zone=kyiv_zone,
    )
    assert view.checked_at == finished
    assert view.confirmed_today is None and view.emergency
    assert translate("status.prior_schedule") in text and "08:00–10:00" in text
    assert translate("overview.emergency_stale") in text
    expected = (
        translate("status.location").format(group="2.1")
        + "\n"
        + translate("schedule.emergency")
    )
    assert calls == [(123, expected), (456, expected)]


@pytest.mark.asyncio
@pytest.mark.parametrize("follow_up", ["older_cancelled", "older_planned", "confirmed"])
async def test_cancellation_received_across_midnight_removes_pending_reminders(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    follow_up: str,
) -> None:
    from app.bot.yasno_status import StatusSnapshot
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    initial = midnight - timedelta(minutes=5)
    checked = midnight + timedelta(minutes=1)
    start = midnight + timedelta(minutes=45)
    due = start - timedelta(minutes=30)
    previous = DaySchedule(initial.date(), ScheduleStatus.NO_OUTAGES, ())
    outage = DaySchedule(
        midnight.date(),
        ScheduleStatus.APPLIES,
        (Interval(start, start + timedelta(hours=2)),),
    )
    cancelled = DaySchedule(midnight.date(), ScheduleStatus.NO_OUTAGES, ())
    first = Snapshot("2.1", initial, initial, previous, outage, ())
    crossed = Snapshot(
        "2.1", midnight - timedelta(seconds=1), midnight, previous, cancelled, ()
    )
    confirmed = follow_up == "confirmed"
    next_snapshot = Snapshot(
        "2.1",
        checked,
        checked if confirmed else midnight - timedelta(minutes=1),
        outage if follow_up == "older_planned" else cancelled,
        None,
        ("tomorrow",),
    )
    calls, view = await _run_notification_sequence(
        tmp_path,
        monkeypatch,
        [
            (initial, first),
            (midnight, crossed),
            (checked, next_snapshot),
            (due, next_snapshot),
            (start, next_snapshot),
        ],
        kyiv_zone=kyiv_zone,
    )

    assert isinstance(view, StatusSnapshot)
    assert view.days == (cancelled,)
    assert (view.confirmed_today == cancelled.day) is confirmed
    changed = translate("schedule.changed").splitlines()[0]
    for recipient in (123, 456):
        texts = [text for target, text in calls if target == recipient]
        assert len(texts) == (2 if confirmed else 1)
        assert "00:45–02:45" in texts[0]
        if confirmed:
            assert changed in texts[1]
            assert translate("status.no_outages") in texts[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("correct_date", "category"),
    [(True, "regressing_data"), (False, "invalid_current_date")],
)
async def test_monitor_distinguishes_older_current_data_from_wrong_date(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    correct_date: bool,
    category: str,
) -> None:
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, ScheduleStatus

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    initial = datetime(2026, 11, 17, 12, tzinfo=kyiv_zone)
    checked = initial + timedelta(minutes=1)
    adjacent = timedelta(days=1)
    current = DaySchedule(initial.date(), ScheduleStatus.NO_OUTAGES, ())
    waiting = DaySchedule(initial.date() + adjacent, ScheduleStatus.WAITING, ())
    candidate = (
        current
        if correct_date
        else DaySchedule(initial.date() - adjacent, ScheduleStatus.NO_OUTAGES, ())
    )
    fresh = Snapshot("2.1", initial, initial, current, waiting, ())
    rejected = Snapshot(
        "2.1", checked, initial - timedelta(minutes=1), candidate, waiting, ()
    )
    await _run_notification_sequence(
        tmp_path,
        monkeypatch,
        [(initial, fresh), (checked, rejected)],
        kyiv_zone=kyiv_zone,
    )

    refresh_failures = [
        item.getMessage()
        for item in caplog.records
        if item.getMessage().startswith("YASNO refresh failed")
    ]
    assert refresh_failures
    assert all(f"category={category}," in message for message in refresh_failures)


def _yasno_app_config(tmp_path: Path) -> Config:
    return Config(
        "123456:FICTIONAL_TOKEN",
        (123, 456),
        yasno_street="Fictional Street",
        yasno_house="7",
        notification_history_path=tmp_path / "history.sqlite",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_yasno_app_config], indirect=True)
async def test_lost_telegram_response_does_not_duplicate_yasno_notification(
    bot_app: Any,
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from unittest.mock import Mock

    from app.schedules.yasno import Snapshot, YasnoClient
    from app.schedules.yasno_models import DaySchedule, ScheduleStatus

    monkeypatch.setattr(asyncio, "sleep", _REAL_SLEEP)
    now = datetime(2026, 11, 19, 17, 30, tzinfo=kyiv_zone)
    monkeypatch.setattr(
        "app.bot.yasno_monitor.datetime", Mock(now=Mock(return_value=now))
    )
    today = DaySchedule(now.date(), ScheduleStatus.EMERGENCY, ())
    tomorrow = DaySchedule(now.date() + timedelta(days=1), ScheduleStatus.WAITING, ())
    monkeypatch.setattr(
        YasnoClient,
        "fetch",
        AsyncMock(return_value=Snapshot("2.1", now, now, today, tomorrow, ())),
    )
    request = HTTPXRequest.do_request
    timeouts: list[float] = []
    loop = asyncio.get_running_loop()
    monotonic = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: monotonic() + elapsed)

    async def accept(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: RequestData,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        nonlocal elapsed
        response = await request(self, url, method, request_data, **kwargs)
        if url.endswith("/sendMessage"):
            read_timeout = kwargs["read_timeout"]
            assert isinstance(read_timeout, (int, float))
            timeouts.append(read_timeout)
            if str(request_data.parameters["chat_id"]) == "123":
                # Start the response timer one second after the attempt timer.
                elapsed += 1
                try:
                    async with asyncio.timeout(read_timeout):
                        elapsed += read_timeout
                        await loop.create_future()
                except TimeoutError:
                    raise TimedOut() from httpx.ReadTimeout("FICTIONAL_SECRET")
        return response

    monkeypatch.setattr(HTTPXRequest, "do_request", accept)
    app, calls, _ = bot_app
    monitor = app.bot_data["schedule_monitor"]
    path = tmp_path / "history.sqlite"
    await app.start()
    try:
        async with asyncio.timeout(20):
            while monitor.status.successful_at is None:
                await asyncio.sleep(0.01)
            with closing(sqlite3.connect(path)) as history:
                while True:
                    results = history.execute(
                        "SELECT recipient, outcome, attempts FROM notifications "
                        "WHERE attempts > 0 ORDER BY recipient"
                    ).fetchall()
                    if len(results) == 2:
                        break
                    await asyncio.sleep(0.01)
    finally:
        await app.stop()

    assert results == [(123, "unconfirmed", 1), (456, "confirmed", 1)]
    await app.start()
    try:
        async with asyncio.timeout(5):
            while monitor.status.successful_at is None:
                await asyncio.sleep(0.01)
    finally:
        await app.stop()

    assert sorted(int(call["chat_id"]) for call in calls) == [123, 456]
    assert timeouts == [10, 10]
    warnings = [record.getMessage() for record in caplog.records]
    (warning,) = [message for message in warnings if "response timeout" in message]
    assert "YASNO" in warning and "attempts=1" in warning and "Retry skipped" in warning
    assert "last_attempt_seconds=" in warning and "outcome=unconfirmed" in warning
    assert "FICTIONAL_SECRET" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_yasno_app_config], indirect=True)
@pytest.mark.parametrize(
    ("forecast", "confirmed_emergency"),
    [("waiting", False), ("waiting", True), ("published", False), ("invalid", False)],
)
async def test_yasno_response_is_reflected_in_both_commands(
    bot_app: Any,
    kyiv_zone: ZoneInfo,
    monkeypatch: pytest.MonkeyPatch,
    forecast: str,
    confirmed_emergency: bool,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock, PropertyMock

    from app.schedules.yasno_planner import Planner

    monkeypatch.setattr(asyncio, "sleep", _REAL_SLEEP)
    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    monkeypatch.setattr(Planner, "next_refresh_seconds", PropertyMock(return_value=0))
    midnight = datetime(2026, 11, 20, tzinfo=kyiv_zone)
    tomorrow = midnight + timedelta(days=1)
    initial = midnight.replace(hour=15, minute=42)
    checked = initial.replace(minute=51)
    repeated = checked + timedelta(minutes=1)
    placeholder = {"start": 0, "end": 1440, "type": "NotPlanned"}
    current = {
        "date": midnight.isoformat(),
        "status": "ScheduleApplies",
        "slots": [
            {"start": start, "end": end, "type": kind}
            for start, end, kind in (
                (0, 270, "NotPlanned"),
                (270, 450, "Definite"),
                (450, 870, "NotPlanned"),
                (870, 1170, "Definite"),
                (1170, 1440, "NotPlanned"),
            )
        ],
    }
    tomorrow_record: dict[str, object] = {
        "date": tomorrow.isoformat(),
        "status": "WaitingForSchedule",
        "slots": [placeholder],
    }
    if forecast == "published":
        tomorrow_record.update(
            status="ScheduleApplies",
            slots=[
                {"start": 0, "end": 480, "type": "NotPlanned"},
                {"start": 480, "end": 600, "type": "Definite"},
                {"start": 600, "end": 1440, "type": "NotPlanned"},
            ],
        )
    elif forecast == "invalid":
        tomorrow_record["slots"] = [{**placeholder, "type": "Definite"}]
    initial_current = (
        {"date": midnight.isoformat(), "status": "EmergencyShutdowns", "slots": []}
        if confirmed_emergency
        else current
    )
    initial_forecast = {
        "date": tomorrow.isoformat(),
        "status": "EmergencyShutdowns",
        "slots": [],
    }
    responses = iter(
        [
            (initial, initial, initial_current, initial_forecast),
            (checked, checked, current, tomorrow_record),
            (repeated, checked, current, tomorrow_record),
        ]
    )
    clock = Mock()
    clock.now.return_value = initial
    monkeypatch.setattr("app.bot.yasno_monitor.datetime", clock)
    monkeypatch.setattr("app.bot.yasno_handlers.datetime", clock)
    monkeypatch.setattr("app.bot.handlers.datetime", clock)
    address = {
        "regions": [
            {"value": "Київ", "id": 25, "hasCities": False, "dsos": [{"id": 902}]}
        ],
        "streets": [{"value": "Fictional Street", "id": 5}],
        "houses": [{"value": "7", "id": 8}],
        "group": {"group": 49, "subgroup": 1},
    }

    async def respond(request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint in address:
            return httpx.Response(200, json=address[endpoint])
        assert endpoint == "planned-outages"
        response = next(responses, None)
        if response is None:
            await asyncio.Future[None]()
            raise AssertionError("Unexpected extra refresh completion.")
        stamp, updated, today_data, tomorrow_data = response
        clock.now.return_value = stamp
        return httpx.Response(
            200,
            json={
                "49.1": {
                    "updatedOn": updated.isoformat(),
                    "today": today_data,
                    "tomorrow": tomorrow_data,
                }
            },
        )

    app, calls, _ = bot_app
    monitor = app.bot_data["schedule_monitor"]
    assert isinstance(monitor, Monitor)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(
            "app.bot.yasno_monitor.httpx", SimpleNamespace(AsyncClient=lambda: client)
        )
        await app.start()
        try:
            async with asyncio.timeout(2):
                while monitor.status.checked_at != repeated:
                    await asyncio.sleep(0.01)
            notifications = calls.copy()
            calls.clear()
            for command in ("/power_schedule", "/status"):
                update = Update.de_json(
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 1,
                            "date": 1,
                            "chat": {"id": 123, "type": "private"},
                            "from": {
                                "id": 123,
                                "is_bot": False,
                                "first_name": "Example",
                            },
                            "text": command,
                            "entities": [
                                {
                                    "type": "bot_command",
                                    "offset": 0,
                                    "length": len(command),
                                }
                            ],
                        },
                    },
                    app.bot,
                )
                await app.process_update(update)
        finally:
            await app.stop()

    detail, overview = (call["text"] for call in calls)
    assert translate("status.location").format(group="49.1") in detail
    assert "04:30–07:30" in detail and "14:30–19:30" in detail
    assert ("🗓" in detail) is (forecast == "published")
    assert ("08:00–10:00" in detail) is (forecast == "published")
    assert translate("status.next.restoration").format(time="19:30") in detail
    if forecast == "published":
        assert translate("overview.following.restoration") in overview
        duration = " ".join(
            (
                translate("schedule.hours").format(count=12),
                translate("schedule.minutes").format(count=30),
            )
        )
        assert (
            translate("schedule.period").format(
                indent="",
                icon="💡",
                start="19:30",
                end="21.11.2026 о 08:00",
                duration=duration,
            )
            in overview
        )
    else:
        assert translate("overview.next.restoration").format(time="19:30") in overview
        assert "19:30–00:00" not in overview
    for text in (detail, overview):
        assert (translate("status.check_failed_date").format(date="21.11") in text) is (
            forecast == "invalid"
        )
        assert translate("status.check_failed") not in text
        assert translate("schedule.stale") not in text
        assert translate("status.emergency") not in text
        assert translate("overview.emergency_stale") not in text
        assert translate("schedule.resumed") not in text
    if forecast == "invalid":
        assert (
            translate("status.last_successful_check").format(time="20.11.2026 о 15:42")
            in detail
        )
    else:
        assert translate("status.checked").format(time="20.11.2026 о 15:52") in detail
    recipients = [
        int(call["chat_id"])
        for call in notifications
        if translate("schedule.resumed") in call["text"]
    ]
    assert sorted(recipients) == ([123, 456] if confirmed_emergency else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_yasno_app_config], indirect=True)
@pytest.mark.parametrize("newer_cancels", [False, True])
async def test_older_tomorrow_preserves_reminder_and_power_schedule(
    bot_app: Any,
    kyiv_zone: ZoneInfo,
    monkeypatch: pytest.MonkeyPatch,
    newer_cancels: bool,
) -> None:
    from unittest.mock import Mock, PropertyMock

    from app.schedules.yasno import Address, Snapshot, YasnoClient
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus
    from app.schedules.yasno_planner import Planner

    monkeypatch.setattr(asyncio, "sleep", _REAL_SLEEP)
    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    monkeypatch.setattr(Planner, "next_refresh_seconds", PropertyMock(return_value=0))
    initial = datetime(2026, 11, 17, 12, tzinfo=kyiv_zone)
    start = datetime(2026, 11, 18, 0, 10, tzinfo=kyiv_zone)
    due = start - timedelta(minutes=30)
    today_start = initial.replace(hour=23)
    today = DaySchedule(
        initial.date(),
        ScheduleStatus.APPLIES,
        (Interval(today_start, today_start + timedelta(minutes=50)),),
    )
    outage = DaySchedule(
        start.date(),
        ScheduleStatus.APPLIES,
        (Interval(start, start + timedelta(hours=2)),),
    )
    no_outages = DaySchedule(start.date(), ScheduleStatus.NO_OUTAGES, ())
    checked = initial + timedelta(minutes=1)
    older = Snapshot(
        "2.1", checked, initial - timedelta(minutes=1), today, no_outages, ()
    )
    sequence = [
        (initial, Snapshot("2.1", initial, initial, None, outage, ("today",))),
        (checked, older),
    ]
    latest = older
    if newer_cancels:
        cancelled = checked + timedelta(minutes=1)
        latest = Snapshot("2.1", cancelled, cancelled, today, no_outages, ())
        sequence.append((cancelled, latest))
    sequence.append((due, latest))
    after_reminder = due + timedelta(seconds=1)
    responses = iter(sequence)
    clock = Mock()
    clock.now.return_value = initial
    monkeypatch.setattr("app.bot.yasno_monitor.datetime", clock)
    monkeypatch.setattr("app.bot.yasno_handlers.datetime", clock)

    def _fetch(address: Address, *, now: datetime, source_zone: ZoneInfo) -> Snapshot:
        assert address == Address("Fictional Street", "7") and source_zone == kyiv_zone
        stamp, evidence = next(responses, (after_reminder, latest))
        clock.now.return_value = stamp
        return evidence

    monkeypatch.setattr(YasnoClient, "fetch", AsyncMock(side_effect=_fetch))
    app, calls, _ = bot_app
    monitor = app.bot_data["schedule_monitor"]
    assert isinstance(monitor, Monitor)
    update = Update.de_json(
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "date": 1,
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123, "is_bot": False, "first_name": "Example"},
                "text": "/power_schedule",
                "entities": [{"type": "bot_command", "offset": 0, "length": 15}],
            },
        },
        app.bot,
    )
    await app.start()
    try:
        async with asyncio.timeout(2):
            while monitor.status.checked_at != after_reminder:
                await asyncio.sleep(0.01)
        notifications = calls.copy()
        calls.clear()
        await app.process_update(update)
    finally:
        await app.stop()
    (reply,) = calls
    today_text, tomorrow_text = reply["text"].split("🗓", 1)
    assert "23:00–23:50" in today_text
    assert ("00:10–02:10" in tomorrow_text) is not newer_cancels
    assert (translate("status.no_outages") in tomorrow_text) is newer_cancels
    before = translate("schedule.before").format(
        kind=translate("schedule.label.outage").lower(), minutes="30"
    )
    reminder_attempts = [
        int(call["chat_id"]) for call in notifications if before in call["text"]
    ]
    assert sorted(reminder_attempts) == ([] if newer_cancels else [123, 456])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("slot_minutes", "display_zone", "page_count"),
    [(5, None, 2), (10, "America/Toronto", 2), (60, None, 1)],
)
async def test_tomorrow_publication_and_revision_respect_message_limit(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slot_minutes: int,
    display_zone: str | None,
    page_count: int,
) -> None:
    import hashlib
    import json
    from xml.etree.ElementTree import fromstring

    from app.bot.yasno_formatting import format_day_heading, format_intervals
    from app.bot.yasno_history import History
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, ScheduleStatus, decode_day

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    time_zone = ZoneInfo(display_zone) if display_zone else kyiv_zone
    initial = datetime(2026, 11, 17, 12, tzinfo=kyiv_zone)
    tomorrow = (initial + timedelta(days=1)).replace(hour=0)
    today = DaySchedule(initial.date(), ScheduleStatus.NO_OUTAGES, ())
    heading = format_day_heading(
        tomorrow.date(), today=None if display_zone else initial.date()
    )

    def _snapshot(at: datetime, first_outage: int) -> Snapshot:
        slots = [
            {
                "start": offset,
                "end": offset + slot_minutes,
                "type": "Definite"
                if offset % (2 * slot_minutes) == first_outage
                else "NotPlanned",
            }
            for offset in range(0, 24 * 60, slot_minutes)
        ]
        schedule = decode_day(
            {"date": tomorrow.isoformat(), "status": "ScheduleApplies", "slots": slots},
            tomorrow.date(),
            source_zone=kyiv_zone,
        )
        return Snapshot("2.1", at, at, today, schedule, ())

    changed = initial + timedelta(minutes=1)
    unchanged = changed + timedelta(minutes=1)
    published, revised = _snapshot(initial, 0), _snapshot(changed, slot_minutes)
    sequence = [(initial, published), (changed, revised), (unchanged, revised)]
    final_row = "16:50–17:00" if display_zone else "23:55–00:00"
    calls, _ = await _run_notification_sequence(
        tmp_path,
        monkeypatch,
        sequence,
        kyiv_zone=kyiv_zone,
        time_zone=time_zone,
        reject=lambda recipient, text: recipient == 456 and final_row in text,
    )

    expected_rows: list[str] = []
    for snapshot in (published, revised):
        assert snapshot.tomorrow is not None
        intervals = format_intervals(
            snapshot.tomorrow, source_zone=kyiv_zone, time_zone=time_zone
        )
        assert (len(intervals) > _MAX_TEXT_LENGTH) is (page_count > 1)
        expected_rows.extend(intervals.splitlines())
    title = translate("schedule.changed").splitlines()[0]
    for recipient in (123, 456):
        pages = [text for target, text in calls if target == recipient]
        assert len(pages) == 2 * page_count
        assert [index for index, page in enumerate(pages) if title in page] == [
            page_count
        ]
        rows: list[str] = []
        for page in pages:
            assert heading in page
            assert translate("status.location").format(group="2.1") in page
            visible = "".join(fromstring(f"<message>{page}</message>").itertext())
            assert 0 < len(visible) <= _MAX_TEXT_LENGTH
            rows.extend(
                line for line in visible.splitlines() if line.startswith("    ")
            )
        assert rows == expected_rows

    scope = hashlib.sha256(b"Fictional Street:7").hexdigest()
    with History(tmp_path / "history.sqlite") as history:
        marker = history.marker(f"{scope}:change:{tomorrow.date()}")
        assert marker is not None
        _, identity = json.loads(marker)
        assert (
            history.outcome(identity, 123)
            == history.outcome(identity, 456)
            == "confirmed"
        )
        if page_count == 2:
            assert history.outcome(f"{identity}:part:2", 123) == "confirmed"
            assert history.outcome(f"{identity}:part:2", 456) == "rejected"

    restarted, _ = await _run_notification_sequence(
        tmp_path,
        monkeypatch,
        [(unchanged, revised)],
        kyiv_zone=kyiv_zone,
        time_zone=time_zone,
    )
    assert restarted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_second", [False, True])
async def test_dense_group_change_delivers_and_records_each_date_separately(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reject_second: bool,
) -> None:
    import hashlib
    import json
    from xml.etree.ElementTree import fromstring

    from app.bot.yasno_formatting import format_day_heading, format_intervals
    from app.bot.yasno_history import History
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, ScheduleStatus, decode_day

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    slots = [
        {
            "start": offset,
            "end": offset + 15,
            "type": "Definite" if offset % 30 == 0 else "NotPlanned",
        }
        for offset in range(0, 24 * 60, 15)
    ]
    today, tomorrow = (
        decode_day(
            {"date": start.isoformat(), "status": "ScheduleApplies", "slots": slots},
            start.date(),
            source_zone=kyiv_zone,
        )
        for start in (midnight, midnight + timedelta(days=1))
    )
    initial = midnight.replace(hour=6)
    changed = initial + timedelta(minutes=1)
    no_outages = DaySchedule(today.day, ScheduleStatus.NO_OUTAGES, ())
    waiting = DaySchedule(tomorrow.day, ScheduleStatus.WAITING, ())
    first = Snapshot("2.1", initial, initial, no_outages, waiting, ())
    new = Snapshot("3.1", changed, changed, today, tomorrow, ())
    sequence = [(initial, first), (changed, new), (changed + timedelta(minutes=1), new)]
    today_heading = format_day_heading(today.day, today=today.day)
    tomorrow_heading = format_day_heading(tomorrow.day, today=today.day)
    title = (
        translate("schedule.group_changed")
        .splitlines()[0]
        .format(previous_group="2.1", group="3.1")
    )
    calls, _ = await _run_notification_sequence(
        tmp_path,
        monkeypatch,
        sequence,
        kyiv_zone=kyiv_zone,
        reject=lambda recipient, text: (
            reject_second and recipient == 456 and tomorrow_heading in text
        ),
    )

    for recipient in (123, 456):
        pages = [
            text
            for target, text in calls
            if target == recipient
            and (today_heading in text or tomorrow_heading in text)
        ]
        assert len(pages) == 2
        for page, heading, day in zip(
            pages, (today_heading, tomorrow_heading), (today, tomorrow), strict=True
        ):
            assert heading in page
            assert translate("status.location").format(group="3.1") in page
            root = fromstring(f"<message>{page}</message>")
            visible = "".join(root.itertext())
            assert 0 < len(visible) <= _MAX_TEXT_LENGTH
            assert [
                line for line in visible.splitlines() if line.startswith("    ")
            ] == format_intervals(
                day, after=changed, source_zone=kyiv_zone
            ).splitlines()
        assert title in pages[0]

    scope = hashlib.sha256(b"Fictional Street:7").hexdigest()
    with History(tmp_path / "history.sqlite") as history:
        marker = history.marker(f"{scope}:change:{today.day}")
        assert marker is not None
        _, identity = json.loads(marker)
        for recipient in (123, 456):
            assert history.outcome(identity, recipient) == "confirmed"
            expected = "rejected" if reject_second and recipient == 456 else "confirmed"
            assert history.outcome(f"{identity}:part:2", recipient) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_day", ["today", "tomorrow"])
@pytest.mark.parametrize("followed_by_failure", [False, True])
async def test_detailed_schedule_tracks_freshness_per_day_after_partial_refresh(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_day: str,
    followed_by_failure: bool,
) -> None:
    from app.bot.yasno_status import StatusSnapshot
    from app.schedules.yasno import Snapshot, SourceError
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    initial = datetime(2026, 11, 17, 13, tzinfo=kyiv_zone)
    checked = initial + timedelta(minutes=1)
    tomorrow = initial + timedelta(days=1)

    def _day(stamp: datetime, hour: int) -> DaySchedule:
        start = stamp.replace(hour=hour)
        return DaySchedule(
            stamp.date(),
            ScheduleStatus.APPLIES,
            (Interval(start, start + timedelta(hours=1)),),
        )

    initial_response = Snapshot(
        "2.1", initial, initial, _day(initial, 16), _day(tomorrow, 8), ()
    )
    partial = Snapshot(
        "2.1",
        checked,
        checked,
        _day(initial, 17) if invalid_day == "tomorrow" else None,
        _day(tomorrow, 9) if invalid_day == "today" else None,
        (invalid_day,),
    )
    sequence: list[tuple[datetime, object]] = [
        (initial, initial_response),
        (checked, partial),
    ]
    if followed_by_failure:
        sequence.append((checked + timedelta(minutes=1), SourceError("network")))
    _, view = await _run_notification_sequence(
        tmp_path, monkeypatch, sequence, kyiv_zone=kyiv_zone
    )
    assert isinstance(view, StatusSnapshot)
    (text,) = format_status_messages(
        view,
        now=sequence[-1][0],
        max_text_length=_MAX_TEXT_LENGTH,
        source_zone=kyiv_zone,
    )
    if followed_by_failure:
        assert translate("status.check_failed") in text
    else:
        assert text.count(translate("status.check_failed_section")) == 1
    today_text, tomorrow_text = text.split("🗓", 1)
    for day, section in (("today", today_text), ("tomorrow", tomorrow_text)):
        stale = followed_by_failure or day == invalid_day
        label = (
            "status.prior_schedule"
            if followed_by_failure
            else "status.check_failed_section"
        )
        assert (translate(label) in section) is stale
        assert (translate("schedule.basis") in section) is not stale
    assert ("17:00–18:00" if invalid_day == "tomorrow" else "16:00–17:00") in today_text
    assert ("09:00–10:00" if invalid_day == "today" else "08:00–09:00") in tomorrow_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["current_restoration", "late_outage", "late_restoration"]
)
async def test_changed_summary_delivers_covered_event_exactly_once(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:

    from app.i18n.messages import translate
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    initial = datetime(2026, 11, 16, 11, tzinfo=kyiv_zone)
    waiting = DaySchedule(
        initial.date() + timedelta(days=1), ScheduleStatus.WAITING, ()
    )

    def _evidence(now: datetime, hours: tuple[tuple[int, int], ...]) -> Snapshot:
        return Snapshot(
            "2.1",
            now,
            now,
            DaySchedule(
                now.date(),
                ScheduleStatus.APPLIES if hours else ScheduleStatus.NO_OUTAGES,
                tuple(
                    Interval(
                        now.replace(hour=start, minute=0, second=0),
                        now.replace(hour=end, minute=0, second=0),
                    )
                    for start, end in hours
                ),
            ),
            waiting,
            (),
        )

    if mode == "current_restoration":
        changed = initial.replace(hour=13)
        sequence = [
            (initial, _evidence(initial, ((12, 13), (16, 18)))),
            (changed, _evidence(changed, ((12, 13), (17, 18)))),
            (
                changed + timedelta(seconds=1),
                _evidence(changed + timedelta(seconds=1), ((12, 13), (17, 18))),
            ),
        ]
        calls, _ = await _run_notification_sequence(
            tmp_path, monkeypatch, sequence, kyiv_zone=kyiv_zone
        )
        line = translate("schedule.at").format(
            icon="🟢",
            kind=translate("schedule.label.restoration"),
        )
        assert len(calls) == 2
        assert all(text.count(line) == 1 and "17:00–18:00" in text for _, text in calls)
    else:
        changed = initial.replace(hour=12, minute=45)
        event = initial.replace(hour=13)
        hours = ((13, 14),) if mode == "late_outage" else ((12, 13),)
        stamps = [
            changed,
            changed + timedelta(seconds=1),
            event,
            event + timedelta(seconds=1),
        ]
        sequence = [(initial, _evidence(initial, ()))] + [
            (stamp, _evidence(stamp, hours)) for stamp in stamps
        ]
        calls, _ = await _run_notification_sequence(
            tmp_path, monkeypatch, sequence, kyiv_zone=kyiv_zone
        )
        kind = "outage" if mode == "late_outage" else "restoration"
        label = translate("schedule.label." + kind)
        before = translate(
            "schedule.before.compact" if kind == "outage" else "schedule.before"
        ).format(kind=label if kind == "outage" else label.lower(), minutes="15")
        at = translate(
            "schedule.at" if kind == "outage" else "schedule.at.timed"
        ).format(
            icon="🔴" if kind == "outage" else "🟢",
            time="13:00",
            kind=label if kind == "outage" else label.lower(),
        )
        assert len(calls) == 4
        for recipient in (123, 456):
            texts = [text for target, text in calls if target == recipient]
            assert len(texts) == 2
            assert texts[0].count(before) == 1
            if kind == "outage":
                assert texts[0].count("13:00–14:00") == 1
            assert texts[1].count(at) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("emergency", [False, True])
async def test_invalid_today_publishes_valid_tomorrow_and_preserves_health(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emergency: bool,
) -> None:
    from app.bot.yasno_status import (
        StatusSnapshot,
        format_schedule_overview,
        format_status,
    )
    from app.i18n.messages import translate
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    initial = datetime(2026, 11, 16, 12, tzinfo=UTC)
    today = DaySchedule(
        initial.date(),
        ScheduleStatus.EMERGENCY if emergency else ScheduleStatus.NO_OUTAGES,
        (),
    )
    waiting = DaySchedule(
        initial.date() + timedelta(days=1), ScheduleStatus.WAITING, ()
    )
    sequence: list[tuple[datetime, object]] = [
        (initial, Snapshot("2.1", initial, initial, today, waiting, ()))
    ]
    for minutes, hour in ((1, 8), (2, 10), (3, 10)):
        stamp = initial + timedelta(minutes=minutes)
        start = datetime(2026, 11, 17, hour, tzinfo=kyiv_zone)
        tomorrow = DaySchedule(
            start.date(),
            ScheduleStatus.APPLIES,
            (Interval(start, start + timedelta(hours=2)),),
        )
        sequence.append(
            (stamp, Snapshot("2.1", stamp, stamp, None, tomorrow, ("today",)))
        )
    calls, view = await _run_notification_sequence(
        tmp_path, monkeypatch, sequence, kyiv_zone=kyiv_zone
    )
    assert isinstance(view, StatusSnapshot)
    assert view.failed and view.emergency is emergency
    assert view.successful_at == initial
    if emergency:
        overview = format_schedule_overview(
            view, now=sequence[-1][0], source_zone=kyiv_zone
        )
        assert translate("status.emergency") not in overview
        assert translate("overview.emergency_stale") in overview
    text = format_status(view, now=sequence[-1][0], source_zone=kyiv_zone)
    assert (
        translate("status.tomorrow").format(
            date="17.11.2026", weekday=translate("schedule.weekday.1")
        )
        in text
    )
    assert "10:00–12:00" in text
    warning = (
        translate("status.check_failed_date").format(date="16.11")
        if emergency
        else translate("status.check_failed_section")
    )
    assert warning in text
    for recipient in (123, 456):
        texts = [message for target, message in calls if target == recipient]
        assert len(texts) == (3 if emergency else 2)
        assert "08:00–10:00" in texts[-2]
        assert "10:00–12:00" in texts[-1]
        assert "17.11.2026" in texts[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("emergency", [False, True])
async def test_overview_distinguishes_partial_yasno_response_from_transport_failure(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emergency: bool,
) -> None:
    from app.bot.yasno_status import StatusSnapshot, format_schedule_overview
    from app.i18n.messages import translate
    from app.schedules.yasno import Snapshot, SourceError
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    now = datetime(2026, 11, 16, 8, tzinfo=kyiv_zone)
    interval = Interval(now.replace(hour=9), now.replace(hour=11))
    tomorrow = DaySchedule(now.date() + timedelta(days=1), ScheduleStatus.WAITING, ())
    today = DaySchedule(
        now.date(),
        ScheduleStatus.EMERGENCY if emergency else ScheduleStatus.APPLIES,
        () if emergency else (interval,),
    )
    partial = Snapshot("2.1", now, now, today, None, ("tomorrow",))
    following = now + timedelta(minutes=1)
    sequence: list[tuple[datetime, object]] = [
        (now, partial),
    ]
    if emergency:
        sequence = [
            (now, Snapshot("2.1", now, now, today, tomorrow, ())),
            (following, SourceError("network", resolved_group="2.1")),
        ]
    _, view = await _run_notification_sequence(
        tmp_path, monkeypatch, sequence, kyiv_zone=kyiv_zone
    )
    assert isinstance(view, StatusSnapshot)
    overview = format_schedule_overview(
        view, now=sequence[-1][0], source_zone=kyiv_zone
    )
    if emergency:
        assert view.emergency
        assert overview.splitlines()[0] == translate("status.check_failed")
        assert translate("status.emergency") not in overview
        assert translate("overview.emergency_stale") in overview
    else:
        assert translate("status.check_failed_date").format(date="17.11") in overview
        assert translate("overview.following.outage") in overview
        assert (
            translate("schedule.period").format(
                indent="",
                icon="▪️",
                start="09:00",
                end="11:00",
                duration=translate("schedule.hours").format(count=2),
            )
            in overview
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("crosses_midnight", [False, True])
async def test_rejected_emergency_keeps_the_known_schedule_and_reminders(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    crosses_midnight: bool,
) -> None:
    from app.bot.yasno_status import StatusSnapshot
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    initial = midnight - timedelta(hours=2)
    latest = midnight - timedelta(hours=1)
    checked = midnight + timedelta(seconds=1)
    event = midnight.replace(hour=8)
    due = event - timedelta(minutes=30)
    previous = DaySchedule(initial.date(), ScheduleStatus.NO_OUTAGES, ())
    today = DaySchedule(
        event.date(),
        ScheduleStatus.APPLIES,
        (Interval(event, event + timedelta(hours=2)),),
    )
    emergency = DaySchedule(event.date(), ScheduleStatus.EMERGENCY, ())
    published = Snapshot("2.1", initial, initial, previous, today, ())
    confirmed = Snapshot("2.1", latest, latest, previous, None, ("tomorrow",))
    older_version = initial + timedelta(minutes=30)
    older = (
        Snapshot(
            "2.1",
            midnight - timedelta(seconds=1),
            older_version,
            previous,
            emergency,
            (),
        )
        if crosses_midnight
        else Snapshot("2.1", checked, older_version, emergency, None, ("tomorrow",))
    )
    sequence = [
        (initial, published),
        (latest, confirmed),
        (checked, older),
        (due, older),
        (event, older),
    ]
    calls, view = await _run_notification_sequence(
        tmp_path, monkeypatch, sequence, kyiv_zone=kyiv_zone
    )

    assert isinstance(view, StatusSnapshot)
    assert not view.emergency and view.days == (today,)
    for render in (format_schedule_overview, format_status):
        text = render(view, now=event, source_zone=kyiv_zone)
        assert translate("overview.emergency_stale") not in text
        assert translate("status.emergency") not in text
    kind = translate("schedule.label.outage")
    before = translate("schedule.before").format(kind=kind.lower(), minutes="30")
    at = translate("schedule.at").format(icon="🔴", kind=kind)
    for recipient in (123, 456):
        texts = [text for target, text in calls if target == recipient]
        assert len(texts) == 3
        assert "08:00–10:00" in texts[0]
        assert before in texts[1] and at in texts[2]


@pytest.mark.asyncio
async def test_confirmed_emergency_takes_effect_despite_newer_forecast(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import json

    from app.bot.yasno_history import History
    from app.bot.yasno_status import StatusSnapshot
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    initial = midnight - timedelta(hours=2)
    published = midnight - timedelta(hours=1)
    checked = midnight + timedelta(minutes=5)
    event = midnight.replace(hour=8)
    previous = DaySchedule(initial.date(), ScheduleStatus.NO_OUTAGES, ())
    planned = DaySchedule(
        event.date(),
        ScheduleStatus.APPLIES,
        (Interval(event, event + timedelta(hours=2)),),
    )
    emergency = DaySchedule(event.date(), ScheduleStatus.EMERGENCY, ())
    baseline = Snapshot("2.1", initial, initial, previous, None, ("tomorrow",))
    forecast = Snapshot("2.1", published, published, None, planned, ("today",))
    current = Snapshot(
        "2.1", checked, initial + timedelta(minutes=30), emergency, None, ("tomorrow",)
    )
    checked_again = checked + timedelta(minutes=1)
    older_schedule = Snapshot(
        "2.1",
        checked_again,
        initial + timedelta(minutes=35),
        DaySchedule(event.date(), ScheduleStatus.NO_OUTAGES, ()),
        None,
        ("tomorrow",),
    )
    calls, view = await _run_notification_sequence(
        tmp_path,
        monkeypatch,
        [
            (initial, baseline),
            (published, forecast),
            (checked, current),
            (checked_again, older_schedule),
            (event - timedelta(minutes=30), current),
            (event, current),
        ],
        kyiv_zone=kyiv_zone,
    )

    assert isinstance(view, StatusSnapshot)
    assert view.emergency and view.confirmed_today == emergency.day
    assert translate("overview.emergency") in format_schedule_overview(
        view, now=event, source_zone=kyiv_zone
    )
    for recipient in (123, 456):
        details, alert = [text for target, text in calls if target == recipient]
        assert "08:00–10:00" in details
        assert translate("schedule.emergency") in alert

    namespace = hashlib.sha256("Київ:Fictional Street:7".encode()).hexdigest()
    scope = hashlib.sha256(b"Fictional Street:7").hexdigest()
    with History(tmp_path / "history.sqlite") as history:
        assert history.marker(namespace + ":emergency") == "true"
        marker = history.marker(scope + ":state")
        assert marker is not None
        state, _ = json.loads(marker)
        assert state == "schedule.emergency:2.1"


@pytest.mark.asyncio
@pytest.mark.parametrize("no_outages", [False, True])
async def test_confirmed_recovery_takes_effect_despite_newer_emergency_forecast(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_outages: bool,
) -> None:
    import hashlib
    import json

    from app.bot.yasno_history import History
    from app.bot.yasno_status import StatusSnapshot
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    initial = midnight - timedelta(hours=2)
    published = midnight - timedelta(hours=1)
    checked = midnight.replace(hour=6)
    initial_emergency = DaySchedule(initial.date(), ScheduleStatus.EMERGENCY, ())
    emergency_forecast = DaySchedule(midnight.date(), ScheduleStatus.EMERGENCY, ())
    yesterday = Snapshot(
        "2.1", initial, initial, initial_emergency, None, ("tomorrow",)
    )
    forecast = Snapshot(
        "2.1", published, published, None, emergency_forecast, ("today",)
    )
    event = (
        midnight + timedelta(days=1, minutes=10)
        if no_outages
        else midnight.replace(hour=8)
    )
    planned = DaySchedule(
        event.date(),
        ScheduleStatus.APPLIES,
        (Interval(event, event + timedelta(hours=2)),),
    )
    previous_forecast = DaySchedule(midnight.date(), ScheduleStatus.NO_OUTAGES, ())
    delivered_late = published + timedelta(minutes=1)
    outdated_forecast = Snapshot(
        "2.1",
        delivered_late,
        initial + timedelta(minutes=15),
        None,
        previous_forecast,
        ("today",),
    )
    recovery = Snapshot(
        "2.1",
        checked,
        initial + timedelta(minutes=30),
        previous_forecast if no_outages else planned,
        planned if no_outages else None,
        () if no_outages else ("tomorrow",),
    )
    due = event - timedelta(minutes=30)
    calls, view = await _run_notification_sequence(
        tmp_path,
        monkeypatch,
        [
            (initial, yesterday),
            (published, forecast),
            (delivered_late, outdated_forecast),
            (checked, recovery),
            (due, recovery),
        ],
        kyiv_zone=kyiv_zone,
    )

    assert isinstance(view, StatusSnapshot)
    assert not view.emergency and view.confirmed_today == midnight.date()
    kind = translate("schedule.label.outage")
    before = translate("schedule.before").format(kind=kind.lower(), minutes="30")
    key = "schedule.no_outages" if no_outages else "schedule.resumed"
    for recipient in (123, 456):
        texts = [text for target, text in calls if target == recipient]
        assert translate("schedule.emergency") in texts[0]
        assert translate(key) in texts[1]
        assert sum(translate(key) in text for text in texts) == 1
        assert sum(before in text for text in texts) == 1

    namespace = hashlib.sha256("Київ:Fictional Street:7".encode()).hexdigest()
    scope = hashlib.sha256(b"Fictional Street:7").hexdigest()
    with History(tmp_path / "history.sqlite") as history:
        assert history.marker(namespace + ":emergency") == "false"
        marker = history.marker(scope + ":state")
        assert marker is not None
        state, _ = json.loads(marker)
        assert state == f"{key}:2.1"


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh_recovery", [False, True])
async def test_older_publication_after_midnight_keeps_emergency_latched(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fresh_recovery: bool,
) -> None:
    import hashlib
    import json

    from app.bot.yasno_history import History
    from app.bot.yasno_status import StatusSnapshot
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    initial = midnight - timedelta(minutes=10)
    checked = midnight.replace(hour=6)
    event = checked.replace(hour=8)
    due = event - timedelta(minutes=30)
    resume = due + timedelta(minutes=10)
    emergency = DaySchedule(initial.date(), ScheduleStatus.EMERGENCY, ())
    today = DaySchedule(
        event.date(),
        ScheduleStatus.APPLIES,
        (Interval(event, event + timedelta(hours=2)),),
    )
    tomorrow_event = event + timedelta(days=1, hours=1)
    tomorrow = DaySchedule(
        tomorrow_event.date(),
        ScheduleStatus.APPLIES,
        (Interval(tomorrow_event, tomorrow_event + timedelta(hours=2)),),
    )
    previous = Snapshot("2.1", initial, initial, emergency, None, ("tomorrow",))
    older = Snapshot(
        "2.1", checked, initial - timedelta(minutes=1), today, tomorrow, ()
    )
    sequence = [(initial, previous), (checked, older), (due, older)]
    final = older
    if fresh_recovery:
        final = Snapshot("2.1", resume, resume, today, tomorrow, ())
        sequence.append((resume, final))
    sequence.append((event, final))
    calls, view = await _run_notification_sequence(
        tmp_path, monkeypatch, sequence, kyiv_zone=kyiv_zone
    )

    assert isinstance(view, StatusSnapshot)
    assert view.emergency is not fresh_recovery
    assert view.confirmed_tomorrow == tomorrow.day
    assert (view.confirmed_today == today.day) is fresh_recovery
    assert view.days == (today, tomorrow)
    kind = translate("schedule.label.outage")
    before = translate("schedule.before").format(kind=kind.lower(), minutes="30")
    at = translate("schedule.at").format(icon="🔴", kind=kind)
    resumed = translate("schedule.resumed")
    for recipient in (123, 456):
        texts = [text for target, text in calls if target == recipient]
        assert translate("schedule.emergency") in texts[0]
        assert "09:00–11:00" in texts[1]
        assert all(before not in text for text in texts)
        assert sum(resumed in text for text in texts) == int(fresh_recovery)
        assert sum(at in text for text in texts) == int(fresh_recovery)

    namespace = hashlib.sha256("Київ:Fictional Street:7".encode()).hexdigest()
    scope = hashlib.sha256(b"Fictional Street:7").hexdigest()
    with History(tmp_path / "history.sqlite") as history:
        assert history.marker(namespace + ":emergency") == (
            "false" if fresh_recovery else "true"
        )
        marker = history.marker(scope + ":state")
        assert marker is not None
        transition, _ = json.loads(marker)
        assert transition == (
            "schedule.resumed:2.1" if fresh_recovery else "schedule.emergency:2.1"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("tomorrow_published", [False, True])
async def test_resumption_delivers_detailed_schedule_once_per_recipient(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tomorrow_published: bool,
) -> None:
    from app.i18n.messages import translate
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    initial = datetime(2026, 11, 17, 9, tzinfo=kyiv_zone)
    resumed = initial + timedelta(minutes=1)
    next_day = initial + timedelta(days=1)
    emergency = DaySchedule(initial.date(), ScheduleStatus.EMERGENCY, ())
    current = DaySchedule(
        initial.date(),
        ScheduleStatus.APPLIES,
        (Interval(initial.replace(hour=13), initial.replace(hour=18)),),
    )
    waiting = DaySchedule(next_day.date(), ScheduleStatus.WAITING, ())
    tomorrow = (
        DaySchedule(
            next_day.date(),
            ScheduleStatus.APPLIES,
            (Interval(next_day.replace(hour=10), next_day.replace(hour=12)),),
        )
        if tomorrow_published
        else waiting
    )
    sequence = [
        (initial, Snapshot("49.1", initial, initial, emergency, waiting, ())),
        (resumed, Snapshot("49.1", resumed, resumed, current, tomorrow, ())),
    ]
    calls, _ = await _run_notification_sequence(
        tmp_path, monkeypatch, sequence, kyiv_zone=kyiv_zone
    )
    location = translate("status.location").format(group="49.1")
    for recipient in (123, 456):
        texts = [text for target, text in calls if target == recipient]
        assert len(texts) == 2
        assert texts[0] == location + "\n" + translate("schedule.emergency")
        text = texts[1]
        assert text.startswith(location + "\n" + translate("schedule.resumed") + "\n\n")
        assert "17.11.2026" in text
        assert "💡 00:00–13:00" in text
        assert "▪️ 13:00–18:00" in text
        assert "💡 18:00–00:00" in text
        assert ("18.11.2026" in text) is tomorrow_published
        assert ("▪️ 10:00–12:00" in text) is tomorrow_published


@pytest.mark.asyncio
@pytest.mark.parametrize("today_slot_minutes", [15, 5])
async def test_resumption_delivers_dense_tomorrow_schedule_separately(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    today_slot_minutes: int,
) -> None:
    from xml.etree.ElementTree import fromstring

    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, ScheduleStatus, decode_day

    midnight = datetime(2026, 11, 17, tzinfo=kyiv_zone)
    tomorrow_start = midnight + timedelta(days=1)

    def _dense_day(start: datetime, minutes: int) -> DaySchedule:
        slots = [
            {
                "start": offset,
                "end": offset + minutes,
                "type": "Definite" if offset % (2 * minutes) == 0 else "NotPlanned",
            }
            for offset in range(0, 24 * 60, minutes)
        ]
        return decode_day(
            {"date": start.isoformat(), "status": "ScheduleApplies", "slots": slots},
            start.date(),
            source_zone=kyiv_zone,
        )

    today = _dense_day(midnight, today_slot_minutes)
    tomorrow = _dense_day(tomorrow_start, 15)
    initial = midnight + timedelta(hours=9)
    resumed = initial + timedelta(minutes=1)
    unchanged = resumed + timedelta(minutes=1)
    emergency = DaySchedule(today.day, ScheduleStatus.EMERGENCY, ())
    waiting = DaySchedule(tomorrow.day, ScheduleStatus.WAITING, ())
    recovery = Snapshot("49.1", resumed, resumed, today, tomorrow, ())
    sequence = [
        (initial, Snapshot("49.1", initial, initial, emergency, waiting, ())),
        (resumed, recovery),
        (unchanged, recovery),
    ]
    calls, _ = await _run_notification_sequence(
        tmp_path, monkeypatch, sequence, kyiv_zone=kyiv_zone
    )

    for recipient in (123, 456):
        texts = [text for target, text in calls if target == recipient]
        assert all(
            len("".join(fromstring(f"<message>{text}</message>").itertext()))
            <= _MAX_TEXT_LENGTH
            for text in texts
        )
        resumed_messages = [
            text for text in texts if translate("schedule.resumed") in text
        ]
        assert len(resumed_messages) == 1
        assert ("17.11.2026" in resumed_messages[0]) is (today_slot_minutes == 15)
        assert "18.11.2026" not in resumed_messages[0]
        tomorrow_messages = [text for text in texts if "18.11.2026" in text]
        assert len(tomorrow_messages) == 1
        assert "▪️ 00:00–00:15" in tomorrow_messages[0]
        assert "💡 23:45–00:00" in tomorrow_messages[0]
