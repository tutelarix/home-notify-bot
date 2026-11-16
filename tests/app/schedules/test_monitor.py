import asyncio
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

    async def send(recipient: int, *, text: str) -> object:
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
