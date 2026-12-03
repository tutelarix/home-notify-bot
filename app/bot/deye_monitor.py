"""
Publish serialized Deye observations and dispatch independent source notices.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from zoneinfo import ZoneInfo

from telegram.error import TelegramError

from app.bot.delivery import deliver_many
from app.bot.deye_formatting import (
    format_charge_complete_notice,
    format_consumption_notice,
    format_inverter_notice,
)
from app.core.config import DeyeConfig
from app.inverter.deye_charge import BatteryChargePlanner, ChargeCompleteNotice
from app.inverter.deye_client import DeyeClient, DeyeReadError
from app.inverter.deye_consumption import ConsumptionNotice, ConsumptionPlanner
from app.inverter.deye_estimate import BatteryEstimatePlanner
from app.inverter.deye_history import DailyHistory, DailyStatistics, GridPeriod
from app.inverter.deye_models import DeyeFailure, InverterSnapshot, Reading
from app.inverter.deye_planner import InverterNotice, InverterPlanner
from app.utils.logging import LOGGER_NAME

_POLL_SECONDS = 30
_READ_BUDGET_SECONDS = 5
_FRESHNESS_SECONDS = _POLL_SECONDS + _READ_BUDGET_SECONDS
_CLOCK_STEP_TOLERANCE_SECONDS = 5
_SHUTDOWN_SECONDS = 5

type _Notice = InverterNotice | ConsumptionNotice | ChargeCompleteNotice


def _observation_is_fresh(
    reading: Reading, *, now: datetime, elapsed_seconds: float
) -> bool:
    wall_age = (
        now.astimezone(UTC) - reading.observed_at.astimezone(UTC)
    ).total_seconds()
    return elapsed_seconds < _FRESHNESS_SECONDS and 0 <= wall_age < _FRESHNESS_SECONDS


class InverterMonitor:
    """
    Own one polling task and a current-run immutable snapshot.
    """

    def __init__(
        self,
        config: DeyeConfig,
        *,
        time_zone: ZoneInfo,
        client: DeyeClient | None = None,
        send: Callable[..., Awaitable[object]] | None = None,
        recipient_ids: tuple[int, ...] = (),
        grid_presence: Callable[[Reading], bool | None] | None = None,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """
        Configure polling without opening sockets or starting tasks.

        :param config: Independent Deye endpoint settings.
        :param time_zone: Zone used for the daily snapshot and visible timestamps.
        :param client: Optional injected reader.
        :param send: Optional Telegram send callable.
        :param recipient_ids: Authorized recipients of automatic notices.
        :param grid_presence: Optional verified physical-grid signal. Leave unset
            until a signal has been validated on the installed equipment.
        :param clock: Aware observation clock, defaulting to UTC.
        :param monotonic: Elapsed-time source for cadence and freshness.
        :param sleep: Cancellable scheduler wait.
        """
        self._clock = clock or (lambda: datetime.now(UTC))
        self._time_zone = time_zone
        self._client = (
            client
            if client is not None
            else DeyeClient(
                config.host,
                port=config.port,
                unit_id=config.unit_id,
                clock=self._clock,
            )
        )
        self._monotonic = monotonic
        self._sleep = sleep
        self._send = send
        self._recipient_ids = recipient_ids
        self._grid_presence = grid_presence
        self._planner = InverterPlanner(
            time_zone=time_zone, physical_grid_configured=grid_presence is not None
        )
        self._consumption = ConsumptionPlanner(recipient_ids)
        self._charge = BatteryChargePlanner()
        self._battery_estimate = BatteryEstimatePlanner()
        self._daily = DailyHistory(time_zone=time_zone)
        self._task: asyncio.Task[None] | None = None
        self._snapshot = InverterSnapshot()
        self._last_success: float | None = None

    @property
    def status(self) -> InverterSnapshot:
        """
        Check monotonic elapsed time and UTC observation age without I/O.

        :return: One immutable snapshot with fresh evidence, when available.
        """
        reading = self._snapshot.reading
        stale = (
            self._snapshot.failed
            or reading is None
            or self._last_success is None
            or not _observation_is_fresh(
                reading,
                now=self._clock(),
                elapsed_seconds=self._monotonic() - self._last_success,
            )
            or self._task is None
            or self._task.done()
        )
        return replace(
            self._snapshot,
            stale=stale,
            grid_present=None if stale else self._snapshot.grid_present,
            battery_estimate=None if stale else self._snapshot.battery_estimate,
        )

    @property
    def periods(self) -> tuple[GridPeriod, ...]:
        """
        Return confirmed periods and gaps for this run.

        :return: Immutable spans through the last recorded check.
        """
        return self._planner.periods

    def statistics(self, *, yesterday: bool = False) -> DailyStatistics:
        """
        Return cached counters and grid observations for one local date.

        :param yesterday: Select yesterday instead of today.
        :return: Statistics from the current monitor run.
        """
        return self._daily.statistics(
            self._clock(), yesterday=yesterday, periods=self.periods
        )

    def start(self) -> None:
        """
        Start one polling task, clearing evidence from a previous run.
        """
        if self._task is None or self._task.done():
            self._snapshot = InverterSnapshot()
            self._last_success = None
            self._planner = InverterPlanner(
                time_zone=self._time_zone,
                physical_grid_configured=self._grid_presence is not None,
            )
            self._consumption = ConsumptionPlanner(self._recipient_ids)
            self._charge = BatteryChargePlanner()
            self._battery_estimate.gap()
            self._daily = DailyHistory(time_zone=self._time_zone)
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """
        Cancel pending work and wait for bounded transport cleanup.
        """
        if self._task is not None:
            self._task.cancel()
            try:
                async with asyncio.timeout(_SHUTDOWN_SECONDS):
                    await self._task
            except asyncio.CancelledError:
                pass
            except TimeoutError:
                logging.getLogger(LOGGER_NAME).error("Deye shutdown timed out.")
            finally:
                self._task = None

    async def _deliver(
        self,
        queue: asyncio.Queue[_Notice],
        send: Callable[..., Awaitable[object]],
    ) -> None:
        attempted: set[int] = set()
        while True:
            notice = await queue.get()
            if isinstance(notice, ConsumptionNotice):
                await self._deliver_consumption(send, notice)
                continue
            if isinstance(notice, ChargeCompleteNotice):
                await deliver_many(
                    self._recipient_ids,
                    partial(
                        send,
                        text=format_charge_complete_notice(notice),
                        parse_mode="HTML",
                    ),
                )
                continue
            recipients = self._recipient_ids
            if notice.kind == "recovered" and not notice.has_transition:
                recipients = tuple(
                    target for target in recipients if target in attempted
                )
            await deliver_many(
                recipients,
                partial(self._send_notice, send, notice, attempted),
            )
            if notice.kind == "recovered":
                attempted.clear()

    async def _deliver_consumption(
        self, send: Callable[..., Awaitable[object]], notice: ConsumptionNotice
    ) -> None:
        if notice.normalized_for:
            await self._deliver_normalization(send, notice)
            return
        if self.status.stale or not self._consumption.warning_is_current(
            notice, elapsed=self._monotonic()
        ):
            return
        attempted: set[int] = set()

        async def _send_if_current(target: int) -> object:
            snapshot = self.status
            elapsed = self._monotonic()
            if (
                snapshot.stale
                or snapshot.reading is None
                or not self._consumption.warning_is_current(notice, elapsed=elapsed)
            ):
                if target in attempted:
                    raise TelegramError(
                        "The consumption warning expired during delivery."
                    )
                return None
            if target not in attempted and not self._consumption.claim_warning(
                notice, target, elapsed=elapsed
            ):
                return None
            attempted.add(target)
            text = format_consumption_notice(notice.channel, snapshot.reading)
            return await send(target, text=text, parse_mode="HTML")

        await deliver_many(self._recipient_ids, _send_if_current)

    async def _deliver_normalization(
        self, send: Callable[..., Awaitable[object]], notice: ConsumptionNotice
    ) -> None:
        attempted: set[int] = set()

        async def _send_if_current(target: int) -> object:
            snapshot = self.status
            reading = snapshot.reading
            sample_at = self._last_success
            if (
                snapshot.stale
                or reading is None
                or sample_at is None
                or not self._consumption.normalization_is_current(
                    notice, sample_at=sample_at
                )
            ):
                if target in attempted:
                    raise TelegramError(
                        "The consumption normalization expired during delivery."
                    )
                return None
            if target not in attempted and not self._consumption.claim_normalization(
                notice, target, sample_at=sample_at
            ):
                return None
            attempted.add(target)
            text = format_consumption_notice(notice.channel, reading, normalized=True)
            return await send(target, text=text, parse_mode="HTML")

        try:
            await deliver_many(notice.normalized_for, _send_if_current)
        finally:
            self._consumption.normalization_finished(notice)

    async def _send_notice(
        self,
        send: Callable[..., Awaitable[object]],
        notice: InverterNotice,
        attempted: set[int],
        target: int,
    ) -> object:
        if notice.kind == "unavailable":
            attempted.add(target)
        elif notice.kind == "recovered" and target not in attempted:
            notice = replace(notice, kind="grid")
        return await send(
            target,
            text=format_inverter_notice(notice, time_zone=self._time_zone),
            parse_mode="HTML",
        )

    async def _wait_for_next_read(
        self,
        poll_at: float,
        queue: asyncio.Queue[_Notice] | None,
    ) -> None:
        while True:
            elapsed = self._monotonic()
            now = self._clock()
            notices = self._planner.due_unavailable(elapsed, at=now)
            if queue is not None:
                for notice in notices:
                    queue.put_nowait(notice)
            delay = poll_at - elapsed
            self._daily.observe_clock(now)
            until_snapshot = self._daily.seconds_until_snapshot(now)
            if until_snapshot is not None:
                delay = min(delay, until_snapshot)
            if delay <= 0:
                return
            deadline = self._planner.unavailable_deadline()
            if deadline is not None:
                delay = min(delay, deadline - elapsed)
            await self._sleep(delay)

    async def _read_sample(
        self, started: float, started_at: datetime
    ) -> tuple[Reading, datetime, float]:
        async with asyncio.timeout(_READ_BUDGET_SECONDS):
            reading = await self._client.read()
        finished = self._monotonic()
        checked_at = self._clock().astimezone(UTC)
        if not isinstance(reading, Reading):
            raise DeyeReadError("Invalid or overdue Deye observation.")
        core_wall_seconds = (
            reading.observed_at.astimezone(UTC) - started_at
        ).total_seconds()
        cycle_seconds = finished - started
        post_observation_seconds = reading.post_observation_seconds
        if (
            not 0 <= post_observation_seconds <= cycle_seconds <= _READ_BUDGET_SECONDS
            or not 0 <= core_wall_seconds <= _READ_BUDGET_SECONDS
        ):
            raise DeyeReadError("Invalid or overdue Deye observation.")
        return reading, checked_at, finished - post_observation_seconds

    def _break_discontinuous_coverage(
        self, reading: Reading, started_at: datetime, sample_at: float
    ) -> None:
        previous = self._snapshot.reading
        if previous is None or self._last_success is None:
            return
        # UTC is continuous across local DST changes. Compare it with the
        # monotonic clock to detect corrections even within the freshness window.
        wall_elapsed = (
            reading.observed_at.astimezone(UTC) - previous.observed_at.astimezone(UTC)
        ).total_seconds()
        elapsed = sample_at - self._last_success
        if (
            self._snapshot.failed
            or not 0 <= elapsed < _FRESHNESS_SECONDS
            or not 0 <= wall_elapsed < _FRESHNESS_SECONDS
            or abs(wall_elapsed - elapsed) > _CLOCK_STEP_TOLERANCE_SECONDS
        ):
            self._planner.gap(started_at)
            self._consumption.gap()
            self._charge.gap()
            self._battery_estimate.gap()

    async def _poll(self, started: float) -> tuple[_Notice, ...]:
        started_at = self._clock().astimezone(UTC)
        final_sample = self._daily.begin_check(started_at)
        reading, checked_at, sample_at = await self._read_sample(started, started_at)
        grid_present = (
            self._grid_presence(reading) if self._grid_presence is not None else None
        )
        if not self._daily.record(reading, started_at=started_at, final=final_sample):
            raise DeyeReadError("Deye read crossed the daily counter boundary.")
        self._break_discontinuous_coverage(reading, started_at, sample_at)
        # A pending read can finish after the unavailability deadline.
        unavailable = self._planner.due_unavailable(sample_at, at=reading.observed_at)
        state_notices = self._planner.reading(
            reading.observed_at,
            grid_present=grid_present,
            relay_connected=reading.grid_relay_connected,
            frequency_visible=reading.grid_frequency_visible,
            active_fault_codes=reading.active_fault_codes,
        )
        consumption_notices = self._consumption.observe(reading, elapsed=sample_at)
        charge_notice = None
        battery_estimate = None
        if _observation_is_fresh(
            reading, now=checked_at, elapsed_seconds=reading.post_observation_seconds
        ):
            charge_notice = self._charge.observe(reading, elapsed=sample_at)
            battery_estimate = self._battery_estimate.observe(
                reading, allow_charge=self._charge.allows_charge_estimate(reading)
            )
        else:
            self._charge.gap()
            self._battery_estimate.gap()
        self._last_success = sample_at
        self._snapshot = InverterSnapshot(
            reading,
            checked_at,
            stale=False,
            grid_present=self._planner.grid_present,
            physical_grid_configured=self._grid_presence is not None,
            battery_estimate=battery_estimate,
        )
        notices: tuple[_Notice, ...] = (
            *unavailable,
            *state_notices,
            *consumption_notices,
        )
        return notices if charge_notice is None else (*notices, charge_notice)

    async def _run(self) -> None:
        logger = logging.getLogger(LOGGER_NAME)
        queue: asyncio.Queue[_Notice] = asyncio.Queue()
        delivery = (
            asyncio.create_task(self._deliver(queue, self._send))
            if self._send is not None and self._recipient_ids
            else None
        )
        try:
            while True:
                started = self._monotonic()
                try:
                    notices = await self._poll(started)
                except Exception as error:  # noqa: BLE001 - isolate acquisition from other integrations
                    self._consumption.gap()
                    self._charge.gap()
                    self._battery_estimate.gap()
                    checked_at = self._clock()
                    notices = self._planner.failure(
                        checked_at, elapsed=self._monotonic()
                    )
                    failure = None
                    if isinstance(error, DeyeReadError):
                        failure = error.reason
                    elif isinstance(error, TimeoutError):
                        failure = DeyeFailure.TIMEOUT
                    self._snapshot = replace(
                        self._snapshot,
                        checked_at=checked_at,
                        failed=True,
                        stale=True,
                        grid_present=None,
                        failure=failure,
                        battery_estimate=None,
                    )
                    logger.warning(
                        "Deye acquisition failed; current measurements are unavailable."
                    )
                if delivery is not None:
                    for notice in notices:
                        queue.put_nowait(notice)
                await self._wait_for_next_read(
                    started + _POLL_SECONDS, queue if delivery is not None else None
                )
        finally:
            try:
                if delivery is not None:
                    delivery.cancel()
                    await asyncio.gather(delivery, return_exceptions=True)
                await self._client.close()
            except Exception:  # noqa: BLE001 - preserve independent shutdown
                logger.error("Deye transport cleanup failed.")
