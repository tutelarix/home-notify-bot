"""
Deliver private SvitloBot service-health notices independently of the reporter.
"""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from math import ceil
from zoneinfo import ZoneInfo

from telegram.constants import ParseMode

from app.bot.delivery import DeliveryPolicy, DeliveryResult, DeliveryStatus, deliver
from app.bot.formatting import format_observation_time
from app.i18n.messages import translate
from app.svitlobot.client import PingResult
from app.utils.logging import LOGGER_NAME

_UNAVAILABLE_SECONDS = 300
_REMINDER_SECONDS = 3600
_NOTICE_DELIVERY_POLICY = DeliveryPolicy("SvitloBot notice", 5, retry_unconfirmed=False)


@dataclass(slots=True)
class _Recipient:
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    recoveries: deque[datetime] = field(default_factory=deque)


class SvitloBotNotices:
    """
    Time service interruptions and deliver notices independently per recipient.
    """

    def __init__(
        self,
        recipients: tuple[int, ...],
        send: Callable[..., Awaitable[object]],
        *,
        time_zone: ZoneInfo,
        grid_available: Callable[[], bool],
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        Configure private notices without accessing Telegram.

        :param recipients: Existing allowed Telegram recipients.
        :param send: Standard Telegram send callable.
        :param time_zone: Zone for displayed event times.
        :param grid_available: Check current freshness and confirmed presence.
        :param clock: Wall clock for visible timestamps.
        :param monotonic: Clock for alert and reminder deadlines.
        """
        self._recipients = {target: _Recipient() for target in recipients}
        self._send = send
        self._time_zone = time_zone
        self._grid_available = grid_available
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic = monotonic
        self._failure_since: float | None = None
        self._grid_available_since: float | None = None
        self._warning_started = False
        self._generation = 0
        self._task: asyncio.Task[None] | None = None

    def observe_grid(self, available: bool) -> None:
        """
        End the current failure timer while the channel is expected to be quiet.

        :param available: Whether the reporter may currently send presence.
        """
        if not available:
            self._generation += 1
            self._failure_since = None
            self._grid_available_since = None
        elif self._grid_available_since is None:
            self._grid_available_since = self._monotonic()
        self._wake_recipients()

    def observe_result(self, result: PingResult) -> None:
        """
        Observe a success, or a presence failure backed by current grid evidence.

        :param result: Safe API outcome.
        """
        if result.category == "queued":
            return
        if result.category == "success":
            self._generation += 1
            if self._warning_started:
                at = self._clock()
                for recipient in self._recipients.values():
                    recipient.recoveries.append(at)
            self._warning_started = False
            self._failure_since = None
        elif self._failure_since is None:
            self._failure_since = self._monotonic()
        self._wake_recipients()

    def start(self) -> None:
        """
        Start the recipient workers.
        """
        if self._task is None and self._recipients:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """
        Stop the timers and cancel outstanding notification delivery.
        """
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._failure_since = None
        self._grid_available_since = None
        self._warning_started = False
        for recipient in self._recipients.values():
            recipient.recoveries.clear()

    def _wake_recipients(self) -> None:
        for recipient in self._recipients.values():
            recipient.changed.set()

    async def _run(self) -> None:
        async with asyncio.TaskGroup() as workers:
            for target, recipient in self._recipients.items():
                workers.create_task(self._notify_recipient(target, recipient))

    async def _notify_recipient(self, target: int, recipient: _Recipient) -> None:
        warned_at: float | None = None
        warning_confirmed = False
        last_attempt: tuple[int, float] | None = None
        while True:
            recipient.changed.clear()
            if recipient.recoveries:
                recovered_at = recipient.recoveries.popleft()
                if warning_confirmed:
                    await self._deliver(target, recovered_at, generation=None)
                warned_at = None
                warning_confirmed = False
                continue
            delay = None
            due = None
            grid_since = self._grid_available_since
            if warned_at is not None:
                due = warned_at + _REMINDER_SECONDS
                if grid_since is not None and grid_since > due:
                    missed_intervals = ceil((grid_since - due) / _REMINDER_SECONDS)
                    due += missed_intervals * _REMINDER_SECONDS
            elif self._failure_since is not None:
                due = self._failure_since + _UNAVAILABLE_SECONDS
            if due is not None and self._grid_available():
                generation = self._generation
                now = self._monotonic()
                if last_attempt is not None and last_attempt[0] == generation:
                    due = max(due, last_attempt[1] + _REMINDER_SECONDS)
                delay = due - now
                if delay <= 0:
                    self._warning_started = True
                    last_attempt = (generation, now)
                    result = await self._deliver(
                        target, self._clock(), generation=generation
                    )
                    if result.status is DeliveryStatus.CONFIRMED:
                        warning_confirmed = True
                    if result.attempts and result.status is not DeliveryStatus.REJECTED:
                        warned_at = now
                    continue
            try:
                async with asyncio.timeout(delay):
                    await recipient.changed.wait()
            except TimeoutError:
                pass

    async def _deliver(
        self, target: int, at: datetime, *, generation: int | None
    ) -> DeliveryResult:
        stamp = format_observation_time(
            at, self._time_zone, key="svitlobot.notice.observed"
        )
        body = translate(
            "svitlobot.notice.recovered"
            if generation is None
            else "svitlobot.notice.unavailable"
        )

        def can_attempt() -> bool:
            return generation is None or (
                generation == self._generation and self._grid_available()
            )

        try:
            return await deliver(
                partial(
                    self._send,
                    chat_id=target,
                    text=f"{body}\n{stamp}",
                    parse_mode=ParseMode.HTML,
                ),
                policy=_NOTICE_DELIVERY_POLICY,
                can_attempt=can_attempt,
            )
        except Exception:  # noqa: BLE001 - keep unexpected delivery errors private and isolated
            logging.getLogger(LOGGER_NAME).error("SvitloBot notice delivery failed.")
            return DeliveryResult(DeliveryStatus.UNCONFIRMED, 0)
