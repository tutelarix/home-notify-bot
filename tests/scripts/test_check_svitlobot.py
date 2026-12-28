"""
Check that the offline SvitloBot preview uses the application's day boundary.
"""

import asyncio
import logging
from collections.abc import Coroutine
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.bot.deye_monitor import InverterMonitor
from app.inverter.deye_client import DeyeClient
from app.inverter.deye_models import Reading, decode_reading
from app.svitlobot.reporter import GridReporter
from app.utils.logging import LOGGER_NAME
from scripts import check_svitlobot


@pytest.mark.parametrize(("zone", "expected_ping"), [("UTC", 120), (None, 90)])
def test_preview_uses_the_configured_local_day(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    zone: str | None,
    expected_ping: float,
) -> None:
    monkeypatch.setenv("DEYE_HOST", "inverter.example.invalid")
    monkeypatch.delenv("DEYE_PORT", raising=False)
    monkeypatch.delenv("DEYE_UNIT_ID", raising=False)
    if zone is None:
        monkeypatch.delenv("TIME_ZONE", raising=False)
    else:
        monkeypatch.setenv("TIME_ZONE", zone)
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    start = datetime(2026, 12, 27, 23, 58, 58, tzinfo=UTC)
    elapsed = 0
    first_ping: asyncio.Future[int]

    def clock() -> datetime:
        return start + timedelta(seconds=elapsed)

    async def read(_: DeyeClient) -> Reading:
        nonlocal elapsed
        if elapsed == 60:
            elapsed += 3
        registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
        registers[79] = 5000 if elapsed >= 60 else 0
        return decode_reading(registers, observed_at=clock())

    async def sleep(_: float) -> None:
        nonlocal elapsed
        await asyncio.sleep(0)
        if "Would send channelPing." in caplog.messages:
            first_ping.set_result(elapsed)
            await asyncio.Future[None]()
        elapsed = (elapsed // 30 + 1) * 30

    class SimulatedMonitor(InverterMonitor):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(
                *args, clock=clock, monotonic=lambda: elapsed, sleep=sleep, **kwargs
            )

    class SimulatedReporter(GridReporter):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, clock=clock, monotonic=lambda: elapsed, **kwargs)

    run = asyncio.run

    def run_until_ping(preview: Coroutine[Any, Any, None]) -> None:
        async def simulate() -> None:
            nonlocal first_ping
            first_ping = asyncio.get_running_loop().create_future()
            task = asyncio.create_task(preview)
            try:
                assert await asyncio.wait_for(first_ping, 1) == expected_ping
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        run(simulate())

    monkeypatch.setattr(DeyeClient, "read", read)
    monkeypatch.setattr(check_svitlobot, "InverterMonitor", SimulatedMonitor)
    monkeypatch.setattr(check_svitlobot, "GridReporter", SimulatedReporter)
    monkeypatch.setattr(check_svitlobot, "suppress_transport_logs", lambda: None)
    monkeypatch.setattr(asyncio, "run", run_until_ping)
    assert check_svitlobot.main() == 0
