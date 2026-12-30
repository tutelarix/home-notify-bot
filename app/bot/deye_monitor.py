"""
Publish serialized Deye observations and dispatch independent source notices.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from telegram import Message
from telegram.error import TelegramError

from app.bot.delivery import DeliveryPolicy, deliver, deliver_many
from app.bot.deye_formatting import (
    RelayBatteryEstimate,
    format_charge_complete_notice,
    format_consumption_notice,
    format_inverter_notice,
    format_relay_battery_estimate,
)
from app.core.config import DeyeConfig
from app.inverter.deye_charge import BatteryChargePlanner, ChargeCompleteNotice
from app.inverter.deye_client import DeyeClient, DeyeReadError
from app.inverter.deye_consumption import ConsumptionNotice, ConsumptionPlanner
from app.inverter.deye_estimate import BatteryEstimatePlanner
from app.inverter.deye_history import DailyHistory, DailyStatistics, GridPeriod
from app.inverter.deye_models import DeyeFailure, InverterSnapshot, Reading
from app.inverter.deye_planner import (
    InverterNotice,
    InverterPlanner,
)
from app.utils.logging import LOGGER_NAME

_POLL_SECONDS = 30
_RELAY_REFRESH_SECONDS = 60
_RELAY_REFRESH_LIMIT_SECONDS = 90
_READ_BUDGET_SECONDS = 5
_FRESHNESS_SECONDS = _POLL_SECONDS + _READ_BUDGET_SECONDS
_SVITLOBOT_GRACE_AFTER_UNAVAILABLE_SECONDS = 300
_CLOCK_STEP_TOLERANCE_SECONDS = 5
_SHUTDOWN_SECONDS = 5
_RELAY_EDIT_POLICY = DeliveryPolicy(
    "Deye battery estimate edit", 5, retry_unconfirmed=False
)


@dataclass(slots=True)
class _RelayNotice:
    notice: InverterNotice
    connected: bool
    battery: RelayBatteryEstimate | None
    refresh_at: float | None
    expires_at: float
    messages: dict[int, tuple[int, InverterNotice]] = field(default_factory=dict)
    edit_tasks: set[asyncio.Task[None]] = field(default_factory=set)
    refresh_line: str | None = None


type _Notice = InverterNotice | ConsumptionNotice | ChargeCompleteNotice
type _Delivery = _Notice | _RelayNotice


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
        edit: Callable[..., Awaitable[object]] | None = None,
        recipient_ids: tuple[int, ...] = (),
        grid_presence: Callable[[Reading], bool | None] | None = None,
        on_grid: Callable[
            [
                bool | None,
                datetime,
                datetime,
                float,
                bool,
                bool,
                bool,
            ],
            None,
        ]
        | None = None,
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
        :param edit: Optional Telegram callable for editing the sent message.
        :param recipient_ids: Authorized recipients of automatic notices.
        :param grid_presence: Optional verified physical-grid signal. Leave unset
            until a signal has been validated on the installed equipment.
        :param on_grid: Observer for confirmed GRID frequency, sample time,
            wall and monotonic expiry, a confirmed transition to absence, and
            flags for disagreement and an estimated state during read failures.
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
        self._edit = edit
        self._recipient_ids = recipient_ids
        self._grid_presence = grid_presence
        self._on_grid = on_grid
        self._grid_grace_until: float | None = None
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
        self._relay_notice: _RelayNotice | None = None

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
            self._grid_grace_until = None
            self._relay_notice = None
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
        queue: asyncio.Queue[_Delivery],
        send: Callable[..., Awaitable[object]],
        edits: asyncio.TaskGroup,
    ) -> None:
        attempted: set[int] = set()
        while True:
            item = await queue.get()
            if isinstance(item, ConsumptionNotice):
                await self._deliver_consumption(send, item)
                continue
            if isinstance(item, ChargeCompleteNotice):
                await deliver_many(
                    self._recipient_ids,
                    partial(
                        send,
                        text=format_charge_complete_notice(item),
                        parse_mode="HTML",
                    ),
                )
                continue
            relay = None
            if isinstance(item, _RelayNotice):
                relay, item = item, item.notice
            notice = item
            recipients = self._recipient_ids
            if notice.kind == "recovered" and not notice.has_transition:
                recipients = tuple(
                    target for target in recipients if target in attempted
                )
            await deliver_many(
                recipients,
                partial(
                    self._send_notice, send, notice, attempted, relay=relay, edits=edits
                ),
            )
            if notice.kind == "recovered":
                attempted.clear()

    def _cancel_relay_refresh(self) -> None:
        original = self._relay_notice
        self._relay_notice = None
        if original is not None:
            for task in original.edit_tasks:
                task.cancel()

    def _schedule_relay_edit(
        self,
        edits: asyncio.TaskGroup,
        original: _RelayNotice,
        target: int,
        message_id: int,
        notice: InverterNotice,
    ) -> None:
        task = edits.create_task(
            self._edit_relay_notice(original, target, message_id, notice)
        )
        original.edit_tasks.add(task)
        task.add_done_callback(original.edit_tasks.discard)

    async def _edit_relay_notice(
        self,
        original: _RelayNotice,
        target: int,
        message_id: int,
        notice: InverterNotice,
    ) -> None:
        edit, battery_line = self._edit, original.refresh_line
        if edit is None or battery_line is None:
            return

        def can_attempt() -> bool:
            return (
                self._relay_notice is original
                and self._monotonic() < original.expires_at
                and format_relay_battery_estimate(
                    self.status, original.notice, time_zone=self._time_zone
                )
                is not None
            )

        if not can_attempt():
            return
        await deliver(
            partial(
                edit,
                chat_id=target,
                message_id=message_id,
                text=format_inverter_notice(
                    notice, time_zone=self._time_zone, battery_line=battery_line
                ),
                parse_mode="HTML",
            ),
            policy=_RELAY_EDIT_POLICY,
            can_attempt=can_attempt,
        )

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
        *,
        relay: _RelayNotice | None,
        edits: asyncio.TaskGroup,
    ) -> object:
        if notice.kind == "unavailable":
            attempted.add(target)
        elif notice.kind == "recovered" and target not in attempted:
            notice = replace(notice, kind="grid")
        battery = relay.battery if relay is not None else None
        message = await send(
            target,
            text=format_inverter_notice(
                notice,
                time_zone=self._time_zone,
                battery_line=battery.line if battery is not None else None,
            ),
            parse_mode="HTML",
        )
        if (
            relay is not None
            and self._relay_notice is relay
            and isinstance(message, Message)
        ):
            if relay.refresh_line is None:
                relay.messages[target] = (message.message_id, notice)
            else:
                self._schedule_relay_edit(
                    edits, relay, target, message.message_id, notice
                )
        return message

    async def _wait_for_next_read(
        self,
        poll_at: float,
        queue: asyncio.Queue[_Delivery] | None,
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
            self._cancel_relay_refresh()
            self._planner.gap(started_at)
            self._consumption.gap()
            self._charge.gap()
            self._battery_estimate.gap()

    def _publish_grid(
        self,
        reading: Reading,
        sample_at: float,
        state_notices: tuple[InverterNotice, ...],
    ) -> None:
        self._grid_grace_until = None
        can_report = self._grid_presence is None
        present = self._planner.confirmed_grid_available if can_report else None
        self._notify_grid(
            present,
            reading.observed_at,
            reading.observed_at.astimezone(UTC) + timedelta(seconds=_FRESHNESS_SECONDS),
            sample_at + _FRESHNESS_SECONDS,
            present is False and any(notice.grid_changed for notice in state_notices),
            can_report and self._planner.grid_disputed,
        )

    def _publish_grid_read_failure(
        self,
        error: Exception,
        checked_at: datetime,
        failed_at: float,
        started: float,
        previously_available: bool,
    ) -> None:
        if self._on_grid is None:
            return
        unavailable_at = self._planner.first_unavailable_deadline()
        if (
            unavailable_at is None
            or self._grid_presence is not None
            or not isinstance(error, (DeyeReadError, TimeoutError))
        ):
            self._grid_grace_until = None
        elif (
            self._grid_grace_until is None
            and previously_available
            and (reading := self._snapshot.reading) is not None
            and self._last_success is not None
            and started >= self._last_success
        ):
            # Check both clocks at the start of the failed poll so a full read
            # timeout does not age out the previous sample before grace can start.
            started_at = checked_at.astimezone(UTC) - timedelta(
                seconds=failed_at - started
            )
            if _observation_is_fresh(
                reading, now=started_at, elapsed_seconds=started - self._last_success
            ):
                self._grid_grace_until = (
                    unavailable_at + _SVITLOBOT_GRACE_AFTER_UNAVAILABLE_SECONDS
                )

        if self._grid_grace_until is None:
            self._notify_grid(None, checked_at, checked_at, failed_at)
            return
        present = failed_at < self._grid_grace_until
        expires_elapsed = failed_at + _FRESHNESS_SECONDS
        if present:
            expires_elapsed = min(expires_elapsed, self._grid_grace_until)
        expires_at = checked_at.astimezone(UTC) + timedelta(
            seconds=expires_elapsed - failed_at
        )
        self._notify_grid(
            present,
            checked_at,
            expires_at,
            expires_elapsed,
            not present,
            estimated=True,
        )

    def _notify_grid(
        self,
        present: bool | None,
        observed_at: datetime,
        expires_at: datetime,
        expires_elapsed: float,
        outage: bool = False,
        disputed: bool = False,
        estimated: bool = False,
    ) -> None:
        if self._on_grid is None:
            return
        try:
            self._on_grid(
                present,
                observed_at,
                expires_at,
                expires_elapsed,
                outage,
                disputed,
                estimated,
            )
        except Exception:  # noqa: BLE001 - an optional grid consumer must not stop Deye
            logging.getLogger(LOGGER_NAME).error(
                "SvitloBot could not receive a Deye observation."
            )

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
        fresh = _observation_is_fresh(
            reading, now=checked_at, elapsed_seconds=reading.post_observation_seconds
        )
        # A pending read can finish after the unavailability deadline.
        unavailable = self._planner.due_unavailable(sample_at, at=reading.observed_at)
        state_notices = self._planner.reading(
            reading.observed_at,
            grid_present=grid_present if fresh else None,
            relay_connected=reading.grid_relay_connected,
            frequency_visible=reading.grid_frequency_visible if fresh else None,
            active_fault_codes=reading.active_fault_codes,
        )
        consumption_notices = self._consumption.observe(reading, elapsed=sample_at)
        charge_notice = None
        battery_estimate = None
        if fresh:
            charge_notice = self._charge.observe(reading, elapsed=sample_at)
            battery_estimate = self._battery_estimate.observe(
                reading, allow_charge=self._charge.allows_charge_estimate(reading)
            )
        else:
            self._charge.gap()
            self._battery_estimate.gap()
        original = self._relay_notice
        if (
            original is not None
            and original.refresh_line is not None
            and (
                battery_estimate is None
                or reading.battery_charging is not original.connected
            )
        ):
            self._cancel_relay_refresh()
        self._last_success = sample_at
        self._snapshot = InverterSnapshot(
            reading,
            checked_at,
            stale=False,
            grid_present=self._planner.grid_present,
            physical_grid_configured=self._grid_presence is not None,
            battery_estimate=battery_estimate,
        )
        self._publish_grid(reading, sample_at, state_notices)
        notices: tuple[_Notice, ...] = (
            *unavailable,
            *state_notices,
            *consumption_notices,
        )
        return notices if charge_notice is None else (*notices, charge_notice)

    def _queue_notices(
        self,
        queue: asyncio.Queue[_Delivery],
        notices: tuple[_Notice, ...],
        started: float,
        edits: asyncio.TaskGroup,
    ) -> None:
        snapshot = self.status
        reading = snapshot.reading
        if (
            self._relay_notice is not None
            and not snapshot.stale
            and reading is not None
            and reading.grid_relay_connected is not self._relay_notice.connected
        ):
            self._cancel_relay_refresh()

        for notice in notices:
            if (
                isinstance(notice, InverterNotice)
                and notice.relay_changed
                and (connected := notice.relay_connected) is not None
            ):
                confirmed_at = self._monotonic()
                self._cancel_relay_refresh()
                self._relay_notice = _RelayNotice(
                    notice=notice,
                    connected=connected,
                    battery=format_relay_battery_estimate(
                        snapshot, notice, time_zone=self._time_zone
                    ),
                    refresh_at=started + _RELAY_REFRESH_SECONDS
                    if self._edit is not None
                    else None,
                    expires_at=confirmed_at + _RELAY_REFRESH_LIMIT_SECONDS,
                )
                queue.put_nowait(self._relay_notice)
            else:
                queue.put_nowait(notice)

        original = self._relay_notice
        if (
            original is None
            or original.refresh_at is None
            or started < original.refresh_at
        ):
            return
        original.refresh_at = None
        if self._monotonic() >= original.expires_at:
            return
        battery = format_relay_battery_estimate(
            snapshot, original.notice, time_zone=self._time_zone
        )
        if battery is not None and (
            original.battery is None or battery.time_text != original.battery.time_text
        ):
            original.refresh_line = battery.line
            for target, (message_id, notice) in original.messages.items():
                self._schedule_relay_edit(edits, original, target, message_id, notice)
            original.messages.clear()

    async def _run(self) -> None:
        logger = logging.getLogger(LOGGER_NAME)
        queue: asyncio.Queue[_Delivery] | None = None
        try:
            async with asyncio.TaskGroup() as edits:
                if self._send is not None and self._recipient_ids:
                    queue = asyncio.Queue()
                    edits.create_task(self._deliver(queue, self._send, edits))
                while True:
                    started = self._monotonic()
                    try:
                        notices = await self._poll(started)
                    except Exception as error:  # noqa: BLE001 - isolate acquisition from other integrations
                        self._cancel_relay_refresh()
                        self._consumption.gap()
                        self._charge.gap()
                        self._battery_estimate.gap()
                        checked_at = self._clock()
                        failed_at = self._monotonic()
                        previously_available = (
                            self._planner.confirmed_grid_available is True
                        )
                        notices = self._planner.failure(checked_at, elapsed=failed_at)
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
                        self._publish_grid_read_failure(
                            error, checked_at, failed_at, started, previously_available
                        )
                        logger.warning(
                            "Deye acquisition failed; current measurements are unavailable."
                        )
                    if queue is not None:
                        self._queue_notices(queue, notices, started, edits)
                    await self._wait_for_next_read(started + _POLL_SECONDS, queue)
        finally:
            try:
                await self._client.close()
            except Exception:  # noqa: BLE001 - preserve independent shutdown
                logger.error("Deye transport cleanup failed.")
