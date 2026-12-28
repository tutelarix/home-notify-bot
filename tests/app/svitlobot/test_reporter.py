"""
Exercise the reporter with a controlled clock and transport.
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.svitlobot.client import PingResult, SvitloBotClient
from app.svitlobot.reporter import GridReporter


class Clock:
    elapsed = 0.0
    monotonic_offset = 0.0
    origin = datetime(2026, 12, 27, 14, tzinfo=UTC)

    def wall(self) -> datetime:
        return self.origin + timedelta(seconds=self.elapsed)

    def monotonic(self) -> float:
        return self.elapsed - self.monotonic_offset

    def start_with_elapsed_minute(self, reporter: GridReporter) -> None:
        self.elapsed -= 60
        reporter.start()
        self.elapsed += 60

    def observe(
        self, reporter: GridReporter, present: bool | None, *, outage: bool = False
    ) -> None:
        reporter.observe(
            present,
            self.wall(),
            self.wall() + timedelta(seconds=35),
            self.monotonic() + 35,
            outage,
        )


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.001)


@pytest.mark.asyncio
async def test_start_waits_for_both_the_first_minute_and_confirmed_grid() -> None:
    clock = Clock()
    calls: list[tuple[float, bool]] = []

    async def send(present: bool, can_send: Callable[[], bool]) -> PingResult:
        calls.append((clock.elapsed, present))
        return PingResult("success", 200)

    reporter = GridReporter(send, clock=clock.wall, monotonic=clock.monotonic)
    reporter.start()
    try:
        clock.observe(reporter, False)
        await asyncio.sleep(0)
        assert calls == []
        clock.elapsed = 30
        clock.observe(reporter, True)
        await asyncio.sleep(0)
        assert calls == []
        clock.elapsed = 60
        clock.observe(reporter, None)
        await asyncio.sleep(0)
        assert calls == []
        clock.elapsed = 65
        clock.observe(reporter, True)
        await _until(lambda: calls == [(65, True)])
    finally:
        await reporter.stop()


@pytest.mark.asyncio
async def test_a_return_of_grid_cancels_an_outage_waiting_for_its_slot() -> None:
    clock = Clock()
    calls: list[tuple[float, bool]] = []

    async def send(present: bool, can_send: Callable[[], bool]) -> PingResult:
        calls.append((clock.elapsed, present))
        return PingResult("success", 200)

    reporter = GridReporter(send, clock=clock.wall, monotonic=clock.monotonic)
    clock.start_with_elapsed_minute(reporter)
    try:
        clock.observe(reporter, True)
        await _until(lambda: calls == [(0, True)])
        clock.elapsed = 30
        clock.observe(reporter, False, outage=True)
        await asyncio.sleep(0)
        clock.elapsed = 55
        clock.observe(reporter, True)
        clock.elapsed = 60
        clock.observe(reporter, True)
        await _until(lambda: calls == [(0, True), (60, True)])
    finally:
        await reporter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("off_success", [False, True])
async def test_off_attempt_once_and_no_replay_after_stale_evidence(
    off_success: bool,
) -> None:
    clock = Clock()
    calls: list[tuple[float, bool]] = []
    outcomes: list[PingResult] = []

    async def send(present: bool, can_send: Callable[[], bool]) -> PingResult:
        calls.append((clock.elapsed, present))
        return (
            PingResult("success", 200)
            if not present and off_success
            else PingResult("timeout")
        )

    reporter = GridReporter(
        send,
        on_result=outcomes.append,
        clock=clock.wall,
        monotonic=clock.monotonic,
    )
    clock.start_with_elapsed_minute(reporter)
    try:
        clock.observe(reporter, True)
        await _until(lambda: len(calls) == 1)
        clock.elapsed = 30
        clock.observe(reporter, False, outage=True)
        clock.elapsed = 60
        clock.observe(reporter, False)
        await _until(lambda: len(calls) == 2)
        clock.elapsed = 150
        clock.observe(reporter, False)
        await asyncio.sleep(0.02)
        assert calls == [(0, True), (60, False)]
        expected = [PingResult("timeout")]
        if off_success:
            expected.append(PingResult("success", 200))
        assert outcomes == expected
    finally:
        await reporter.stop()


@pytest.mark.asyncio
async def test_presence_returns_after_outage_without_the_previous_refusal_delay() -> (
    None
):
    clock = Clock()
    calls = []

    async def send(present: bool, can_send: Callable[[], bool]) -> PingResult:
        calls.append((clock.elapsed, present))
        return (
            PingResult("refused", 403)
            if len(calls) == 1
            else PingResult("success", 200)
        )

    reporter = GridReporter(send, clock=clock.wall, monotonic=clock.monotonic)
    clock.start_with_elapsed_minute(reporter)
    try:
        clock.observe(reporter, True)
        await _until(lambda: len(calls) == 1)
        clock.elapsed = 30
        clock.observe(reporter, None)
        clock.elapsed = 60
        clock.observe(reporter, False, outage=True)
        await _until(lambda: len(calls) == 2)
        clock.elapsed = 90
        clock.observe(reporter, None)
        clock.elapsed = 120
        clock.observe(reporter, True)
        await _until(lambda: len(calls) == 3)
        assert calls == [(0, True), (60, False), (120, True)]
    finally:
        await reporter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second", "next_attempt"),
    [
        (PingResult("refused", 400), 600),
        (PingResult("queued", 202), 600),
        (PingResult("rate_limit", 429), 600),
        (PingResult("rate_limit", 429, retry_after=10), 600),
        (PingResult("rate_limit", 429, retry_after=360), 660),
        (PingResult("http", 503), 360),
    ],
)
async def test_presence_retries_follow_refusal_and_subsequent_response(
    second: PingResult,
    next_attempt: int,
) -> None:
    clock = Clock()
    calls: list[float] = []

    async def send(present: bool, can_send: Callable[[], bool]) -> PingResult:
        assert present
        calls.append(clock.elapsed)
        if len(calls) == 1:
            return PingResult("refused", 400)
        if len(calls) == 2:
            return second
        return PingResult("success", 200)

    reporter = GridReporter(send, clock=clock.wall, monotonic=clock.monotonic)
    clock.start_with_elapsed_minute(reporter)
    try:
        expected = [0, 300, next_attempt, next_attempt + 60]
        for at in range(0, expected[-1] + 1, 30):
            clock.elapsed = at
            clock.observe(reporter, True)
            if at in expected:
                async with asyncio.timeout(3):
                    while not calls or calls[-1] != at:
                        await asyncio.sleep(0.001)
            else:
                await asyncio.sleep(0.001)
        assert calls == expected
    finally:
        await reporter.stop()


@pytest.mark.asyncio
async def test_disputed_sample_pauses_pending_off_until_absence_agrees() -> None:
    clock = Clock()
    calls: list[tuple[float, bool]] = []

    async def send(present: bool, can_send: Callable[[], bool]) -> PingResult:
        calls.append((clock.elapsed, present))
        return (
            PingResult("rate_limit", 429, retry_after=120)
            if present
            else PingResult("success", 200)
        )

    reporter = GridReporter(send, clock=clock.wall, monotonic=clock.monotonic)
    clock.start_with_elapsed_minute(reporter)
    try:
        clock.observe(reporter, True)
        await _until(lambda: len(calls) == 1)
        clock.elapsed = 30
        clock.observe(reporter, None)
        clock.elapsed = 60
        clock.observe(reporter, False, outage=True)
        clock.elapsed = 90
        clock.observe(reporter, False)
        clock.elapsed = 120
        reporter.observe(
            None,
            clock.wall(),
            clock.wall() + timedelta(seconds=35),
            155,
            False,
            disputed=True,
        )
        await asyncio.sleep(0.02)
        assert calls == [(0, True)]
        clock.elapsed = 150
        clock.observe(reporter, False)
        await _until(lambda: len(calls) == 2)
        assert calls == [(0, True), (150, False)]
    finally:
        await reporter.stop()


@pytest.mark.asyncio
async def test_retry_after_also_delays_the_outage_command() -> None:
    clock = Clock()
    calls: list[tuple[float, bool]] = []

    async def send(present: bool, can_send: Callable[[], bool]) -> PingResult:
        calls.append((clock.elapsed, present))
        return (
            PingResult("rate_limit", 429, 90) if present else PingResult("success", 200)
        )

    reporter = GridReporter(send, clock=clock.wall, monotonic=clock.monotonic)
    clock.start_with_elapsed_minute(reporter)
    try:
        clock.observe(reporter, True)
        await _until(lambda: len(calls) == 1)
        clock.elapsed = 30
        clock.observe(reporter, None)
        clock.elapsed = 60
        clock.observe(reporter, False, outage=True)
        await asyncio.sleep(0.02)
        assert calls == [(0, True)]
        clock.elapsed = 90
        clock.observe(reporter, False)
        await _until(lambda: len(calls) == 2)
        assert calls == [(0, True), (90, False)]
    finally:
        await reporter.stop()


@pytest.mark.asyncio
async def test_success_from_an_already_sent_ping_survives_grid_loss() -> None:
    clock = Clock()
    sent = asyncio.Event()
    respond = asyncio.Event()
    seen: list[PingResult] = []

    async def send(present: bool, can_send: Callable[[], bool]) -> PingResult:
        sent.set()
        await respond.wait()
        return PingResult("success", 200)

    reporter = GridReporter(
        send,
        on_result=seen.append,
        clock=clock.wall,
        monotonic=clock.monotonic,
    )
    clock.start_with_elapsed_minute(reporter)
    try:
        clock.observe(reporter, True)
        await asyncio.wait_for(sent.wait(), 1)
        clock.observe(reporter, None)
        respond.set()
        await _until(lambda: bool(seen))
        assert seen == [PingResult("success", 200)]
    finally:
        await reporter.stop()


@pytest.mark.asyncio
async def test_stop_cancels_the_ping_and_restart_waits_a_fresh_minute() -> None:
    clock = Clock()
    sent = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow(present: bool, can_send: Callable[[], bool]) -> PingResult:
        sent.set()
        try:
            return await asyncio.Future[PingResult]()
        finally:
            cancelled.set()

    first = GridReporter(slow, clock=clock.wall, monotonic=clock.monotonic)
    clock.start_with_elapsed_minute(first)
    try:
        clock.observe(first, True)
        await asyncio.wait_for(sent.wait(), 1)
        clock.elapsed = 20
    finally:
        await first.stop()
    assert cancelled.is_set()

    calls = []

    async def send(present: bool, can_send: Callable[[], bool]) -> PingResult:
        calls.append(clock.elapsed)
        return PingResult("success", 200)

    second = GridReporter(send, clock=clock.wall, monotonic=clock.monotonic)
    second.start()
    try:
        clock.elapsed = 50
        clock.observe(second, True)
        await asyncio.sleep(0.02)
        assert not calls
        clock.elapsed = 79
        clock.observe(second, True)
        await asyncio.sleep(0)
        assert not calls
        clock.elapsed = 80
        clock.observe(second, True)
        await _until(lambda: bool(calls))
        assert calls == [80]
    finally:
        await second.stop()


@pytest.mark.asyncio
async def test_delayed_connection_rechecks_grid_before_sending_off() -> None:
    clock = Clock()
    wire = []
    connecting = asyncio.Event()
    connection_ready = asyncio.Event()

    async def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/channelPingOff":
            connecting.set()
            await connection_ready.wait()
        await request.extensions["trace"]("http11.send_request_headers.started", {})
        wire.append((clock.elapsed, request.url.path))
        return httpx.Response(200, text="OK")

    api = SvitloBotClient(
        "fictional-channel-key",
        "Home Notify Bot 0.0.1",
        transport=httpx.MockTransport(transport),
    )
    reporter = GridReporter(api.send, clock=clock.wall, monotonic=clock.monotonic)
    clock.start_with_elapsed_minute(reporter)
    try:
        clock.observe(reporter, True)
        await _until(lambda: len(wire) == 1)
        clock.elapsed = 30
        clock.observe(reporter, None)
        clock.elapsed = 60
        clock.observe(reporter, False, outage=True)
        await asyncio.wait_for(connecting.wait(), 1)
        clock.elapsed = 62
        clock.observe(reporter, None)
        connection_ready.set()
        clock.elapsed = 92
        clock.observe(reporter, True)
        await _until(lambda: len(wire) == 2)
        assert wire == [(0, "/channelPing"), (92, "/channelPing")]
    finally:
        await reporter.stop()


@pytest.mark.asyncio
async def test_long_observation_gap_does_not_replay_missed_pings() -> None:
    clock = Clock()
    calls = []

    async def send(present: bool, can_send: Callable[[], bool]) -> PingResult:
        assert present
        calls.append(clock.elapsed)
        return (
            PingResult("refused", 403)
            if len(calls) == 1
            else PingResult("success", 200)
        )

    reporter = GridReporter(
        send,
        clock=clock.wall,
        monotonic=clock.monotonic,
    )
    clock.start_with_elapsed_minute(reporter)
    try:
        clock.observe(reporter, True)
        await _until(lambda: len(calls) == 1)
        clock.elapsed = 600
        clock.observe(reporter, None)
        await asyncio.sleep(0)
        assert calls == [0]
        clock.elapsed = 630
        clock.observe(reporter, True)
        await _until(lambda: len(calls) == 2)
        assert calls == [0, 630]
    finally:
        await reporter.stop()


@pytest.mark.asyncio
async def test_slow_connection_rechecks_wall_clock_expiry() -> None:
    clock = Clock()
    connecting = asyncio.Event()
    resume = asyncio.Event()
    decisions: asyncio.Queue[tuple[bool, bool]] = asyncio.Queue()

    async def send(present: bool, can_send: Callable[[], bool]) -> PingResult:
        if not present:
            connecting.set()
            await resume.wait()
        allowed = can_send()
        decisions.put_nowait((present, allowed))
        return PingResult("success", 200) if allowed else PingResult("obsolete")

    reporter = GridReporter(
        send,
        clock=clock.wall,
        monotonic=clock.monotonic,
    )
    clock.start_with_elapsed_minute(reporter)
    try:
        clock.observe(reporter, True)
        assert await asyncio.wait_for(decisions.get(), 1) == (True, True)
        clock.elapsed = 30
        clock.observe(reporter, None)
        clock.elapsed = 60
        clock.observe(reporter, False, outage=True)
        await asyncio.wait_for(connecting.wait(), 1)
        clock.elapsed = 100
        clock.monotonic_offset = 25
        resume.set()
        assert await asyncio.wait_for(decisions.get(), 1) == (False, False)
        assert reporter.grid_state is None
        clock.observe(reporter, True)
        assert await asyncio.wait_for(decisions.get(), 1) == (True, True)
    finally:
        await reporter.stop()
