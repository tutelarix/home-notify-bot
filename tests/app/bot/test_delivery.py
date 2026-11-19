import asyncio
from datetime import timedelta
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from telegram import Bot
from telegram.error import (
    BadRequest,
    ChatMigrated,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)
from telegram.request import HTTPXRequest, RequestData

from app.bot.delivery import DeliveryPolicy, DeliveryStatus, deliver, deliver_many
from app.utils.logging import configure_logging

_SAFE_RETRIES = DeliveryPolicy("Fictional notification", 12, retry_unconfirmed=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response_seconds", "advance_seconds", "status", "category"),
    [
        (8, 8, DeliveryStatus.CONFIRMED, None),
        (13, 12, DeliveryStatus.UNCONFIRMED, "request timeout"),
    ],
)
async def test_safe_retry_policy_waits_for_slow_response_within_attempt_budget(
    monkeypatch: pytest.MonkeyPatch,
    response_seconds: int,
    advance_seconds: int,
    status: DeliveryStatus,
    category: str | None,
) -> None:
    loop = asyncio.get_running_loop()
    monotonic = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: monotonic() + elapsed)
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)

    def advance_clock() -> None:
        nonlocal elapsed
        elapsed += advance_seconds

    async def send() -> None:
        response = loop.create_future()

        def finish() -> None:
            if not response.done():
                response.set_result(None)

        handle = loop.call_later(response_seconds, finish)
        loop.call_soon(advance_clock)
        try:
            await response
        finally:
            handle.cancel()

    # The test deadline falls before the simulated late response.
    watchdog_seconds = advance_seconds + 0.5
    try:
        async with asyncio.timeout(watchdog_seconds):
            result = await deliver(send, policy=_SAFE_RETRIES)
    except TimeoutError:
        pytest.fail(f"Delivery exceeded the expected {advance_seconds}-second limit.")
    assert result.status is status
    assert result.category == category
    assert result.attempts == 1
    wait.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected_wait"),
    [
        ("connect", 2),
        ("proxy", 2),
        ("rate_limit", 3),
        ("server_error", None),
        ("write_timeout", None),
    ],
)
async def test_safe_retry_policy_checks_where_telegram_send_failed(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    expected_wait: int | None,
) -> None:
    monkeypatch.setenv("PTB_TIMEDELTA", "1")
    calls = 0
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        assert request.url.path.endswith("/sendMessage")
        calls += 1
        if calls == 1:
            match failure:
                case "connect":
                    raise httpx.ConnectError("Fictional connection failure")
                case "proxy":
                    raise httpx.ProxyError("Fictional proxy tunnel failure")
                case "rate_limit":
                    return httpx.Response(
                        429,
                        json={
                            "ok": False,
                            "description": "Too Many Requests",
                            "parameters": {"retry_after": 3},
                        },
                    )
                case "server_error":
                    return httpx.Response(502, text="Bad Gateway")
                case "write_timeout":
                    raise httpx.WriteTimeout("Fictional write timeout")
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "message_id": 1,
                    "date": 1,
                    "chat": {"id": 123, "type": "private"},
                },
            },
        )

    async with HTTPXRequest(
        httpx_kwargs={"transport": httpx.MockTransport(respond)}
    ) as transport:
        bot = Bot("123456:FICTIONAL_TOKEN", request=transport)
        result = await deliver(
            partial(bot.send_message, 123, "Example"), policy=_SAFE_RETRIES
        )

    if expected_wait is None:
        assert result.status is DeliveryStatus.UNCONFIRMED
        assert result.attempts == calls == 1
        wait.assert_not_awaited()
    else:
        assert result.status is DeliveryStatus.CONFIRMED
        assert result.attempts == calls == 2
        wait.assert_awaited_once_with(expected_wait)


@pytest.mark.asyncio
async def test_success_without_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    send = AsyncMock()
    result = await deliver(send)
    assert result.status is DeliveryStatus.CONFIRMED
    assert result.attempts == send.await_count == 1
    wait.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 2, 3])
async def test_bounded_network_retries(
    monkeypatch: pytest.MonkeyPatch, failures: int
) -> None:
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    send = AsyncMock(side_effect=[NetworkError("fake")] * failures + [object()])
    result = await deliver(send)
    assert result.attempts == send.await_count == min(failures + 1, 3)
    assert result.status is (
        DeliveryStatus.UNCONFIRMED if failures == 3 else DeliveryStatus.CONFIRMED
    )
    assert wait.await_args_list == [call(value) for value in (2, 5)[: min(failures, 2)]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, category, status",
    [
        (BadRequest("fake"), "rejected", DeliveryStatus.REJECTED),
        (Forbidden("fake"), "rejected", DeliveryStatus.REJECTED),
        (InvalidToken("fake"), "rejected", DeliveryStatus.REJECTED),
        (ChatMigrated(789), "rejected", DeliveryStatus.REJECTED),
        (TelegramError("fake"), "telegram", DeliveryStatus.UNCONFIRMED),
        (ValueError("fake"), "unexpected", DeliveryStatus.UNCONFIRMED),
        (TimeoutError("fake"), "unexpected", DeliveryStatus.UNCONFIRMED),
    ],
)
async def test_terminal_failures(
    error: Exception,
    category: str,
    status: DeliveryStatus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    send = AsyncMock(side_effect=error)
    result = await deliver(send)
    assert result.status is status
    assert result.category == category
    assert result.attempts == send.await_count == 1
    wait.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [Forbidden("fake"), TelegramError("fake")])
async def test_timeout_then_terminal_failure_remains_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
    error: TelegramError,
) -> None:
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    send = AsyncMock(side_effect=[TimedOut(), error])
    result = await deliver(send)
    assert result.status is DeliveryStatus.UNCONFIRMED
    assert result.attempts == send.await_count == 2
    wait.assert_awaited_once_with(2)


@pytest.mark.asyncio
@pytest.mark.filterwarnings(
    "ignore:Deprecated since version v22.2:telegram.warnings.PTBDeprecationWarning"
)
@pytest.mark.parametrize("duration", [3, timedelta(seconds=3)])
async def test_retry_after_wait(
    duration: int | timedelta,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PTB_TIMEDELTA", "1" if isinstance(duration, timedelta) else "0")
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    send = AsyncMock(side_effect=[RetryAfter(duration), object()])
    result = await deliver(send)
    assert result.status is DeliveryStatus.CONFIRMED
    assert result.attempts == 2
    wait.assert_awaited_once_with(3)


@pytest.mark.asyncio
@pytest.mark.filterwarnings(
    "ignore:Deprecated since version v22.2:telegram.warnings.PTBDeprecationWarning"
)
async def test_excessive_retry_after_stops_without_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)
    send = AsyncMock(side_effect=RetryAfter(31))
    result = await deliver(send)
    assert result.status is DeliveryStatus.REJECTED
    assert result.attempts == 1
    wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_stalled_request_and_total_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    clock = Mock(return_value=loop.time())
    monkeypatch.setattr(loop, "time", clock)
    attempts = 0
    cleaned = 0

    async def send() -> None:
        nonlocal attempts, cleaned
        attempts += 1
        # Advance the event loop to its request timeout, without wall-clock sleep.
        loop.call_soon(lambda: setattr(clock, "return_value", clock.return_value + 5))
        try:
            await loop.create_future()
        finally:
            cleaned += 1

    async def wait(delay: float) -> None:
        # The first retry fits; the second backoff uses the remaining budget.
        clock.return_value += delay if attempts == 1 else 30

    monkeypatch.setattr(asyncio, "sleep", wait)
    result = await deliver(send)
    assert result.status is DeliveryStatus.UNCONFIRMED
    assert result.category == "deadline"
    assert result.attempts == attempts == cleaned == 2


@pytest.mark.asyncio
async def test_backoff_does_not_block_other_recipient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_sent = asyncio.Event()
    calls: list[int] = []

    async def send(recipient: int) -> None:
        calls.append(recipient)
        if recipient == 123 and calls.count(123) < 3:
            raise TimedOut()
        if recipient == 456:
            other_sent.set()

    async def wait(delay: float) -> None:
        await other_sent.wait()

    monkeypatch.setattr(asyncio, "sleep", wait)
    results = await deliver_many((123, 456), send)
    assert calls.count(123) == 3
    assert calls.count(456) == 1
    assert calls.index(456) < len(calls) - 1
    assert all(result.status is DeliveryStatus.CONFIRMED for result in results.values())


@pytest.mark.asyncio
async def test_broadcast_isolates_programming_failure() -> None:
    async def send(recipient: int) -> None:
        if recipient == 123:
            raise ValueError("fake")

    results = await deliver_many((123, 456), send)
    assert results[123].category == "unexpected"
    assert results[456].status is DeliveryStatus.CONFIRMED


@pytest.mark.asyncio
@pytest.mark.parametrize("during_backoff", [False, True])
async def test_broadcast_cancellation_cleans_up_all_work(
    during_backoff: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()
    active: set[int] = set()
    calls: list[int] = []
    loop = asyncio.get_running_loop()

    async def wait(delay: float) -> None:
        entered.set()
        await loop.create_future()

    async def send(recipient: int) -> None:
        calls.append(recipient)
        active.add(recipient)
        try:
            if during_backoff:
                raise TimedOut()
            entered.set()
            await loop.create_future()
        finally:
            active.remove(recipient)

    monkeypatch.setattr(asyncio, "sleep", wait)
    task = asyncio.create_task(deliver_many((123, 456), send))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == [123, 456]
    assert active == set()
    # A queued callback provides another event-loop turn after all cleanup.
    turn = loop.create_future()
    loop.call_soon(turn.set_result, None)
    await turn
    assert calls == [123, 456]


@pytest.mark.asyncio
async def test_delivery_logs_do_not_expose_payloads(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = configure_logging(tmp_path)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    secret = "FICTIONAL_SECRET_PAYLOAD"
    try:
        await deliver(AsyncMock(side_effect=TimedOut(secret)))
        await deliver(AsyncMock(side_effect=ValueError(secret)))
        await deliver(AsyncMock(side_effect=[TimedOut(secret), object()]))
        captured = capsys.readouterr()
        content = (tmp_path / "home-notify-bot.jsonl").read_text()
        assert secret not in captured.out + captured.err + content
        assert "attempts=3" in content
        assert "unexpected" in content
        assert "retry scheduled" in content
    finally:
        for handler in logger.handlers[:]:
            handler.close()
            logger.removeHandler(handler)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [None, _SAFE_RETRIES])
async def test_overall_timeout_cancels_request_after_server_wait(
    monkeypatch: pytest.MonkeyPatch,
    policy: DeliveryPolicy | None,
) -> None:
    monkeypatch.setenv("PTB_TIMEDELTA", "1")
    loop = asyncio.get_running_loop()
    clock = Mock(return_value=loop.time())
    monkeypatch.setattr(loop, "time", clock)
    attempts = 0
    cleaned = False

    async def send() -> None:
        nonlocal attempts, cleaned
        attempts += 1
        if attempts == 1:
            raise RetryAfter(timedelta(seconds=27))
        loop.call_soon(lambda: setattr(clock, "return_value", clock.return_value + 3))
        try:
            await loop.create_future()
        finally:
            cleaned = True

    async def wait(delay: float) -> None:
        assert delay == 27
        clock.return_value += delay

    monkeypatch.setattr(asyncio, "sleep", wait)
    result = (
        await deliver(send) if policy is None else await deliver(send, policy=policy)
    )
    assert result.status is DeliveryStatus.UNCONFIRMED
    assert result.category == "deadline"
    assert result.attempts == attempts == 2
    assert cleaned


@pytest.mark.asyncio
async def test_invalid_json_response_is_unconfirmed_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    wait = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", wait)

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: RequestData | None = None,
        **kwargs: object,
    ) -> tuple[int, bytes]:
        nonlocal calls
        assert url.endswith("/sendMessage")
        calls += 1
        return 200, b"not valid JSON"

    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    async with HTTPXRequest() as transport:
        bot = Bot(
            "123456:FICTIONAL_TOKEN", request=transport, get_updates_request=transport
        )
        result = await deliver(partial(bot.send_message, 123, "Fictional message"))

    assert result.status is DeliveryStatus.UNCONFIRMED
    assert result.category == "telegram"
    assert result.attempts == calls == 1
    wait.assert_not_awaited()
