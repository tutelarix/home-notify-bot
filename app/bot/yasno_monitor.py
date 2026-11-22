"""
Coordinate bounded source refreshes, reminder decisions and durable delivery.
"""

import asyncio
import hashlib
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

import httpx

from app.bot.delivery import DeliveryPolicy, deliver_many
from app.bot.yasno_formatting import (
    format_group_change_pages,
    format_notification,
    format_schedule_change_pages,
    message_text_length,
)
from app.bot.yasno_history import History
from app.bot.yasno_status import StatusSnapshot
from app.core.config import YasnoConfig
from app.schedules.yasno import Address, Snapshot, SourceError, YasnoClient
from app.schedules.yasno_models import DaySchedule
from app.schedules.yasno_planner import Notification, Planner
from app.utils.logging import LOGGER_NAME

_TICK_SECONDS = 1
_MIN_WAIT_SECONDS = 0.001
_SHUTDOWN_SECONDS = 35
_DELIVERY_POLICY = DeliveryPolicy(
    "YASNO notification", request_timeout_seconds=12, retry_unconfirmed=False
)
_LOGGER = logging.getLogger(LOGGER_NAME)
_STATE_NOTIFICATION_KEYS = {
    "EmergencyShutdowns": "schedule.emergency",
    "ScheduleApplies": "schedule.resumed",
    "NoOutages": "schedule.no_outages",
}


class Monitor:
    """
    Own one refresh task and a serialized decision/delivery loop.
    """

    def __init__(
        self,
        config: YasnoConfig,
        send: Callable[..., Awaitable[object]],
        *,
        recipient_ids: tuple[int, ...],
        max_text_length: int,
        source_zone: ZoneInfo,
        time_zone: ZoneInfo | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """
        Configure resources without opening files or making network requests.

        :param config: Validated schedule-source configuration.
        :param send: Notification sender.
        :param recipient_ids: Independently configured notification recipients.
        :param max_text_length: Maximum visible characters accepted by the sender.
        :param source_zone: Zone used for the YASNO calendar and slot boundaries.
        :param time_zone: Display zone for timestamps, defaulting to the source zone.
        :param client: Optional externally owned HTTP client for offline tests.
        """
        self._config = config
        self._source_zone = source_zone
        self._time_zone = time_zone if time_zone is not None else source_zone
        self._recipient_ids = recipient_ids
        self._max_text_length = max_text_length
        self._send = send
        self._client = client
        self._owns_client = client is None
        self._task: asyncio.Task[None] | None = None
        self._history: History | None = None
        self._deliveries: set[asyncio.Task[None]] = set()
        self._storage_failed = False
        self._status = StatusSnapshot()

    @property
    def status(self) -> StatusSnapshot:
        """
        Read one immutable in-memory view without waiting for acquisition.

        :return: Most recently published monitor evidence.
        """
        return self._status

    def start(self) -> None:
        """
        Start one monitor without blocking bot command handling.
        """
        if self._task is None:
            self._status = StatusSnapshot()
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """
        Cancel background work within the shutdown budget and close resources.
        """
        if self._task is not None:
            self._task.cancel()
            try:
                async with asyncio.timeout(_SHUTDOWN_SECONDS):
                    await self._task
            except asyncio.CancelledError, TimeoutError:
                pass
            self._task = None
            self._status = replace(self._status, unavailable=True)

    async def _deliver(self, messages: tuple[Notification, ...]) -> None:
        history = self._history
        if history is None:
            return
        render = partial(
            format_notification,
            source_zone=self._source_zone,
            time_zone=self._time_zone,
        )
        for message in messages:
            identity = message.identity
            scope = hashlib.sha256(
                f"{self._config.street}:{self._config.house}".encode()
            ).hexdigest()
            dated_change = message.key in (
                "schedule.changed",
                "schedule.tomorrow",
                "schedule.group_changed",
            )
            if message.key in (
                "schedule.emergency",
                "schedule.resumed",
                "schedule.no_outages",
            ):
                identity = message.values.get(
                    "state_identity"
                ) or history.notification_identity(
                    scope + ":state",
                    message.key + ":" + message.values.get("group", ""),
                )
            elif dated_change:
                identity = history.notification_identity(
                    scope + ":change:" + message.values.get("date", ""),
                    message.identity
                    if message.key == "schedule.group_changed"
                    else message.values["revision"],
                )
            text = (
                render(message)
                if dated_change or message.key == "schedule.resumed"
                else None
            )
            includes_tomorrow = message.values.get("tomorrow_status") in (
                "ScheduleApplies",
                "NoOutages",
            )
            if (
                message.key == "schedule.resumed"
                and text is not None
                and message_text_length(text) > self._max_text_length
            ):
                # Leave tomorrow's own notification eligible for delivery.
                includes_tomorrow = False
                text = render(replace(message, days=message.days[:1]))
                if message_text_length(text) > self._max_text_length:
                    text = render(replace(message, days=()))
            state_covers: tuple[str, ...] = ()
            if message.key == "schedule.group_changed":
                state_key = _STATE_NOTIFICATION_KEYS.get(message.values["today_status"])
                if state_key is not None:
                    state_identity = message.values.get(
                        "state_identity"
                    ) or history.notification_identity(
                        scope + ":state", state_key + ":" + message.values["group"]
                    )
                    state_covers = (state_identity,)
            tomorrow_covers: tuple[str, ...] = ()
            if includes_tomorrow and message.key in (
                "schedule.group_changed",
                "schedule.resumed",
            ):
                tomorrow_identity = history.notification_identity(
                    scope + ":change:" + message.values["tomorrow_date"],
                    message.values["tomorrow_revision"],
                )
                tomorrow_covers = (tomorrow_identity,)
            if (
                dated_change
                and text is not None
                and message_text_length(text) > self._max_text_length
            ):
                if message.key == "schedule.group_changed":
                    today_pages, tomorrow_pages = format_group_change_pages(
                        message,
                        max_text_length=self._max_text_length,
                        source_zone=self._source_zone,
                        time_zone=self._time_zone,
                    )
                    pages = today_pages + tomorrow_pages
                else:
                    # Pending reminders keep their own claims on a split schedule.
                    pages = format_schedule_change_pages(
                        message,
                        max_text_length=self._max_text_length,
                        source_zone=self._source_zone,
                        time_zone=self._time_zone,
                    )
                for number, page in enumerate(pages, start=1):
                    part = identity if number == 1 else f"{identity}:part:{number}"
                    covers = state_covers if number == 1 else ()
                    if number == len(pages):
                        covers += tomorrow_covers
                    await self._deliver_part(history, part, page, covers=covers)
                continue
            await self._deliver_part(
                history,
                identity,
                text if text is not None else partial(render, message),
                covers=message.covers + state_covers + tomorrow_covers,
            )

    async def _deliver_part(
        self,
        history: History,
        identity: str,
        text: str | Callable[[], str],
        *,
        covers: tuple[str, ...],
    ) -> None:
        recipients = tuple(
            recipient
            for recipient in self._recipient_ids
            if history.claim(identity, recipient, covers=covers)
        )
        if not recipients:
            return
        if callable(text):
            text = text()
        results = await deliver_many(
            recipients,
            partial(self._send, text=text, parse_mode="HTML"),
            policy=_DELIVERY_POLICY,
        )
        for recipient, result in results.items():
            history.finish(identity, recipient, result)

    async def _dispatch(self, messages: tuple[Notification, ...]) -> None:
        try:
            await self._deliver(messages)
        except Exception as error:  # noqa: BLE001 - isolate background delivery failures
            self._storage_failed = True
            reason = (
                "notification history is unavailable"
                if isinstance(error, sqlite3.Error)
                else "unexpected failure"
            )
            self._mark_unavailable(f"Schedule delivery stopped: {reason}.")

    def _mark_unavailable(self, message: str) -> None:
        self._status = replace(self._status, unavailable=True)
        _LOGGER.error(message)

    def _enqueue(self, messages: tuple[Notification, ...]) -> None:
        if messages:
            task = asyncio.create_task(self._dispatch(messages))
            self._deliveries.add(task)
            task.add_done_callback(self._deliveries.discard)

    def _publish_status(
        self,
        snapshot: Snapshot,
        now: datetime,
        *,
        current_valid: bool,
        previous_day: DaySchedule | None,
    ) -> None:
        today = now.astimezone(self._source_zone).date()
        tomorrow = today + timedelta(days=1)
        prior_days = (
            {day.day: day for day in self._status.days if day.day >= today}
            if self._status.group == snapshot.group
            else {}
        )
        for day in (snapshot.today, snapshot.tomorrow):
            if day is not None:
                prior_days[day.day] = day
        self._status = StatusSnapshot(
            group=snapshot.group,
            days=tuple(prior_days.values()),
            checked_at=now,
            successful_at=now
            if not snapshot.issues and current_valid
            else self._status.successful_at,
            failed=bool(snapshot.issues) or not current_valid,
            emergency=self._status.emergency,
            confirmed_today=today if current_valid else None,
            confirmed_tomorrow=(
                tomorrow
                if snapshot.tomorrow is not None
                and snapshot.tomorrow.day == tomorrow
                and "tomorrow" not in snapshot.issues
                else None
            ),
            previous_day=previous_day,
        )

    def _apply_snapshot(
        self,
        snapshot: Snapshot,
        planner: Planner,
        history: History,
        marker: str,
        *,
        now: datetime,
        elapsed: float,
    ) -> None:
        snapshot, messages = planner.reconcile(snapshot, now=now, elapsed=elapsed)
        current_valid = (
            snapshot.today is not None and "regressing_state" not in snapshot.issues
        )
        self._publish_status(
            snapshot,
            now,
            current_valid=current_valid,
            previous_day=planner.confirmed_previous_day(
                now.astimezone(self._source_zone).date()
            ),
        )
        self._status = replace(self._status, emergency=planner.emergency)
        if not current_valid:
            self._enqueue(messages)
            _LOGGER.warning(
                "YASNO refresh failed (category=%s, next_check_seconds=%s).",
                "regressing_data"
                if "regressing_today" in snapshot.issues
                or "regressing_state" in snapshot.issues
                else "invalid_current_date",
                planner.next_refresh_seconds,
            )
            return
        if snapshot.issues:
            _LOGGER.warning(
                "YASNO refresh failed (category=partial_data, next_check_seconds=%s).",
                planner.next_refresh_seconds,
            )
        state_value = "true" if planner.emergency else "false"
        state_key = _STATE_NOTIFICATION_KEYS.get(
            snapshot.today.status.value if snapshot.today is not None else ""
        )
        if state_key is None:
            history.set_marker(marker, state_value)
        else:
            scope = hashlib.sha256(
                f"{self._config.street}:{self._config.house}".encode()
            ).hexdigest()
            # Persist observation and identity before creating delivery tasks.
            state_identity = history.notification_identity(
                scope + ":state",
                state_key + ":" + snapshot.group,
                state_marker=(marker, state_value),
            )
            messages = tuple(
                replace(
                    message, values={**message.values, "state_identity": state_identity}
                )
                if message.key
                in (*_STATE_NOTIFICATION_KEYS.values(), "schedule.group_changed")
                else message
                for message in messages
            )
        self._enqueue(messages)

    def _source_failed(
        self, error: SourceError, planner: Planner, *, now: datetime, elapsed: float
    ) -> float:
        if error.resolved_group is not None:
            planner.resolve_group(error.resolved_group)
            if self._status.group != error.resolved_group:
                self._status = replace(
                    self._status, group=error.resolved_group, days=(), previous_day=None
                )
        self._status = replace(
            self._status,
            checked_at=now,
            failed=True,
            confirmed_today=None,
            confirmed_tomorrow=None,
        )
        planner.failed(now=now, elapsed=elapsed)
        delay = max(planner.next_refresh_seconds, error.retry_after or 0)
        _LOGGER.warning(
            "YASNO refresh failed (category=%s, http_status=%s, next_check_seconds=%s).",
            error.category,
            error.status_code,
            delay,
        )
        return elapsed + delay

    async def _close_resources(
        self, client: httpx.AsyncClient, refresh: asyncio.Task[Snapshot] | None
    ) -> None:
        if refresh is not None:
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)
        for task in tuple(self._deliveries):
            task.cancel()
        await asyncio.gather(*self._deliveries, return_exceptions=True)
        if self._history is not None:
            self._history.close()
            self._history = None
        if self._owns_client:
            await client.aclose()

    async def _run(self) -> None:
        client = self._client or httpx.AsyncClient()
        refresh: asyncio.Task[Snapshot] | None = None
        try:
            path = self._config.history_path
            history = History(path)
            self._history = history
            namespace = hashlib.sha256(
                f"Київ:{self._config.street}:{self._config.house}".encode()
            ).hexdigest()
            marker = namespace + ":emergency"
            planner = Planner(
                namespace,
                source_zone=self._source_zone,
                emergency=history.marker(marker) == "true",
            )
            source = YasnoClient(client)
            loop = asyncio.get_running_loop()
            next_refresh = loop.time()
            while not self._storage_failed:
                now = datetime.now(UTC).replace(microsecond=0)
                elapsed = loop.time()
                if refresh is None and elapsed >= next_refresh:
                    refresh = asyncio.create_task(
                        source.fetch(
                            Address(self._config.street, self._config.house),
                            now=now,
                            source_zone=self._source_zone,
                        )
                    )
                if refresh is not None and refresh.done():
                    next_refresh = elapsed + planner.next_refresh_seconds
                    try:
                        snapshot = refresh.result()
                        self._apply_snapshot(
                            snapshot, planner, history, marker, now=now, elapsed=elapsed
                        )
                    except SourceError as error:
                        next_refresh = self._source_failed(
                            error, planner, now=now, elapsed=elapsed
                        )
                    finally:
                        refresh = None
                self._enqueue(planner.health(elapsed=elapsed))
                self._enqueue(planner.due(now=now))
                deadline = planner.next_due(now=now)
                delay = float(_TICK_SECONDS)
                if deadline is not None:
                    delay = min(
                        delay,
                        max(
                            _MIN_WAIT_SECONDS,
                            (deadline - datetime.now(UTC)).total_seconds(),
                        ),
                    )
                await asyncio.sleep(delay)
        except Exception as error:  # noqa: BLE001 - preserve bot commands on monitor failure
            reason = (
                "notification history is unavailable"
                if isinstance(error, (sqlite3.Error, OSError))
                else "unexpected failure"
            )
            self._mark_unavailable(
                f"Schedule monitoring stopped: {reason}. Bot commands remain available."
            )
        finally:
            await self._close_resources(client, refresh)
