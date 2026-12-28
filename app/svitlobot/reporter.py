"""
Schedule one stream of SvitloBot requests from confirmed grid observations.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime

from app.svitlobot.client import PingResult
from app.utils.logging import LOGGER_NAME

_INTERVAL_SECONDS = 60
_REFUSAL_WAIT_SECONDS = 300
_LOGGER = logging.getLogger(LOGGER_NAME)


@dataclass(frozen=True, slots=True)
class _Observation:
    present: bool | None
    observed_at: datetime
    expires_at: datetime
    expires_elapsed: float
    estimated: bool


class GridReporter:
    """
    Keep only the latest evidence and at most one pending outage signal.
    """

    def __init__(
        self,
        send: Callable[[bool, Callable[[], bool]], Awaitable[PingResult]],
        *,
        on_result: Callable[[PingResult], None] | None = None,
        on_grid: Callable[[bool], None] | None = None,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        """
        Configure scheduling independently of device polling and notification delivery.

        :param send: Transport for one attempt, with a final admission check.
        :param on_result: Observer for successes and failures during confirmed presence.
        :param on_grid: Observer for current confirmed presence.
        :param clock: UTC-capable wall clock used for freshness checks.
        :param monotonic: Elapsed-time clock for observation expiry and rate limits.
        """
        self._send = send
        self._on_result = on_result
        self._on_grid = on_grid
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic = monotonic or time.monotonic
        self._changed = asyncio.Event()
        self._observation: _Observation | None = None
        self._outage_pending = False
        self._presence_epoch = 0
        self._outage_attempted_epoch: int | None = None
        self._clear_refusal_wait = False
        self._generation = 0
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    @property
    def grid_state(self) -> bool | None:
        """
        Return the latest state eligible for channel reporting.

        :return: Presence, absence, or None when not supported.
        """
        observation = self._observation
        return (
            observation.present
            if observation is not None and self._is_current(observation)
            else None
        )

    @property
    def confirmed_presence(self) -> bool:
        """
        Check whether live evidence supports private API failure notifications.

        :return: Whether an unexpired measurement confirms presence.
        """
        observation = self._observation
        return (
            observation is not None
            and not observation.estimated
            and self.grid_state is True
        )

    def _is_current(self, observation: _Observation | None) -> bool:
        return (
            not self._stopping
            and observation is not None
            and observation.observed_at <= self._clock() < observation.expires_at
            and self._monotonic() < observation.expires_elapsed
        )

    def observe(
        self,
        present: bool | None,
        observed_at: datetime,
        expires_at: datetime,
        expires_elapsed: float,
        outage: bool,
        disputed: bool = False,
        estimated: bool = False,
    ) -> None:
        """
        Replace the state without waiting for a file, transport, or Telegram.

        :param present: Channel reporting state or None for unknown or disputed evidence.
        :param observed_at: Sample timestamp on the wall clock.
        :param expires_at: Observation expiry on the wall clock.
        :param expires_elapsed: Observation expiry on the monotonic clock.
        :param outage: Whether this sample requests a one-shot outage signal.
        :param disputed: Whether a valid sample disagrees with a confirmed state.
        :param estimated: Whether the state is only for channel reporting during a read failure.
        """
        if self._stopping or self._task is None or self._task.done():
            return
        previous = self.grid_state
        previously_confirmed = self.confirmed_presence
        if not self._is_current(self._observation):
            self._outage_pending = False
        self._observation = _Observation(
            present,
            observed_at,
            expires_at,
            expires_elapsed,
            estimated,
        )
        current = self.grid_state
        confirmed = self.confirmed_presence
        if confirmed and not previously_confirmed:
            self._presence_epoch += 1
        if previous is not current:
            self._generation += 1
        if current is False:
            self._clear_refusal_wait = True
            if outage and self._outage_attempted_epoch != self._presence_epoch:
                self._outage_pending = True
        elif current is True or not disputed or not self._is_current(self._observation):
            self._outage_pending = False
        if self._on_grid is not None:
            if previous is None and confirmed:
                self._on_grid(False)
            self._on_grid(confirmed)
        self._changed.set()

    def start(self) -> None:
        """
        Start a sender with one minute of startup silence.
        """
        if self._task is None:
            first_allowed = self._monotonic() + _INTERVAL_SECONDS
            self._stopping = False
            self._task = asyncio.create_task(self._run(first_allowed))

    def request_stop(self) -> None:
        """
        Block new pings and cancel pending work before Telegram polling drains.
        """
        if not self._stopping:
            self._stopping = True
            if self._task is not None:
                self._task.cancel()

    async def stop(self) -> None:
        """
        Cancel waiting and transport work.
        """
        self.request_stop()
        if self._task is not None:
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._observation = None
        self._outage_pending = False
        self._outage_attempted_epoch = None
        self._clear_refusal_wait = False

    def _command(self) -> bool | None:
        current = self.grid_state
        if current is None:
            if not self._is_current(self._observation):
                self._outage_pending = False
            if self._on_grid is not None:
                self._on_grid(False)
        if current is True or (current is False and self._outage_pending):
            return current
        return None

    async def _wait(self, seconds: float | None) -> None:
        try:
            async with asyncio.timeout(seconds):
                await self._changed.wait()
        except TimeoutError:
            pass

    async def _run(self, first_allowed: float) -> None:
        try:
            await self._send_when_due(first_allowed)
        except Exception:  # noqa: BLE001 - keep transport errors out of application shutdown
            _LOGGER.error("SvitloBot reporter stopped unexpectedly.")

    async def _send_when_due(self, deadline: float) -> None:
        ping_deadline = deadline
        refused = False
        while True:
            self._changed.clear()
            if self._clear_refusal_wait:
                self._clear_refusal_wait = False
                refused = False
                ping_deadline = self._monotonic()
            present = self._command()
            if present is None:
                await self._wait(None)
                continue
            now = self._monotonic()
            due = max(deadline, ping_deadline) if present else deadline
            observation = self._observation
            assert observation is not None
            if due > now:
                expires_in = min(
                    observation.expires_elapsed - self._monotonic(),
                    (observation.expires_at - self._clock()).total_seconds(),
                )
                await self._wait(max(0, min(due - now, expires_in)))
                continue

            generation = self._generation
            presence_epoch = self._presence_epoch
            result, started = await self._transmit(present, generation)
            if result.category == "obsolete":
                continue
            if not present and self._presence_epoch == presence_epoch:
                self._outage_attempted_epoch = presence_epoch
                self._outage_pending = False
            deadline = started + _INTERVAL_SECONDS
            if result.category == "rate_limit" and result.retry_after is not None:
                deadline = max(deadline, self._monotonic() + result.retry_after)
            if present:
                if result.category not in ("queued", "rate_limit"):
                    refused = result.category == "refused"
                ping_wait = _REFUSAL_WAIT_SECONDS if refused else _INTERVAL_SECONDS
                ping_deadline = started + ping_wait
            if result.category not in ("success", "queued"):
                _LOGGER.warning(
                    "SvitloBot %s failed (category=%s, status=%s).",
                    "ping" if present else "outage signal",
                    result.category,
                    result.status_code,
                )
            if self._on_result is not None and (
                result.category == "success"
                or (
                    present
                    and generation == self._generation
                    and self.confirmed_presence
                )
            ):
                self._on_result(result)

    async def _transmit(
        self, present: bool, generation: int
    ) -> tuple[PingResult, float]:
        started = self._monotonic()

        def can_send() -> bool:
            nonlocal started
            if generation != self._generation or self.grid_state is not present:
                return False
            started = self._monotonic()
            return True

        result = await self._send(present, can_send)
        return result, started
