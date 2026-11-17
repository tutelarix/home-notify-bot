import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.core.config import Config
from app.schedules.monitor import Monitor


@pytest.mark.asyncio
async def test_monitor_sends_emergency_offline_and_deduplicates_restart(
    tmp_path: Path,
) -> None:
    sent = asyncio.Event()
    acquired = asyncio.Event()
    calls: list[tuple[int, str]] = []
    today = datetime.now(ZoneInfo("Europe/Kyiv")).date()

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
            midnight = datetime.combine(
                today, datetime.min.time(), ZoneInfo("Europe/Kyiv")
            )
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

    config = Config(
        "123456:FICTIONAL", (123,), "Fictional Street", "7", tmp_path / "history.sqlite"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monitor = Monitor(config, send, client=client)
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
        assert not client.is_closed
        assert len(calls) == 1
        assert "екстрені" in calls[0][1]


@pytest.mark.asyncio
async def test_history_failure_preserves_event_loop_and_sends_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "history.sqlite"
    path.write_bytes(b"not a database")
    send = AsyncMock()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        monitor = Monitor(
            Config("123456:FICTIONAL", (123,), "Fictional Street", "7", path),
            send,
            client=client,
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
            Config(
                "123456:FICTIONAL_SECRET",
                (123,),
                "Fictional Street",
                "7",
                tmp_path / "history.sqlite",
            ),
            send,
            client=client,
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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed: bool,
) -> None:
    from unittest.mock import Mock

    now = datetime(2026, 11, 16, 12, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr("app.schedules.monitor.datetime", clock)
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

    config = Config(
        "123456:FICTIONAL",
        (123, 456),
        "Fictional Street",
        "7",
        tmp_path / "history.sqlite",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_respond)) as client:
        for revision in range(3):
            if revision and changed:
                hour = 10
            monitor = Monitor(config, _send, client=client)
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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    published: bool,
) -> None:
    from unittest.mock import Mock, PropertyMock

    from app.i18n.messages import translate
    from app.schedules.planner import Planner

    clock = Mock()
    clock.now.return_value = datetime(2026, 11, 16, 12, tzinfo=UTC)
    monkeypatch.setattr("app.schedules.monitor.datetime", clock)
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
            Config(
                "123456:FICTIONAL",
                (123, 456),
                "Fictional Street",
                "7",
                tmp_path / "history.sqlite",
            ),
            _send,
            client=client,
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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    normal_status: str,
) -> None:
    from unittest.mock import Mock, PropertyMock

    from app.i18n.messages import translate
    from app.schedules.planner import Planner
    from app.schedules.yasno import Snapshot, YasnoClient
    from app.schedules.yasno_models import DaySchedule, ScheduleStatus

    now = datetime(2026, 11, 16, 12, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr("app.schedules.monitor.datetime", clock)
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

    async def _fetch(address: object, *, now: datetime) -> Snapshot:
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
            Config(
                "123456:FICTIONAL",
                (123, 456),
                "Fictional Street",
                "7",
                tmp_path / "history.sqlite",
            ),
            _send,
            client=client,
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
            Config(
                "123456:FICTIONAL",
                (123, 456),
                "Fictional Street",
                "7",
                tmp_path / "history.sqlite",
            ),
            _send,
            client=client,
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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    from unittest.mock import Mock, PropertyMock

    from app.bot.delivery import DeliveryResult, DeliveryStatus
    from app.i18n.messages import translate
    from app.schedules.history import History
    from app.schedules.planner import Planner
    from app.schedules.yasno import Snapshot, YasnoClient
    from app.schedules.yasno_models import DaySchedule, ScheduleStatus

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
    monkeypatch.setattr("app.schedules.monitor.datetime", clock)
    monkeypatch.setattr(Planner, "next_refresh_seconds", PropertyMock(return_value=0))
    count = 0
    calls: list[tuple[int, str]] = []

    async def _fetch(address: object, *, now: datetime) -> Snapshot:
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
    config = Config("123456:FICTIONAL", (123, 456), "Fictional Street", "7", path)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        monitor = Monitor(config, _send, client=client)
        monitor.start()
        try:
            async with asyncio.timeout(10):
                while monitor.status.checked_at != initial + timedelta(minutes=3):
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
        finally:
            await monitor.stop()
        restarted = Monitor(config, _send, client=client)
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
) -> tuple[list[tuple[int, str]], object]:
    from unittest.mock import Mock, PropertyMock

    from app.schedules.planner import Planner
    from app.schedules.yasno import YasnoClient

    clock = Mock()
    clock.now.return_value = sequence[0][0]
    monkeypatch.setattr("app.schedules.monitor.datetime", clock)
    monkeypatch.setattr(Planner, "next_refresh_seconds", PropertyMock(return_value=0))
    count = 0
    calls: list[tuple[int, str]] = []

    async def _fetch(address: object, *, now: datetime) -> object:
        nonlocal count
        stamp, evidence = sequence[min(count, len(sequence) - 1)]
        count += 1
        clock.now.return_value = stamp
        return evidence

    async def _send(recipient: int, *, text: str, parse_mode: str) -> object:
        assert parse_mode == "HTML"
        calls.append((recipient, text))
        return object()

    monkeypatch.setattr(YasnoClient, "fetch", AsyncMock(side_effect=_fetch))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        monitor = Monitor(
            Config(
                "123456:FICTIONAL",
                (123, 456),
                "Fictional Street",
                "7",
                tmp_path / "history.sqlite",
            ),
            _send,
            client=client,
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
        finally:
            await monitor.stop()
    return calls, monitor.status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["current_restoration", "late_outage", "late_restoration"]
)
async def test_changed_summary_delivers_covered_event_exactly_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from zoneinfo import ZoneInfo

    from app.i18n.messages import translate
    from app.schedules.yasno import Snapshot
    from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

    initial = datetime(2026, 11, 16, 11, tzinfo=ZoneInfo("Europe/Kyiv"))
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
        calls, _ = await _run_notification_sequence(tmp_path, monkeypatch, sequence)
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
        calls, _ = await _run_notification_sequence(tmp_path, monkeypatch, sequence)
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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emergency: bool,
) -> None:
    from app.i18n.messages import translate
    from app.schedules.status import StatusSnapshot, format_status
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
        start = datetime(2026, 11, 17, hour, tzinfo=ZoneInfo("Europe/Kyiv"))
        tomorrow = DaySchedule(
            start.date(),
            ScheduleStatus.APPLIES,
            (Interval(start, start + timedelta(hours=2)),),
        )
        sequence.append(
            (stamp, Snapshot("2.1", stamp, stamp, None, tomorrow, ("today",)))
        )
    calls, view = await _run_notification_sequence(tmp_path, monkeypatch, sequence)
    assert isinstance(view, StatusSnapshot)
    assert view.failed and view.emergency is emergency
    assert view.successful_at == initial
    text = format_status(view, now=sequence[-1][0])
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
