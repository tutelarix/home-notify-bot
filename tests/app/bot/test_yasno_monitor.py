import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.bot.delivery import DeliveryResult, DeliveryStatus
from app.bot.yasno_monitor import Monitor
from app.bot.yasno_status import (
    format_schedule_overview,
    format_status,
    format_status_messages,
)
from app.core.config import YasnoConfig
from app.i18n.messages import translate

_MAX_TEXT_LENGTH = 4096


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
    assert "3.1" in calls[-1][1]
    assert "16.11.2026" in calls[-1][1] and "17.11.2026" in calls[-1][1]
    assert translate("status.no_outages") in calls[-1][1]
    assert (
        "10:00–12:00" if published else translate("status.waiting_tomorrow")
    ) in calls[-1][1]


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

    async def _fetch(
        address: object, *, now: datetime, source_zone: ZoneInfo
    ) -> object:
        nonlocal count
        stamp, evidence = sequence[min(count, len(sequence) - 1)]
        count += 1
        clock.now.return_value = stamp
        if isinstance(evidence, Exception):
            raise evidence
        return evidence

    async def _send(recipient: int, *, text: str, parse_mode: str) -> DeliveryResult:
        assert parse_mode == "HTML"
        calls.append((recipient, text))
        status = (
            DeliveryStatus.REJECTED
            if reject is not None and reject(recipient, text)
            else DeliveryStatus.CONFIRMED
        )
        return DeliveryResult(status, attempts=1)

    async def _simulate_delivery(
        send: Callable[[], Awaitable[object]],
    ) -> DeliveryResult:
        result = await send()
        assert isinstance(result, DeliveryResult)
        return result

    if reject is not None:
        monkeypatch.setattr("app.bot.delivery.deliver", _simulate_delivery)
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
async def test_dense_tomorrow_publication_and_revision_split_in_display_zone(
    kyiv_zone: ZoneInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import json
    from xml.etree.ElementTree import fromstring

    from app.bot.yasno_formatting import format_day_heading, format_intervals
    from app.bot.yasno_history import History
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, ScheduleStatus, decode_day

    monkeypatch.setattr("app.bot.yasno_monitor._TICK_SECONDS", 0.01)
    time_zone = ZoneInfo("America/Toronto")
    initial = datetime(2026, 11, 17, 12, tzinfo=kyiv_zone)
    tomorrow = (initial + timedelta(days=1)).replace(hour=0)
    today = DaySchedule(initial.date(), ScheduleStatus.NO_OUTAGES, ())
    heading = format_day_heading(tomorrow.date(), today=None)

    def _snapshot(at: datetime, first_outage: int) -> Snapshot:
        slots = [
            {
                "start": offset,
                "end": offset + 10,
                "type": "Definite" if offset % 20 == first_outage else "NotPlanned",
            }
            for offset in range(0, 24 * 60, 10)
        ]
        schedule = decode_day(
            {"date": tomorrow.isoformat(), "status": "ScheduleApplies", "slots": slots},
            tomorrow.date(),
            source_zone=kyiv_zone,
        )
        return Snapshot("2.1", at, at, today, schedule, ())

    changed = initial + timedelta(minutes=1)
    unchanged = changed + timedelta(minutes=1)
    published, revised = _snapshot(initial, 0), _snapshot(changed, 10)
    sequence = [(initial, published), (changed, revised), (unchanged, revised)]
    calls, _ = await _run_notification_sequence(
        tmp_path,
        monkeypatch,
        sequence,
        kyiv_zone=kyiv_zone,
        time_zone=time_zone,
        reject=lambda recipient, text: recipient == 456 and "16:50–17:00" in text,
    )

    expected_rows: list[str] = []
    for snapshot in (published, revised):
        assert snapshot.tomorrow is not None
        expected_rows.extend(
            format_intervals(
                snapshot.tomorrow, source_zone=kyiv_zone, time_zone=time_zone
            ).splitlines()
        )
    title = translate("schedule.changed").splitlines()[0]
    for recipient in (123, 456):
        pages = [text for target, text in calls if target == recipient]
        assert len(pages) == 4
        assert [title in page for page in pages] == [False, False, True, False]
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
    title = translate("schedule.group_changed").splitlines()[0].format(group="3.1")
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
    assert translate("status.check_failed") in text
    today_text, tomorrow_text = text.split("🗓", 1)
    for day, section in (("today", today_text), ("tomorrow", tomorrow_text)):
        stale = followed_by_failure or day == invalid_day
        assert (translate("schedule.stale") in section) is stale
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
            time="13:00",
            kind=translate("schedule.label.restoration").lower(),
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
        before = translate(
            "schedule.before.compact" if kind == "outage" else "schedule.before"
        ).format(kind=translate("schedule.label." + kind), minutes="15")
        at = translate("schedule.at").format(
            icon="🔴" if kind == "outage" else "🟢",
            time="13:00",
            kind=translate("schedule.label." + kind).lower(),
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
    assert translate("status.check_failed") in text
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
    assert translate("status.check_failed") in overview
    if emergency:
        assert view.emergency
        assert overview.splitlines()[:2] == [
            translate("status.location").format(group="2.1"),
            translate("status.check_failed"),
        ]
        assert translate("status.emergency") not in overview
        assert translate("overview.emergency_stale") in overview
    else:
        assert translate("overview.next.outage").format(time="09:00") in overview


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
