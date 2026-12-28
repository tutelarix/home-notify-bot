"""
Check private service notices with a controlled clock and Telegram transport.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from telegram.constants import ParseMode
from telegram.error import Forbidden, TimedOut

from app.bot.svitlobot_notices import SvitloBotNotices
from app.i18n.messages import translate
from app.svitlobot.client import PingResult


@pytest.mark.asyncio
async def test_health_warning_reminder_and_confirmed_recipient_recovery() -> None:
    origin = datetime(2026, 12, 27, 12, 30, tzinfo=UTC)
    elapsed = 0.0
    grid = True
    requests: asyncio.Queue[tuple[int, str, ParseMode]] = asyncio.Queue()

    async def send(*, chat_id: int, text: str, parse_mode: ParseMode) -> object:
        requests.put_nowait((chat_id, text, parse_mode))
        if chat_id == 456:
            raise Forbidden("The fictional recipient rejected the message.")
        return object()

    notices = SvitloBotNotices(
        (123, 456),
        send,
        time_zone=ZoneInfo("Europe/Kyiv"),
        grid_available=lambda: grid,
        clock=lambda: origin + timedelta(seconds=elapsed),
        monotonic=lambda: elapsed,
    )
    notices.start()
    try:
        notices.observe_result(PingResult("refused", 403))
        elapsed = 270
        notices.observe_grid(True)
        await asyncio.sleep(0)
        assert requests.empty()
        elapsed = 300
        notices.observe_grid(True)
        warning = {
            await asyncio.wait_for(requests.get(), 1),
            await asyncio.wait_for(requests.get(), 1),
        }
        expected = (
            "⚠️ <b>СвітлоБот недоступний</b>\nНе вдається передати стан електромережі."
            "\nЗафіксовано: 27.12.2026 о 14:35"
        )
        assert warning == {
            (123, expected, ParseMode.HTML),
            (456, expected, ParseMode.HTML),
        }

        elapsed = 3900
        notices.observe_grid(True)
        reminder = {
            await asyncio.wait_for(requests.get(), 1),
            await asyncio.wait_for(requests.get(), 1),
        }
        expected = (
            translate("svitlobot.notice.unavailable")
            + "\n"
            + translate("svitlobot.notice.observed").format(time="27.12.2026 о 15:35")
        )
        assert reminder == {
            (123, expected, ParseMode.HTML),
            (456, expected, ParseMode.HTML),
        }

        elapsed = 3950
        grid = False
        notices.observe_grid(False)
        elapsed = 7500
        notices.observe_grid(False)
        await asyncio.sleep(0)
        assert requests.empty()
        elapsed = 7560
        grid = True
        notices.observe_grid(True)
        notices.observe_result(PingResult("queued", 202))
        await asyncio.sleep(0)
        assert requests.empty()
        elapsed = 7680
        notices.observe_result(PingResult("success", 200))
        assert await asyncio.wait_for(requests.get(), 1) == (
            123,
            "✅ <b>СвітлоБот знову доступний</b>\nЗафіксовано: 27.12.2026 о 16:38",
            ParseMode.HTML,
        )
        await asyncio.sleep(0)
        assert requests.empty()
    finally:
        await notices.stop()


@pytest.mark.asyncio
async def test_short_failure_and_lost_grid_do_not_produce_notices() -> None:
    elapsed = 0.0
    grid = True
    messages: list[object] = []

    async def send(**payload: object) -> object:
        messages.append(payload)
        return object()

    notices = SvitloBotNotices(
        (123,),
        send,
        time_zone=ZoneInfo("UTC"),
        grid_available=lambda: grid,
        monotonic=lambda: elapsed,
    )
    notices.start()
    try:
        notices.observe_result(PingResult("timeout"))
        elapsed = 180
        notices.observe_result(PingResult("success", 200))
        elapsed = 240
        notices.observe_result(PingResult("http", 500))
        elapsed = 300
        grid = False
        notices.observe_grid(False)
        elapsed = 540
        grid = True
        notices.observe_grid(True)
        for _ in range(3):
            await asyncio.sleep(0)
        assert messages == []
    finally:
        await notices.stop()


@pytest.mark.asyncio
async def test_does_not_duplicate_a_recovery_that_telegram_may_have_accepted() -> None:
    elapsed = 0.0
    requests: asyncio.Queue[str] = asyncio.Queue()
    recovery = translate("svitlobot.notice.recovered")

    async def send(*, chat_id: int, text: str, parse_mode: ParseMode) -> object:
        requests.put_nowait(text)
        if text.startswith(recovery):
            raise TimedOut("Response lost after Telegram accepted the message.")
        return object()

    notices = SvitloBotNotices(
        (123,),
        send,
        time_zone=ZoneInfo("UTC"),
        grid_available=lambda: True,
        monotonic=lambda: elapsed,
    )
    notices.start()
    try:
        notices.observe_result(PingResult("timeout"))
        elapsed = 300
        notices.observe_grid(True)
        warning = await asyncio.wait_for(requests.get(), 1)
        assert warning.startswith(translate("svitlobot.notice.unavailable"))
        notices.observe_result(PingResult("success", 200))
        assert (await asyncio.wait_for(requests.get(), 1)).startswith(recovery)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(requests.get(), 2.5)
    finally:
        await notices.stop()


@pytest.mark.asyncio
async def test_grid_gap_keeps_warning_cooldown_after_ambiguous_delivery() -> None:
    elapsed = 0.0
    messages: asyncio.Queue[str] = asyncio.Queue()

    async def send(*, chat_id: int, text: str, parse_mode: ParseMode) -> object:
        messages.put_nowait(text)
        raise TimedOut("Response lost after Telegram accepted the warning.")

    notices = SvitloBotNotices(
        (123,),
        send,
        time_zone=ZoneInfo("UTC"),
        grid_available=lambda: True,
        monotonic=lambda: elapsed,
    )
    warning = translate("svitlobot.notice.unavailable")
    notices.start()
    try:
        notices.observe_result(PingResult("timeout"))
        elapsed = 300
        notices.observe_grid(True)
        assert (await asyncio.wait_for(messages.get(), 1)).startswith(warning)
        notices.observe_grid(False)
        elapsed = 330
        notices.observe_grid(True)
        notices.observe_result(PingResult("timeout"))
        elapsed = 630
        notices.observe_grid(True)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(messages.get(), 0.05)
        elapsed = 3900
        notices.observe_grid(True)
        assert (await asyncio.wait_for(messages.get(), 1)).startswith(warning)
    finally:
        await notices.stop()


@pytest.mark.asyncio
async def test_pending_warning_does_not_retry_after_grid_interruption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from telegram.error import RetryAfter

    elapsed = 0.0
    grid = True
    attempts: list[str] = []
    retry_waiting = asyncio.Event()
    resume_retry = asyncio.Event()
    next_warning = asyncio.Event()
    real_sleep = asyncio.sleep

    async def sleep(delay: float) -> None:
        retry_waiting.set()
        await resume_retry.wait()

    async def send(*, chat_id: int, text: str, parse_mode: ParseMode) -> object:
        attempts.append(text)
        if len(attempts) == 1:
            raise RetryAfter(5)
        next_warning.set()
        return object()

    monkeypatch.setattr("app.bot.delivery.asyncio.sleep", sleep)
    monkeypatch.setenv("PTB_TIMEDELTA", "1")
    notices = SvitloBotNotices(
        (123,),
        send,
        time_zone=ZoneInfo("UTC"),
        grid_available=lambda: grid,
        monotonic=lambda: elapsed,
    )
    notices.start()
    try:
        notices.observe_result(PingResult("timeout"))
        elapsed = 300
        notices.observe_grid(True)
        await asyncio.wait_for(retry_waiting.wait(), 1)
        grid = False
        notices.observe_grid(False)
        grid = True
        notices.observe_grid(True)
        resume_retry.set()
        for _ in range(3):
            await real_sleep(0)
        assert len(attempts) == 1
        elapsed = 330
        notices.observe_result(PingResult("timeout"))
        elapsed = 629
        notices.observe_grid(True)
        await real_sleep(0)
        assert len(attempts) == 1
        elapsed = 630
        notices.observe_grid(True)
        await asyncio.wait_for(next_warning.wait(), 1)
        assert len(attempts) == 2
    finally:
        await notices.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("grid_returns_at", "reminder_at", "new_failure"),
    [
        (3530, 3900, False),
        (3530, 3900, True),
        (3930, 7500, False),
    ],
    ids=["before-reminder", "new-failure", "missed-reminder"],
)
async def test_grid_gap_preserves_future_reminders(
    grid_returns_at: int, reminder_at: int, new_failure: bool
) -> None:
    origin = datetime(2026, 12, 27, 14, 30, tzinfo=UTC)
    elapsed = 0.0
    grid = True
    messages: asyncio.Queue[str] = asyncio.Queue()
    first = True

    async def send(*, chat_id: int, text: str, parse_mode: ParseMode) -> object:
        nonlocal elapsed, first
        if first:
            first = False
            elapsed += 3
        messages.put_nowait(text)
        return object()

    notices = SvitloBotNotices(
        (123,),
        send,
        time_zone=ZoneInfo("UTC"),
        grid_available=lambda: grid,
        clock=lambda: origin + timedelta(seconds=elapsed),
        monotonic=lambda: elapsed,
    )
    notices.start()
    try:
        notices.observe_result(PingResult("rate_limit", 429, retry_after=7200))
        elapsed = 300
        notices.observe_grid(True)
        assert (await asyncio.wait_for(messages.get(), 1)).endswith(
            "27.12.2026 о 14:35"
        )

        elapsed = grid_returns_at - 60
        grid = False
        notices.observe_grid(False)
        elapsed = grid_returns_at
        grid = True
        notices.observe_grid(True)
        if new_failure:
            notices.observe_result(PingResult("timeout"))

        await asyncio.sleep(0)
        assert messages.empty()
        elapsed = reminder_at - 1
        notices.observe_grid(True)
        await asyncio.sleep(0)
        assert messages.empty()
        elapsed = reminder_at
        notices.observe_grid(True)
        stamp = (origin + timedelta(seconds=reminder_at)).strftime("%d.%m.%Y о %H:%M")
        assert (await asyncio.wait_for(messages.get(), 1)).endswith(stamp)
    finally:
        await notices.stop()
