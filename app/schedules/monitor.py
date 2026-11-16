"""
Coordinate bounded source refreshes, reminder decisions and durable delivery.
"""

import asyncio
import hashlib
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from zoneinfo import ZoneInfo

import httpx

from app.bot.delivery import deliver_many
from app.core.config import Config
from app.i18n.messages import translate
from app.schedules.history import History
from app.schedules.planner import Notification, Planner
from app.schedules.status import StatusSnapshot
from app.schedules.yasno import Address, Snapshot, SourceError, YasnoClient
from app.utils.logging import LOGGER_NAME

_TICK_SECONDS = 1
_MIN_WAIT_SECONDS = 0.001
_SHUTDOWN_SECONDS = 35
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
        config: Config,
        send: Callable[..., Awaitable[object]],
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """
        Configure resources without opening files or making network requests.

        :param config: Validated household and recipient configuration.
        :param send: Telegram message sender.
        :param client: Optional externally owned HTTP client for offline tests.
        """
        self._config = config
        self._send = send
        self._client = client
        self._owns_client = client is None
        self._task: asyncio.Task[None] | None = None
        self._history: History | None = None
        self._deliveries: set[asyncio.Task[None]] = set()
        self._storage_failed = False
        self._status = StatusSnapshot()
        self._last_group: str | None = None
        self._last_updated: datetime | None = None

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
            self._last_group = None
            self._last_updated = None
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

    async def _deliver(self, messages: tuple[Notification, ...]) -> None:
        history = self._history
        if history is None:
            return
        for message in messages:
            identity = message.identity
            scope = hashlib.sha256(
                f"{self._config.yasno_street}:{self._config.yasno_house}".encode()
            ).hexdigest()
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
            elif message.key in (
                "schedule.changed",
                "schedule.tomorrow",
                "schedule.group_changed",
            ):
                identity = history.notification_identity(
                    scope + ":change:" + message.values.get("date", ""),
                    message.identity
                    if message.key == "schedule.group_changed"
                    else message.values["revision"],
                )
            covered = message.covers
            if message.key == "schedule.group_changed":
                state_key = _STATE_NOTIFICATION_KEYS.get(message.values["today_status"])
                if state_key is not None:
                    state_identity = message.values.get(
                        "state_identity"
                    ) or history.notification_identity(
                        scope + ":state", state_key + ":" + message.values["group"]
                    )
                    covered += (state_identity,)
            if message.key == "schedule.group_changed" and message.values[
                "tomorrow_status"
            ] in ("ScheduleApplies", "NoOutages"):
                tomorrow_identity = history.notification_identity(
                    scope + ":change:" + message.values["tomorrow_date"],
                    message.values["tomorrow_revision"],
                )
                covered += (tomorrow_identity,)
            recipients = tuple(
                recipient
                for recipient in self._config.allowed_telegram_user_ids
                if history.claim(identity, recipient, covers=covered)
            )
            if not recipients:
                continue
            values = dict(message.values)
            if "kind" in values:
                values["kind"] = translate("schedule.kind." + values["kind"])
            if message.key == "schedule.group_changed":
                for prefix, field in (
                    ("today", "intervals"),
                    ("tomorrow", "tomorrow_intervals"),
                ):
                    status = values[prefix + "_status"]
                    key = {
                        "WaitingForSchedule": "status.waiting_tomorrow"
                        if prefix == "tomorrow"
                        else "status.waiting",
                        "NoOutages": "status.no_outages",
                        "EmergencyShutdowns": "status.emergency",
                    }.get(status)
                    if status == "ScheduleApplies" and values[field] == "—":
                        key = "status.empty"
                    if status not in (
                        "ScheduleApplies",
                        "WaitingForSchedule",
                        "NoOutages",
                        "EmergencyShutdowns",
                    ):
                        key = "status.unknown"
                    if key:
                        values[field] = translate(key)
            text = translate(message.key).format(**values)
            for included in message.included:
                event_values = dict(included.values)
                event_values["kind"] = translate(
                    "schedule.kind." + event_values["kind"]
                )
                text += "\n" + translate(included.key).format(**event_values)
            if message.stale or any(item.stale for item in message.included):
                text += "\n" + translate("schedule.stale")
            results = await deliver_many(recipients, partial(self._send, text=text))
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
        self, snapshot: Snapshot, now: datetime, *, current_valid: bool
    ) -> None:
        prior_days = (
            {
                day.day: day
                for day in self._status.days
                if day.day >= now.astimezone(ZoneInfo("Europe/Kyiv")).date()
            }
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
            failed=bool(snapshot.issues),
            emergency=self._status.emergency,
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
        regressing = (
            self._last_group == snapshot.group
            and self._last_updated is not None
            and snapshot.updated_at < self._last_updated
        )
        current_valid = (
            snapshot.today is not None
            and snapshot.today.day == now.astimezone(ZoneInfo("Europe/Kyiv")).date()
        )
        if not regressing:
            self._publish_status(snapshot, now, current_valid=current_valid)
        if not current_valid:
            planner.failed(now=now, elapsed=elapsed)
            self._enqueue(planner.update(snapshot, now=now))
            raise SourceError("invalid_current_date")
        if regressing:
            raise SourceError("regressing_data")
        self._last_group, self._last_updated = snapshot.group, snapshot.updated_at
        if snapshot.issues:
            planner.failed(now=now, elapsed=elapsed)
            _LOGGER.warning(
                "YASNO refresh failed (category=partial_data, next_check_seconds=%s).",
                planner.next_refresh_seconds,
            )
        messages = planner.update(snapshot, now=now)
        self._status = replace(self._status, emergency=planner.emergency)
        state_value = "true" if planner.emergency else "false"
        state_key = _STATE_NOTIFICATION_KEYS.get(
            snapshot.today.status.value if snapshot.today is not None else ""
        )
        if state_key is None:
            history.set_marker(marker, state_value)
        else:
            scope = hashlib.sha256(
                f"{self._config.yasno_street}:{self._config.yasno_house}".encode()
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
                    self._status, group=error.resolved_group, days=()
                )
        self._status = replace(self._status, checked_at=now, failed=True)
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
            path = self._config.notification_history_path
            if path is None:
                return
            history = History(path)
            self._history = history
            namespace = hashlib.sha256(
                f"Київ:{self._config.yasno_street}:{self._config.yasno_house}".encode()
            ).hexdigest()
            marker = namespace + ":emergency"
            planner = Planner(namespace, emergency=history.marker(marker) == "true")
            source = YasnoClient(client)
            loop = asyncio.get_running_loop()
            next_refresh = loop.time()
            while not self._storage_failed:
                now = datetime.now(UTC).replace(microsecond=0)
                elapsed = loop.time()
                if refresh is None and elapsed >= next_refresh:
                    refresh = asyncio.create_task(
                        source.fetch(
                            Address(
                                self._config.yasno_street, self._config.yasno_house
                            ),
                            now=now,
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
