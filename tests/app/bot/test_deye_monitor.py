import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.pdu import ExceptionResponse, ModbusPDU
from pymodbus.pdu.register_message import ReadHoldingRegistersResponse
from telegram.error import RetryAfter, TelegramError

from app.bot.delivery import DeliveryResult, deliver_many
from app.bot.deye_monitor import InverterMonitor
from app.core.config import DeyeConfig
from app.i18n.messages import translate
from app.inverter.deye_client import DeyeClient, DeyeReadError
from app.inverter.deye_consumption import Channel
from app.inverter.deye_history import GridPeriod
from app.inverter.deye_models import Reading, decode_reading

_NOW = datetime(2026, 11, 17, 10, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("gap", "outage_sample"),
    [
        (None, 3),
        ("read-failure", 4),
        ("midnight", 4),
        ("clock-adjustment", 5),
        ("clock-adjustment-during-failure", 4),
    ],
)
async def test_grid_reporting_uses_the_same_frequency_as_deye_notices(
    kyiv_zone: ZoneInfo,
    gap: str | None,
    outage_sample: int,
) -> None:
    elapsed = 0
    wall_adjustment = 0
    poll_finished: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)
    present, absent, invalid = (5000, 2300), (0, 52), (4400, 2300)
    samples = (
        present,
        present,
        absent,
        absent,
        absent,
        absent,
        present,
        present,
        invalid,
        invalid,
    )
    origin = (
        datetime(2026, 11, 17, 23, 58, 58, tzinfo=UTC) if gap == "midnight" else _NOW
    )

    def clock() -> datetime:
        return origin + timedelta(seconds=elapsed + wall_adjustment)

    async def read() -> Reading:
        nonlocal elapsed, wall_adjustment
        frequency, voltage = samples[elapsed // 30]
        if elapsed == 60:
            if gap == "read-failure":
                raise DeyeReadError("Fictional Deye outage.")
            if gap == "clock-adjustment-during-failure":
                wall_adjustment = 120
                raise DeyeReadError("Fictional Deye outage.")
            if gap == "midnight":
                elapsed += 3
        registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
        registers.update({79: frequency, 150: voltage})
        reading = decode_reading(registers, observed_at=clock())
        if gap == "clock-adjustment" and elapsed == 90:
            wall_adjustment = -2
        return reading

    async def sleep(seconds: float) -> None:
        poll_finished.put_nowait(seconds)
        await resume.acquire()

    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = read
    observe = Mock()
    send = AsyncMock()
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        time_zone=ZoneInfo("UTC") if gap == "midnight" else kyiv_zone,
        client=client,
        send=send,
        recipient_ids=(123,),
        sleep=sleep,
        clock=clock,
        monotonic=lambda: elapsed,
        on_grid=observe,
    )
    monitor.start()
    try:
        for elapsed in range(0, len(samples) * 30, 30):
            if elapsed:
                resume.release()
            await asyncio.wait_for(poll_finished.get(), 1)
        async with asyncio.timeout(1):
            while send.await_count < 2:
                await asyncio.sleep(0)
        assert [call.args[0] for call in observe.call_args_list] == [
            None,
            True,
            True if gap in ("read-failure", "midnight") else None,
            *(False if index >= outage_sample else None for index in range(3, 6)),
            None,
            True,
            None,
            None,
        ]
        assert [
            index for index, call in enumerate(observe.call_args_list) if call.args[4]
        ] == [outage_sample]
        unavailable, available = [call.kwargs["text"] for call in send.await_args_list]
        assert translate("inverter.grid_unavailable") in unavailable
        assert (translate("inverter.notice.time_unknown") in unavailable) is (
            gap is not None
        )
        assert translate("inverter.grid_available") in available
    finally:
        await monitor.stop()


@pytest.mark.asyncio
async def test_grid_observer_failure_does_not_stop_deye_polling(
    kyiv_zone: ZoneInfo,
) -> None:
    elapsed = 0
    poll_finished: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)

    def clock() -> datetime:
        return _NOW + timedelta(seconds=elapsed)

    async def read() -> Reading:
        if elapsed == 30:
            raise DeyeReadError("Fictional Deye outage.")
        registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
        registers[79] = 5000
        return decode_reading(registers, observed_at=clock())

    async def sleep(seconds: float) -> None:
        poll_finished.put_nowait(seconds)
        await resume.acquire()

    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = read
    observe = Mock(side_effect=RuntimeError("Fictional SvitloBot observer failure."))
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        time_zone=kyiv_zone,
        client=client,
        sleep=sleep,
        clock=clock,
        monotonic=lambda: elapsed,
        on_grid=observe,
    )
    monitor.start()
    try:
        for elapsed in (0, 30, 60):
            if elapsed:
                resume.release()
            assert await asyncio.wait_for(poll_finished.get(), 1) == 30
            assert monitor.status.failed is (elapsed == 30)
        assert client.read.await_count == 3
        assert observe.call_count == 3
    finally:
        await monitor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("channel", "register", "high"), [("grid", 169, 4600), ("battery", 190, 1100)]
)
@pytest.mark.parametrize(
    "outcome",
    [
        "rebound",
        "stale",
        "normal",
        "queued",
        "hysteresis",
        "reconnected",
        "reconfirmed",
        "short_confirmation",
    ],
)
async def test_normalization_rechecks_latest_reading_for_each_recipient(
    kyiv_zone: ZoneInfo,
    monkeypatch: pytest.MonkeyPatch,
    channel: Channel,
    register: int,
    high: int,
    outcome: str,
) -> None:
    elapsed = 0
    sleeps: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Event()
    waiting_for_retry = asyncio.Event()
    retry = asyncio.Event()
    warning_entered = asyncio.Event()
    release_warning = asyncio.Event()
    completed: asyncio.Queue[None] = asyncio.Queue()
    attempts: list[tuple[int, str]] = []
    title = translate(f"inverter.consumption.{channel}.normal")
    warning = translate(f"inverter.consumption.{channel}.high")
    recovery_outcomes = ("reconnected", "reconfirmed", "short_confirmation")

    def clock() -> datetime:
        return _NOW + timedelta(seconds=elapsed)

    async def read() -> Reading:
        nonlocal elapsed
        if elapsed == 180 and (outcome == "stale" or outcome in recovery_outcomes):
            raise DeyeReadError("fictional")
        if elapsed == 210 and outcome == "short_confirmation":
            elapsed += 4
        registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
        if elapsed <= 60 or (elapsed == 180 and outcome in ("rebound", "queued")):
            registers[register] = high
        elif elapsed == 180 and outcome == "hysteresis":
            registers[register] = 4400 if channel == "grid" else 950
        elif elapsed == 180 and outcome == "normal":
            registers[register] = 100
        return decode_reading(registers, observed_at=clock())

    async def sleep(delay: float) -> None:
        sleeps.put_nowait(delay)
        await resume.wait()
        resume.clear()

    async def retry_sleep(delay: float) -> None:
        assert delay == 1
        waiting_for_retry.set()
        await retry.wait()

    async def send(target: int, *, text: str, parse_mode: str) -> object:
        if outcome == "queued" and text.startswith(warning):
            warning_entered.set()
            await release_warning.wait()
        if text.startswith(title):
            attempts.append((target, text))
            if target == 456 and sum(item[0] == target for item in attempts) == 1:
                raise RetryAfter(1)
        return object()

    async def track_delivery(
        recipients: tuple[int, ...], operation: Callable[[int], Awaitable[object]]
    ) -> dict[int, DeliveryResult]:
        results = await deliver_many(recipients, operation)
        completed.put_nowait(None)
        return results

    monkeypatch.setattr("app.bot.delivery.asyncio.sleep", retry_sleep)
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    monkeypatch.setattr("app.bot.deye_monitor.deliver_many", track_delivery)
    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = read
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        client=client,
        send=send,
        recipient_ids=(123, 456),
        clock=clock,
        monotonic=lambda: elapsed,
        sleep=sleep,
        time_zone=kyiv_zone,
    )
    monitor.start()
    try:
        await asyncio.wait_for(sleeps.get(), 1)
        for elapsed in (30, 60, 90, 120, 150):
            resume.set()
            await asyncio.wait_for(sleeps.get(), 1)
        if outcome == "queued":
            await asyncio.wait_for(warning_entered.wait(), 1)
        else:
            await asyncio.wait_for(completed.get(), 1)  # Initial high alert.
            await asyncio.wait_for(waiting_for_retry.wait(), 1)
            assert sorted(target for target, _ in attempts) == [123, 456]
        elapsed = 180
        resume.set()
        await asyncio.wait_for(sleeps.get(), 1)
        if outcome in recovery_outcomes:
            recovery_polls = (210,) if outcome == "reconnected" else (210, 240, 270)
            for elapsed in recovery_polls:
                resume.set()
                await asyncio.wait_for(sleeps.get(), 1)
        if outcome == "short_confirmation":
            elapsed += 4
        if outcome == "queued":
            release_warning.set()
            await asyncio.wait_for(completed.get(), 1)
        retry.set()
        await asyncio.wait_for(completed.get(), 1)
        expected_targets = {
            "rebound": [123, 456],
            "stale": [123, 456],
            "normal": [123, 456, 456],
            "queued": [],
            "hysteresis": [123, 456],
            "reconnected": [123, 456],
            "reconfirmed": [123, 456, 456],
            "short_confirmation": [123, 456],
        }
        assert sorted(target for target, _ in attempts) == expected_targets[outcome]
        if outcome == "normal":
            key = (
                "inverter.consumption.import"
                if channel == "grid"
                else "inverter.discharge"
            )
            assert translate(key).format(power="0,10") in attempts[-1][1]
    finally:
        await monitor.stop()


@pytest.mark.asyncio
async def test_unattempted_normalization_survives_a_gap_until_reconfirmed(
    kyiv_zone: ZoneInfo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = 0
    sleeping = asyncio.Queue[float]()
    completed = asyncio.Queue[None]()
    resume = asyncio.Event()
    grid_started = asyncio.Event()
    release_grid = asyncio.Event()
    attempts: list[tuple[Channel, int]] = []

    def clock() -> datetime:
        return _NOW + timedelta(seconds=elapsed)

    async def read() -> Reading:
        if elapsed == 180:
            raise DeyeReadError("fictional")
        registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
        if elapsed <= 60:
            registers.update({169: 4600, 190: 1100})
        return decode_reading(registers, observed_at=clock())

    async def sleep(delay: float) -> None:
        sleeping.put_nowait(delay)
        await resume.wait()
        resume.clear()

    async def send(target: int, *, text: str, parse_mode: str) -> object:
        if text.startswith(translate("inverter.consumption.grid.normal")):
            attempts.append(("grid", target))
            if target == 456:
                grid_started.set()
                await release_grid.wait()
                raise TelegramError("fictional unconfirmed delivery")
        elif text.startswith(translate("inverter.consumption.battery.normal")):
            attempts.append(("battery", target))
        return object()

    async def track_delivery(
        recipients: tuple[int, ...], operation: Callable[[int], Awaitable[object]]
    ) -> dict[int, DeliveryResult]:
        result = await deliver_many(recipients, operation)
        completed.put_nowait(None)
        return result

    async def advance(stamp: int) -> None:
        nonlocal elapsed
        elapsed = stamp
        resume.set()
        await asyncio.wait_for(sleeping.get(), 1)

    monkeypatch.setattr("app.bot.deye_monitor.deliver_many", track_delivery)
    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = read
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        client=client,
        send=send,
        recipient_ids=(123, 456),
        clock=clock,
        monotonic=lambda: elapsed,
        sleep=sleep,
        time_zone=kyiv_zone,
    )
    expected = [("grid", 123), ("grid", 456)]
    monitor.start()
    try:
        await asyncio.wait_for(sleeping.get(), 1)
        for stamp in (30, 60):
            await advance(stamp)
        for _ in range(2):
            await asyncio.wait_for(completed.get(), 1)  # The two high alerts.
        for stamp in (90, 120, 150):
            await advance(stamp)
        await asyncio.wait_for(grid_started.wait(), 1)
        await advance(180)
        release_grid.set()
        for _ in range(2):
            await asyncio.wait_for(completed.get(), 1)
        for stamp in (210, 240):
            await advance(stamp)
        assert sorted(attempts) == expected

        await advance(270)
        await asyncio.wait_for(completed.get(), 1)
        await advance(300)
        assert sorted(attempts) == [("battery", 123), ("battery", 456), *expected]
    finally:
        await monitor.stop()


@pytest.mark.asyncio
async def test_polling_publishes_cached_values_and_retains_stale_evidence(
    kyiv_zone: ZoneInfo,
) -> None:
    elapsed = [0.0]
    sleeps: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Event()

    async def sleep(delay: float) -> None:
        sleeps.put_nowait(delay)
        await resume.wait()
        resume.clear()

    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    registers[184] = 85
    reading = decode_reading(registers, observed_at=_NOW)
    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = [
        reading,
        DeyeReadError("fictional"),
        replace(reading, observed_at=_NOW + timedelta(seconds=65)),
    ]
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        client=client,
        clock=lambda: _NOW + timedelta(seconds=elapsed[0]),
        monotonic=lambda: elapsed[0],
        sleep=sleep,
        time_zone=kyiv_zone,
    )
    assert monitor.status.reading is None
    monitor.start()
    monitor.start()
    try:
        assert await asyncio.wait_for(sleeps.get(), 1) == 30
        original = monitor.status
        assert original.reading == reading and not original.stale
        assert client.read.await_count == 1
        elapsed[0] = 35
        assert monitor.status.stale
        assert original.stale is False
        resume.set()
        await asyncio.wait_for(sleeps.get(), 1)
        assert monitor.status.failed and monitor.status.stale
        assert monitor.status.reading == reading
        elapsed[0] = 65
        resume.set()
        await asyncio.wait_for(sleeps.get(), 1)
        assert not monitor.status.failed and not monitor.status.stale
    finally:
        await monitor.stop()
    await monitor.stop()
    client.close.assert_awaited_once()
    monitor.start()
    assert monitor.status.reading is None
    await monitor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["late", "malformed", "suspend", "clock_rollback"])
async def test_late_or_malformed_read_is_not_published_as_fresh(
    kyiv_zone: ZoneInfo,
    case: str,
) -> None:
    elapsed = [0.0]
    wall = [_NOW]
    slept = asyncio.Event()

    async def read() -> object:
        if case == "malformed":
            return object()
        if case == "late":
            elapsed[0] = 6
        elif case == "suspend":
            elapsed[0] = 1
            wall[0] += timedelta(hours=2)
        else:
            wall[0] -= timedelta(hours=2)
        return decode_reading(
            dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0),
            observed_at=wall[0],
        )

    async def sleep(delay: float) -> None:
        slept.set()
        await asyncio.Event().wait()

    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = read
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        client=client,
        clock=lambda: wall[0],
        monotonic=lambda: elapsed[0],
        sleep=sleep,
        time_zone=kyiv_zone,
    )
    monitor.start()
    try:
        await asyncio.wait_for(slept.wait(), 1)
        assert monitor.status.failed
        assert monitor.status.reading is None
    finally:
        await monitor.stop()


@pytest.mark.asyncio
async def test_stop_cancels_pending_read_and_closes_client(kyiv_zone: ZoneInfo) -> None:
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def read() -> object:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return object()

    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = read
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"), client=client, time_zone=kyiv_zone
    )
    monitor.start()
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.wait_for(monitor.stop(), 1)
    assert cancelled.is_set()
    client.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wall_seconds", "elapsed_seconds", "stale"),
    [
        (34, 2, False),
        (35, 2, True),
        (2, 35, True),
        (7200, 2, True),
        (-7200, 35, True),
        (-7200, 2, True),
    ],
)
async def test_freshness_accounts_for_suspend_and_wall_clock_changes(
    kyiv_zone: ZoneInfo,
    wall_seconds: int,
    elapsed_seconds: int,
    stale: bool,
) -> None:
    wall = [_NOW]
    elapsed = [0.0]
    resume = asyncio.Event()
    checked: asyncio.Queue[float] = asyncio.Queue()

    async def read() -> Reading:
        return decode_reading(
            dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0),
            observed_at=wall[0],
        )

    async def sleep(delay: float) -> None:
        checked.put_nowait(delay)
        await resume.wait()
        resume.clear()

    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = read
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        client=client,
        clock=lambda: wall[0],
        monotonic=lambda: elapsed[0],
        sleep=sleep,
        time_zone=kyiv_zone,
    )
    monitor.start()
    try:
        next_poll = await asyncio.wait_for(checked.get(), 1)
        original = monitor.status
        assert original.stale is False
        wall[0] += timedelta(seconds=wall_seconds)
        elapsed[0] += elapsed_seconds
        assert monitor.status.stale is stale
        assert monitor.status.reading == original.reading
        assert original.stale is False
        client.read.assert_awaited_once()
        remaining = max(0, next_poll - elapsed[0])
        wall[0] += timedelta(seconds=remaining)
        elapsed[0] += remaining
        resume.set()
        await asyncio.wait_for(checked.get(), 1)
        assert monitor.status.stale is False
        assert monitor.status.reading is not None
        assert monitor.status.reading.observed_at == wall[0]
    finally:
        await monitor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("physical", [False, True], ids=["frequency", "physical"])
@pytest.mark.parametrize(
    "start,adjustment",
    [
        pytest.param(datetime(2026, 11, 17, tzinfo=UTC), -3600, id="rollback"),
        pytest.param(datetime(2026, 11, 17, tzinfo=UTC), -45, id="overlap"),
        pytest.param(datetime(2026, 11, 17, tzinfo=UTC), -10, id="short-rollback"),
        pytest.param(datetime(2026, 11, 17, tzinfo=UTC), 3600, id="jump-forward"),
        pytest.param(datetime(2026, 3, 29, 0, 58, 30, tzinfo=UTC), 0, id="spring"),
        pytest.param(datetime(2026, 10, 25, 0, 58, 30, tzinfo=UTC), 0, id="autumn"),
    ],
)
async def test_grid_coverage_distinguishes_clock_jumps_from_dst(
    kyiv_zone: ZoneInfo, start: datetime, adjustment: int, physical: bool
) -> None:
    elapsed = 0
    sleeps: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Event()

    def clock() -> datetime:
        offset = adjustment if elapsed >= 90 else 0
        return (start + timedelta(seconds=elapsed + offset)).astimezone(kyiv_zone)

    async def read() -> Reading:
        registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
        registers[194] = int(adjustment == 0 or elapsed < 90)
        registers[79] = 5000 * registers[194]
        return decode_reading(registers, observed_at=clock())

    async def sleep(delay: float) -> None:
        sleeps.put_nowait(delay)
        await resume.wait()
        resume.clear()

    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = read
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        client=client,
        grid_presence=(lambda reading: reading.grid_relay_connected)
        if physical
        else None,
        clock=clock,
        monotonic=lambda: elapsed,
        sleep=sleep,
        time_zone=kyiv_zone,
    )
    monitor.start()
    try:
        assert await asyncio.wait_for(sleeps.get(), 1) == 30
        for elapsed in (30, 60, 90, 120):
            resume.set()
            assert await asyncio.wait_for(sleeps.get(), 1) == 30
            if elapsed == 90 and adjustment:
                assert monitor.status.grid_present is None
        end = clock().astimezone(UTC)
        if adjustment == 0:
            assert start.astimezone(kyiv_zone).utcoffset() != clock().utcoffset()
            assert end - start == timedelta(minutes=2)
            assert monitor.statistics().periods == (GridPeriod(start, end, True),)
        else:
            resumed = end - timedelta(seconds=30)
            baseline_end = start + timedelta(seconds=60)
            expected = []
            if resumed > start:
                expected.append(GridPeriod(start, min(resumed, baseline_end), True))
            if resumed > baseline_end:
                expected.append(GridPeriod(baseline_end, resumed, None))
            expected.append(GridPeriod(resumed, end, False))
            assert monitor.status.grid_present is (False if physical else None)
            assert monitor.statistics().periods == tuple(expected)
    finally:
        await monitor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("verified_signal", [False, True])
async def test_availability_notices_use_independent_delivery_cycles(
    kyiv_zone: ZoneInfo,
    verified_signal: bool,
) -> None:
    from telegram.error import TelegramError

    elapsed = 0
    fail = False
    relay = True
    sleeping: asyncio.Queue[None] = asyncio.Queue()
    resume = asyncio.Event()
    sent: asyncio.Queue[tuple[int, str]] = asyncio.Queue()

    def clock() -> datetime:
        return _NOW + timedelta(seconds=elapsed)

    async def read() -> Reading:
        if fail:
            raise DeyeReadError("fictional")
        registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
        registers[194] = int(relay)
        return decode_reading(registers, observed_at=clock())

    async def sleep(delay: float) -> None:
        sleeping.put_nowait(None)
        await resume.wait()
        resume.clear()

    async def send(target: int, *, text: str, parse_mode: str) -> object:
        assert parse_mode == "HTML"
        sent.put_nowait((target, text))
        if target == 456:
            raise TelegramError("unconfirmed")
        return object()

    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = read
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        client=client,
        send=send,
        recipient_ids=(123, 456),
        grid_presence=(lambda reading: reading.grid_relay_connected)
        if verified_signal
        else None,
        clock=clock,
        monotonic=lambda: elapsed,
        sleep=sleep,
        time_zone=kyiv_zone,
    )

    async def advance(seconds: int) -> None:
        nonlocal elapsed
        elapsed = seconds
        resume.set()
        await asyncio.wait_for(sleeping.get(), 1)

    async def assert_broadcast(expected: str) -> None:
        stamp = clock().astimezone(kyiv_zone).strftime("%d.%m.%Y о %H:%M")
        expected += "\n" + translate("inverter.notice.observed").format(time=stamp)
        assert {await asyncio.wait_for(sent.get(), 1) for _ in range(2)} == {
            (123, expected),
            (456, expected),
        }

    monitor.start()
    try:
        await asyncio.wait_for(sleeping.get(), 1)
        await advance(30)
        assert monitor.status.grid_present is (True if verified_signal else None)
        fail = True
        for seconds in (60, 90, 120, 150):
            await advance(seconds)
        assert sent.empty()
        assert monitor.status.grid_present is None
        await advance(180)
        await assert_broadcast(translate("inverter.notice.unavailable"))
        await advance(3779)
        assert sent.empty()
        await advance(3780)
        await assert_broadcast(translate("inverter.notice.unavailable"))

        fail, relay = False, False
        await advance(3810)
        assert sent.empty() and monitor.status.grid_present is None
        await advance(3840)
        expected = translate("inverter.notice.recovered")
        grid_line = (
            f"⚡ <b>{translate('inverter.grid_unavailable')}</b>"
            if verified_signal
            else translate("inverter.grid_unknown")
        )
        expected += (
            f"\n{grid_line}\n🏠 <b>{translate('inverter.apartment.disconnected')}</b>"
        )
        expected += "\n" + translate("inverter.notice.time_unknown")
        await assert_broadcast(expected)
        assert monitor.status.grid_present is (False if verified_signal else None)
        await advance(3870)
        assert sent.empty()
        assert any(period.present is None for period in monitor.periods)
    finally:
        await monitor.stop()
    client.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_failure_seconds", [5, 0])
async def test_unavailable_deadline_is_checked_even_before_a_successful_poll(
    kyiv_zone: ZoneInfo,
    first_failure_seconds: int,
) -> None:
    elapsed = 0
    sleeps: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Event()
    sent: asyncio.Queue[str] = asyncio.Queue()
    reads: list[int] = []

    def clock() -> datetime:
        return _NOW + timedelta(seconds=elapsed)

    async def read() -> Reading:
        nonlocal elapsed
        reads.append(elapsed)
        if elapsed == 0 and first_failure_seconds:
            elapsed += first_failure_seconds
            raise TimeoutError
        if 30 <= elapsed <= 120:
            raise DeyeReadError("fictional")
        registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
        return decode_reading(registers, observed_at=clock())

    async def sleep(delay: float) -> None:
        sleeps.put_nowait(delay)
        await resume.wait()
        resume.clear()

    async def send(target: int, *, text: str, parse_mode: str) -> object:
        sent.put_nowait(text)
        return object()

    async def advance(seconds: int) -> float:
        nonlocal elapsed
        elapsed = seconds
        resume.set()
        return await asyncio.wait_for(sleeps.get(), 1)

    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = read
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        client=client,
        send=send,
        recipient_ids=(123,),
        clock=clock,
        monotonic=lambda: elapsed,
        sleep=sleep,
        time_zone=kyiv_zone,
    )
    monitor.start()
    try:
        await asyncio.wait_for(sleeps.get(), 1)
        for poll_at in (30, 60, 90):
            await advance(poll_at)
        delay = await advance(120)
        assert sent.empty()
        if first_failure_seconds:
            assert delay == first_failure_seconds
            assert await advance(120 + first_failure_seconds) == (
                30 - first_failure_seconds
            )
            assert reads == [0, 30, 60, 90, 120]
            stamp = clock().astimezone(kyiv_zone).strftime("%d.%m.%Y о %H:%M")
            assert await asyncio.wait_for(sent.get(), 1) == (
                translate("inverter.notice.unavailable")
                + "\n"
                + translate("inverter.notice.observed").format(time=stamp)
            )
        await advance(150)
        assert not monitor.status.failed
        if not first_failure_seconds:
            stamp = clock().astimezone(kyiv_zone).strftime("%d.%m.%Y о %H:%M")
            assert await asyncio.wait_for(sent.get(), 1) == (
                translate("inverter.notice.unavailable")
                + "\n"
                + translate("inverter.notice.observed").format(time=stamp)
            )
        await advance(180)
        stamp = clock().astimezone(kyiv_zone).strftime("%d.%m.%Y о %H:%M")
        assert await asyncio.wait_for(sent.get(), 1) == (
            translate("inverter.notice.recovered")
            + "\n"
            + translate("inverter.notice.observed").format(time=stamp)
        )
        assert reads == [0, 30, 60, 90, 120, 150, 180]
        assert sent.empty()
    finally:
        await monitor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["success", "failure", "crosses_midnight", "suspend", "soc_clock_step"]
)
@pytest.mark.parametrize("zone_name", [None, "America/Toronto"])
async def test_monitor_serializes_daily_snapshot_and_keeps_date_local(
    kyiv_zone: ZoneInfo,
    outcome: str,
    zone_name: str | None,
) -> None:
    time_zone = kyiv_zone if zone_name is None else ZoneInfo(zone_name)
    wall = datetime(2026, 11, 17, 23, 58, 45, tzinfo=time_zone)
    elapsed = 0
    sleeps: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Event()
    sample_count = 0

    async def read() -> Reading:
        nonlocal sample_count, wall, elapsed
        sample_count += 1
        if sample_count == 2:
            if outcome == "failure":
                raise DeyeReadError("fictional")
            if outcome == "crosses_midnight":
                wall += timedelta(seconds=2)
                elapsed += 2
        registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
        registers[84] = 100 if sample_count == 1 else 110 if wall.day == 17 else 0
        reading = decode_reading(registers, observed_at=wall)
        if sample_count == 2 and outcome == "soc_clock_step":
            wall += timedelta(seconds=6)
        return reading

    async def sleep(delay: float) -> None:
        sleeps.put_nowait(delay)
        await resume.wait()
        resume.clear()

    async def advance(seconds: int) -> float:
        nonlocal elapsed, wall
        wall += timedelta(seconds=seconds)
        elapsed += seconds
        resume.set()
        return await asyncio.wait_for(sleeps.get(), 1)

    client = AsyncMock(spec=DeyeClient)
    client.read.side_effect = read
    monitor = InverterMonitor(
        DeyeConfig("inverter.example.invalid"),
        client=client,
        clock=lambda: wall,
        monotonic=lambda: elapsed,
        sleep=sleep,
        time_zone=time_zone,
    )
    monitor.start()
    try:
        assert await asyncio.wait_for(sleeps.get(), 1) == 15
        jump = {
            "success": 15,
            "failure": 15,
            "crosses_midnight": 74,
            "suspend": 90,
            "soc_clock_step": 15,
        }
        assert await advance(jump[outcome]) > 0
        if wall.day == 17:
            assert await advance(75) > 0
        yesterday = monitor.statistics(yesterday=True)
        assert yesterday.reading is not None
        has_final_snapshot = outcome in ("success", "soc_clock_step")
        expected = 11 if has_final_snapshot else 10
        assert yesterday.reading.energy.load_kwh == expected
        assert yesterday.incomplete is (not has_final_snapshot)
        if outcome == "crosses_midnight":
            assert monitor.statistics().reading is None
            assert monitor.status.failed
    finally:
        await monitor.stop()
    monitor.start()
    try:
        assert monitor.statistics(yesterday=True).reading is None
    finally:
        await monitor.stop()


@pytest.mark.asyncio
async def test_monitor_accepts_client_with_a_different_monotonic_origin(
    kyiv_zone: ZoneInfo,
) -> None:
    elapsed = 0
    sleeps: asyncio.Queue[float] = asyncio.Queue()
    resume = asyncio.Semaphore(0)
    notified = asyncio.Event()

    def clock() -> datetime:
        return _NOW + timedelta(seconds=elapsed)

    async def sleep(delay: float) -> None:
        sleeps.put_nowait(delay)
        await resume.acquire()

    async def send(target: int, *, text: str, parse_mode: str) -> object:
        if text.startswith(translate("inverter.consumption.grid.high")):
            notified.set()
        return object()

    async def read(
        address: int, *, count: int, device_id: int
    ) -> ReadHoldingRegistersResponse:
        registers = [0] * count
        if address == 169:
            registers[0] = 4600
        return ReadHoldingRegistersResponse(
            dev_id=device_id, transaction_id=1, registers=registers
        )

    transport = Mock(spec=AsyncModbusTcpClient, connected=True)
    transport.read_holding_registers = read
    config = DeyeConfig("inverter.example.invalid")
    client = DeyeClient(
        config.host,
        port=config.port,
        unit_id=config.unit_id,
        client=transport,
        clock=clock,
        monotonic=lambda: elapsed - 1000,
    )
    monitor = InverterMonitor(
        config,
        time_zone=kyiv_zone,
        client=client,
        send=send,
        recipient_ids=(123,),
        clock=clock,
        monotonic=lambda: elapsed,
        sleep=sleep,
    )
    monitor.start()
    try:
        assert await asyncio.wait_for(sleeps.get(), 1) == 30
        assert not monitor.status.stale
        for elapsed in (30, 60):
            resume.release()
            assert await asyncio.wait_for(sleeps.get(), 1) == 30
        await asyncio.wait_for(notified.wait(), 1)
    finally:
        await monitor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("soc_outcome", ["suspend", "short_delay", "unavailable"])
async def test_charge_notice_requires_fresh_power_after_soc_read(
    kyiv_zone: ZoneInfo, soc_outcome: str
) -> None:
    elapsed = 0.0
    clock_offset = 0
    charge_watts = 250
    sleeps: asyncio.Queue[float] = asyncio.Queue()
    resume_poll = asyncio.Semaphore(0)
    soc_started = asyncio.Event()
    resume_soc = asyncio.Event()
    sent: asyncio.Queue[str] = asyncio.Queue()

    def clock() -> datetime:
        return _NOW + timedelta(seconds=elapsed + clock_offset)

    async def sleep(delay: float) -> None:
        sleeps.put_nowait(delay)
        await resume_poll.acquire()

    async def send(target: int, *, text: str, parse_mode: str) -> object:
        sent.put_nowait(text)
        return object()

    async def read(address: int, *, count: int, device_id: int) -> ModbusPDU:
        nonlocal elapsed
        if address == 10047 and elapsed == 120:
            if soc_outcome == "suspend":
                soc_started.set()
                await resume_soc.wait()
            elif soc_outcome == "short_delay":
                elapsed += 0.25
            else:
                return ExceptionResponse(3, 2)
        values = {79: 5000, 190: -charge_watts % 65536, 194: 1, 10047: 956, 10085: 965}
        return ReadHoldingRegistersResponse(
            dev_id=device_id,
            transaction_id=1,
            registers=[
                values.get(register, 0) for register in range(address, address + count)
            ],
        )

    async def poll(at: float, watts: int) -> None:
        nonlocal elapsed, charge_watts
        elapsed, charge_watts = at, watts
        resume_poll.release()
        await asyncio.wait_for(sleeps.get(), 1)

    transport = Mock(spec=AsyncModbusTcpClient, connected=True)
    transport.read_holding_registers = read
    config = DeyeConfig("inverter.example.invalid")
    client = DeyeClient(
        config.host,
        port=config.port,
        unit_id=config.unit_id,
        client=transport,
        clock=clock,
        monotonic=lambda: elapsed,
    )
    monitor = InverterMonitor(
        config,
        client=client,
        clock=clock,
        monotonic=lambda: elapsed,
        sleep=sleep,
        send=send,
        recipient_ids=(123,),
        time_zone=kyiv_zone,
    )
    monitor.start()
    try:
        await asyncio.wait_for(sleeps.get(), 1)
        for at, watts in ((30, 250), (60, 20), (90, 20)):
            await poll(at, watts)
        if soc_outcome == "suspend":
            elapsed = 120
            resume_poll.release()
            await asyncio.wait_for(soc_started.wait(), 1)
            # The wall clock includes sleep even when the monotonic clock does not.
            clock_offset = 600
            resume_soc.set()
            await asyncio.wait_for(sleeps.get(), 1)
            assert monitor.status.stale
            for at in (150, 180, 210):
                await poll(at, 20)
            assert sent.empty()
            for at, watts in ((240, 250), (270, 250), (300, 20), (330, 20), (360, 20)):
                await poll(at, watts)
        else:
            await poll(120, 20)
            assert not monitor.status.stale

        message = await asyncio.wait_for(sent.get(), 1)
        assert message.startswith(translate("inverter.charge_complete.title"))
        if soc_outcome == "unavailable":
            assert translate("inverter.charge_complete.soc_unavailable") in message
            assert "96,5%" in message
        await poll(390 if soc_outcome == "suspend" else 150, 20)
        assert sent.empty()
    finally:
        await monitor.stop()
