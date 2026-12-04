"""
Connect recorder events to independent and editable Telegram notifications.
"""

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import aclosing, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from shutil import which
from time import monotonic
from zoneinfo import ZoneInfo

import httpx
from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from telegram.constants import MessageLimit

from app.bot.delivery import DeliveryPolicy, DeliveryResult, DeliveryStatus, deliver
from app.bot.hikvision_formatting import camera_message_length, format_camera_message
from app.bot.hikvision_obstruction import HikvisionObstructions
from app.core.config import HikvisionConfig
from app.hikvision.hikvision_archive import (
    ArchiveCollage,
    ArchiveFailure,
    ArchiveTimings,
    HikvisionArchive,
)
from app.hikvision.hikvision_client import (
    HikvisionClient,
    HikvisionError,
    RecorderAuth,
    RecorderTransport,
)
from app.hikvision.hikvision_models import CameraEvent, EventKind, ObstructionRecovery
from app.i18n.messages import translate
from app.utils.logging import LOGGER_NAME

_WINDOW_SECONDS = 10
_HALL_CHANNEL_ID = 3
_HALL_ARCHIVE_TRACK_ID = 301
_HALL_RECORDER_ZONE = ZoneInfo("Europe/Kyiv")
_NAME_REFRESH_ATTEMPTS = 2
_NAME_RETRY_SECONDS = 10
_LIVE_CATALOG_ATTEMPTS = 2
_WINDOW_RETENTION_SECONDS = 5 * 60
_ARCHIVE_RETRY_SECONDS = 30
_SLOW_COLLAGE_SECONDS = 30
_TELEGRAM_ATTEMPT_TIMEOUT_SECONDS = 12
_TELEGRAM_RESPONSE_TIMEOUT_SECONDS = 10
_LOGGER = logging.getLogger(LOGGER_NAME)


def _log_context(event: CameraEvent) -> str:
    return f"channel=D{event.channel_id}, event={event.occurred_at.isoformat()}"


def _delivery_policy(operation: str, context: str) -> DeliveryPolicy:
    return DeliveryPolicy(
        f"Hikvision {operation} ({context})",
        _TELEGRAM_ATTEMPT_TIMEOUT_SECONDS,
        retry_unconfirmed=False,
    )


@dataclass
class _Recipient:
    message_id: int | None = None
    revision: int = 0
    task: asyncio.Task[None] | None = None
    finished: bool = False
    photo_status: DeliveryStatus | None = None
    last_text: str | None = None
    last_keyboard: InlineKeyboardMarkup | None = None
    photo_edit_seconds: float = 0.0

    @contextmanager
    def measure_photo_request(self) -> Iterator[None]:
        started_at = monotonic()
        try:
            yield
        finally:
            self.photo_edit_seconds += monotonic() - started_at


@dataclass(frozen=True)
class _CollageTiming:
    attempts: tuple[ArchiveTimings, ...]
    started_at: float
    ready_at: float
    retry_wait_seconds: float


@dataclass
class _Window:
    name: str | None
    events: list[CameraEvent]
    observed_at: float
    recipients: dict[int, _Recipient] = field(default_factory=dict)
    revision: int = 1
    archive_started: bool = False
    collage: ArchiveCollage | None = None
    collage_expires_at: float | None = None
    collage_expiry: asyncio.Task[None] | None = field(default=None, repr=False)
    frame_times: tuple[datetime, ...] | None = None
    collage_timing: _CollageTiming | None = None
    slow_collage_logged: bool = False
    named_at: datetime | None = None
    stream_generation: int = 0
    recording_url: str | None = None
    live_url: str | None = None
    live_lookup_attempts: int = 0
    live_lookup: asyncio.Task[None] | None = field(default=None, repr=False)
    live_lookup_refreshes: bool = False
    live_lookup_retry_requested: bool = False
    recovery: ObstructionRecovery | None = None

    @property
    def viewer_keyboard(self) -> InlineKeyboardMarkup | None:
        buttons = [
            InlineKeyboardButton(translate(key), url=url)
            for key, url in (
                ("hikvision.viewer.recording", self.recording_url),
                ("hikvision.viewer.live", self.live_url),
            )
            if url is not None
        ]
        return InlineKeyboardMarkup([buttons]) if buttons else None

    @property
    def camera_label(self) -> str:
        return self.name or f"D{self.events[0].channel_id}"

    @property
    def is_hall(self) -> bool:
        return (
            self.events[0].channel_id == _HALL_CHANNEL_ID
            and self.name is not None
            and self.name.casefold() == "hall"
        )

    def includes(self, event: CameraEvent) -> bool:
        if EventKind.OBSTRUCTION in (event.kind, self.events[0].kind):
            return False
        if (
            (self.named_at is not None or self.frame_times is not None)
            and event.channel_name is not None
            and event.channel_name.casefold() != self.camera_label.casefold()
        ):
            return False
        delta = event.occurred_at.astimezone(UTC) - self.events[
            0
        ].occurred_at.astimezone(UTC)
        return 0 <= delta.total_seconds() < _WINDOW_SECONDS


class HikvisionMonitor:
    """
    Keep one event stream and route each edit to the original camera message.
    """

    def __init__(
        self,
        config: HikvisionConfig,
        bot: Bot,
        *,
        recipient_ids: tuple[int, ...],
        time_zone: ZoneInfo,
        register_recording: Callable[[CameraEvent], str | None] | None = None,
        register_live: Callable[[CameraEvent], str | None] | None = None,
        wait_for_live: Callable[[CameraEvent], Awaitable[str | None]] | None = None,
        ffmpeg_slots: asyncio.Semaphore | None = None,
        archive_enabled: bool = True,
    ) -> None:
        self._config = config
        self._bot = bot
        self._recipient_ids = recipient_ids
        self._time_zone = time_zone
        self._register_recording = register_recording
        self._register_live = register_live
        self._wait_for_live = wait_for_live
        self._ffmpeg_slots = ffmpeg_slots
        self._archive_enabled = archive_enabled
        self._windows: dict[int, deque[_Window]] = {}
        self._names: dict[int, str] = {}
        self._previous_stream_cameras: dict[int, tuple[str, datetime | None]] = {}
        self._latest_event_times: dict[int, datetime] = {}
        self._explicitly_named_channels: set[int] = set()
        self._name_changed_at: dict[int, datetime] = {}
        self._stream_generation = 0
        self._channel_resumed_at: dict[int, datetime] = {}
        self._work: set[asyncio.Task[None]] = set()
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    def start(self) -> None:
        """
        Start Hikvision in the background.
        """
        if self._task is None:
            self._stopping = False
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """
        Stop the reader and cancel in-flight work before Telegram shuts down.
        """
        self._stopping = True
        tasks = list(self._work)
        if self._task is not None:
            tasks.append(self._task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._task = None
        self._windows.clear()
        self._names.clear()
        self._previous_stream_cameras.clear()
        self._latest_event_times.clear()
        self._explicitly_named_channels.clear()
        self._name_changed_at.clear()
        self._channel_resumed_at.clear()
        self._stream_generation = 0

    async def _run(self) -> None:
        ffmpeg = which("ffmpeg") if self._archive_enabled else None
        try:
            async with self._http() as http, self._http() as archive_http:
                client = HikvisionClient(http)
                archive = (
                    HikvisionArchive(
                        archive_http,
                        ffmpeg,
                        recorder_zone=_HALL_RECORDER_ZONE,
                        ffmpeg_slots=self._ffmpeg_slots,
                    )
                    if ffmpeg
                    else None
                )
                names_requested = asyncio.Event()
                names_requested.set()
                reconnecting = False

                def stream_failed(error: HikvisionError) -> None:
                    nonlocal reconnecting
                    self._stream_failed(error)
                    if not reconnecting:
                        reconnecting = True
                        self._stream_generation += 1
                        self._previous_stream_cameras.update(
                            (channel, (name, self._latest_event_times.get(channel)))
                            for channel, name in self._names.items()
                        )
                        self._names.clear()
                        self._explicitly_named_channels.clear()
                        self._channel_resumed_at.clear()
                        names_requested.clear()

                names = asyncio.create_task(
                    self._refresh_names(client, archive, names_requested)
                )
                obstructions = HikvisionObstructions(
                    client, partial(self._open_obstruction, archive, names_requested)
                )
                journal = asyncio.create_task(obstructions.run())
                self._track(journal)
                try:
                    async with aclosing(
                        client.watch(
                            on_failure=stream_failed, include_obstructions=True
                        )
                    ) as events:
                        async for event in events:
                            if reconnecting:
                                reconnecting = False
                                names_requested.set()
                            if event.kind is EventKind.OBSTRUCTION:
                                self._learn_obstruction_name(event, archive)
                                self._retry_obstruction_live(event)
                                obstructions.observe(event)
                            else:
                                self._observe(event, archive, names_requested)
                finally:
                    names.cancel()
                    journal.cancel()
                    await asyncio.gather(names, journal, return_exceptions=True)
        except Exception:  # noqa: BLE001 - keep recorder failures independent and sanitized
            _LOGGER.error(
                "Hikvision monitoring stopped. Other bot functions remain available."
            )

    def _http(self) -> httpx.AsyncClient:
        recorder = self._config.recorder
        return httpx.AsyncClient(
            base_url=recorder.address,
            auth=RecorderAuth(recorder.username, self._config.password),
            trust_env=False,
            transport=RecorderTransport(trust_env=False),
            headers={"Accept-Encoding": "identity"},
        )

    @staticmethod
    def _stream_failed(error: HikvisionError) -> None:
        if error.status_code is None:
            _LOGGER.warning("Hikvision event stream interrupted. %s", error)
        else:
            _LOGGER.warning(
                "Hikvision event stream interrupted (HTTP %s).", error.status_code
            )

    async def _refresh_names(
        self,
        client: HikvisionClient,
        archive: HikvisionArchive | None,
        requested: asyncio.Event,
    ) -> None:
        while not self._stopping:
            await requested.wait()
            if not requested.is_set():
                continue
            generation = self._stream_generation
            for _ in range(_NAME_REFRESH_ATTEMPTS):
                if self._stopping:
                    return
                if generation != self._stream_generation:
                    break
                requested.clear()
                self._expire_windows(monotonic())
                missing_before = self._missing_names()
                try:
                    names = await client.camera_names()
                except HikvisionError as error:
                    _LOGGER.warning("Hikvision camera names unavailable. %s", error)
                    names = {}
                if self._stopping:
                    return
                if generation != self._stream_generation:
                    await asyncio.sleep(_NAME_RETRY_SECONDS)
                    break
                self._expire_windows(monotonic())
                for channel, name in names.items():
                    if channel not in self._explicitly_named_channels:
                        self._apply_name(channel, name, archive)

                missing = self._missing_names()
                # Keep demand that arrived mid-request for a newly observed channel.
                if not missing - missing_before:
                    requested.clear()
                await asyncio.sleep(_NAME_RETRY_SECONDS)
                self._expire_windows(monotonic())
                if missing.isdisjoint(self._missing_names()):
                    break

    def _missing_names(self) -> set[int]:
        return {
            channel
            for channel, windows in self._windows.items()
            if channel not in self._names
            and any(
                window.stream_generation == self._stream_generation
                for window in windows
            )
        }

    def _expire_windows(self, now: float) -> None:
        cutoff = now - _WINDOW_RETENTION_SECONDS
        for channel, windows in list(self._windows.items()):
            while windows and windows[0].observed_at < cutoff:
                windows.popleft()
            if not windows:
                del self._windows[channel]

    def _apply_name(
        self, channel: int, name: str, archive: HikvisionArchive | None
    ) -> None:
        self._names[channel] = name
        for window in self._windows.get(channel, ()):
            if (
                window.name is None
                and window.stream_generation == self._stream_generation
            ):
                window.name = name
                window.revision += 1
                self._schedule_live_lookup(window, refresh=False)
                self._schedule_deliveries(window)
                self._schedule_collage(window, archive)

    def _observe(
        self,
        event: CameraEvent,
        archive: HikvisionArchive | None,
        names_requested: asyncio.Event,
    ) -> _Window:
        observed = monotonic()
        self._expire_windows(observed)
        event_time = event.occurred_at.astimezone(UTC)
        channel = event.channel_id
        recent = self._windows.get(channel)
        if recent is None:
            recent = deque()
            self._windows[channel] = recent
        cached_name = self._names.get(channel)
        previous_stream_name, previous_stream_observed_at = (
            self._previous_stream_cameras.get(channel, (None, None))
        )
        named_at = self._name_changed_at.get(channel)
        # A different name from the camera list has no event timestamp. Only
        # use it to distinguish events that predate a known old-camera event.
        predates_replacement = (
            previous_stream_observed_at is not None
            and event_time < previous_stream_observed_at
            and previous_stream_name is not None
            and cached_name is not None
            and previous_stream_name.casefold() != cached_name.casefold()
        )
        precedes_cached_name = predates_replacement or (
            named_at is not None and event_time < named_at
        )
        historical_unnamed = event.channel_name is None and precedes_cached_name
        # The cached name may refer to a camera that took over later.
        name = None if historical_unnamed else (event.channel_name or cached_name)

        def same_camera(entry: _Window) -> bool:
            if name is None or entry.name is None:
                return False
            if entry.stream_generation != self._stream_generation:
                return name == entry.name
            return name.casefold() == entry.name.casefold()

        latest_at = self._latest_event_times.get(channel, event_time)
        resumed_at = self._channel_resumed_at.get(channel, latest_at)
        previous_stream = False
        if self._stream_generation:
            agrees_with_current_name = (
                cached_name is not None
                and name is not None
                and name.casefold() == cached_name.casefold()
            )
            confirms_new_window = any(
                entry.stream_generation == self._stream_generation
                and entry.name is None
                and entry.includes(event)
                for entry in recent
            )
            # A buffered event from an older window must not replace the
            # current connection's name. An eligible unnamed window can gain
            # its name directly from an event while the lookup is pending.
            previous_stream = (
                event.channel_name is not None
                and not agrees_with_current_name
                and not confirms_new_window
                and (
                    event_time < resumed_at
                    or any(
                        entry.stream_generation != self._stream_generation
                        and same_camera(entry)
                        and entry.includes(event)
                        for entry in recent
                    )
                )
            )
            if not previous_stream:
                self._channel_resumed_at.setdefault(channel, max(event_time, latest_at))
        latest = event_time >= latest_at
        if latest and not previous_stream:
            self._latest_event_times[channel] = event_time
        if (
            not previous_stream
            and event.channel_name is not None
            and (latest or cached_name is None)
        ):
            previous_name = cached_name
            if channel not in self._explicitly_named_channels:
                previous_name = previous_stream_name or cached_name
            if (
                previous_name is not None
                and event.channel_name.casefold() != previous_name.casefold()
            ):
                self._name_changed_at[channel] = event_time
            self._explicitly_named_channels.add(channel)
            self._apply_name(channel, event.channel_name, archive)

        def matches(entry: _Window) -> bool:
            if not entry.includes(event):
                return False
            current = entry.stream_generation == self._stream_generation
            if not current:
                return (
                    same_camera(entry)
                    or historical_unnamed
                    or (entry.name is None and precedes_cached_name)
                )
            if previous_stream:
                return False
            if name is None or entry.name is None or same_camera(entry):
                return True
            # A late explicit name can still correct an inferred historical label.
            return event.channel_name is not None and not latest

        window = max(
            (entry for entry in recent if matches(entry)),
            key=lambda entry: (
                same_camera(entry),
                entry.stream_generation,
                entry.events[0].occurred_at.astimezone(UTC),
            ),
            default=None,
        )
        if window is None:
            window = _Window(
                name,
                [event],
                observed,
                {chat_id: _Recipient() for chat_id in self._recipient_ids},
                named_at=event_time if event.channel_name is not None else None,
                stream_generation=self._stream_generation - 1
                if previous_stream or historical_unnamed
                else self._stream_generation,
            )
            if self._register_recording is not None and not (
                previous_stream or historical_unnamed
            ):
                window.recording_url = self._register_recording(event)
            recent.append(window)
        else:
            window.events.append(event)
            if (
                window.frame_times is None
                and event.channel_name is not None
                and (window.named_at is None or event_time >= window.named_at)
            ):
                window.name = event.channel_name
                window.named_at = event_time
            window.revision += 1
        self._schedule_live_lookup(window)
        self._schedule_deliveries(window)
        self._schedule_collage(window, archive)
        if not previous_stream and channel not in self._names:
            names_requested.set()
        return window

    def _open_obstruction(
        self,
        archive: HikvisionArchive | None,
        names_requested: asyncio.Event,
        event: CameraEvent,
    ) -> Callable[[ObstructionRecovery | None], None]:
        window = self._observe(event, archive, names_requested)

        def recover(recovery: ObstructionRecovery | None) -> None:
            window.recovery = recovery
            window.revision += 1
            self._schedule_deliveries(window)

        return recover

    def _learn_obstruction_name(
        self, event: CameraEvent, archive: HikvisionArchive | None
    ) -> None:
        channel = event.channel_id
        if event.channel_name is None or channel in self._names:
            return
        self._expire_windows(monotonic())
        if any(
            window.name is None
            and window.stream_generation == self._stream_generation
            and window.events[0].kind is EventKind.OBSTRUCTION
            and window.events[0].occurred_at.astimezone(UTC)
            <= event.occurred_at.astimezone(UTC)
            for window in self._windows.get(channel, ())
        ):
            self._explicitly_named_channels.add(channel)
            self._apply_name(channel, event.channel_name, archive)

    def _retry_obstruction_live(self, event: CameraEvent) -> None:
        if self._register_live is None and self._wait_for_live is None:
            return
        self._expire_windows(monotonic())
        event_time = event.occurred_at.astimezone(UTC)
        recent = self._windows.get(event.channel_id, ())
        # A journal search can open an earlier episode after a stream warning.
        window = max(
            (
                entry
                for entry in reversed(recent)
                if entry.events[0].kind is EventKind.OBSTRUCTION
                and entry.stream_generation == self._stream_generation
                and entry.events[0].occurred_at.astimezone(UTC) <= event_time
            ),
            key=lambda entry: entry.events[0].occurred_at.astimezone(UTC),
            default=None,
        )
        if (
            window is None
            or window.live_url is not None
            or (
                window.name is not None
                and event.channel_name is not None
                and window.name.casefold() != event.channel_name.casefold()
            )
        ):
            return
        self._schedule_live_lookup(window)
        if window.live_url is not None:
            window.revision += 1
            self._schedule_deliveries(window)

    def _schedule_collage(
        self, window: _Window, archive: HikvisionArchive | None
    ) -> None:
        if (
            not self._archive_enabled
            or self._stopping
            or window.archive_started
            or not window.is_hall
        ):
            return
        window.archive_started = True
        if archive is None:
            self._archive_failed(
                window.events[0], ArchiveFailure("prepare", "FFmpeg unavailable"), 0
            )
            return
        self._track(asyncio.create_task(self._fetch_collage(window, archive)))

    @staticmethod
    def _archive_failed(
        event: CameraEvent, failure: ArchiveFailure, attempts: int
    ) -> None:
        _LOGGER.warning(
            "Hikvision collage unavailable (%s, stage=%s, reason=%s, attempts=%s).",
            _log_context(event),
            failure.stage,
            failure.reason,
            attempts,
        )

    async def _fetch_collage(self, window: _Window, archive: HikvisionArchive) -> None:
        event = window.events[0]
        started_at = monotonic()
        result = await archive.collage(
            event.occurred_at, track_id=_HALL_ARCHIVE_TRACK_ID
        )
        timings = [result.timings]
        retry_wait_seconds = 0.0
        if (
            not self._stopping
            and isinstance(result, ArchiveFailure)
            and result.retryable
            and window.is_hall
        ):
            wait_started = monotonic()
            await asyncio.sleep(_ARCHIVE_RETRY_SECONDS)
            retry_wait_seconds = monotonic() - wait_started
            if not self._stopping and window.is_hall:
                result = await archive.collage(
                    event.occurred_at,
                    track_id=_HALL_ARCHIVE_TRACK_ID,
                    previous_failure=result,
                )
                timings.append(result.timings)
        if self._stopping:
            return
        if not window.is_hall:
            window.archive_started = False
            return
        if isinstance(result, ArchiveFailure):
            self._archive_failed(event, result, len(timings))
            return
        window.collage = result
        window.frame_times = result.times
        window.collage_timing = _CollageTiming(
            tuple(timings), started_at, monotonic(), retry_wait_seconds
        )
        if event.kind is EventKind.OBSTRUCTION:
            deadline = asyncio.get_running_loop().time() + _WINDOW_RETENTION_SECONDS
            window.collage_expires_at = deadline
            window.collage_expiry = asyncio.create_task(
                self._expire_collage(window, deadline)
            )
            self._track(window.collage_expiry)
        window.revision += 1
        self._schedule_deliveries(window)

    @staticmethod
    async def _expire_collage(window: _Window, deadline: float) -> None:
        await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
        window.collage = None
        window.collage_expiry = None

    @staticmethod
    def _can_upload_collage(window: _Window) -> bool:
        return window.collage is not None and (
            window.collage_expires_at is None
            or asyncio.get_running_loop().time() < window.collage_expires_at
        )

    @staticmethod
    def _log_slow_collage(
        window: _Window, confirmed_at: float, telegram_seconds: float
    ) -> None:
        timings = window.collage_timing
        total_seconds = confirmed_at - window.observed_at
        if (
            window.slow_collage_logged
            or timings is None
            or total_seconds < _SLOW_COLLAGE_SECONDS
        ):
            return
        window.slow_collage_logged = True
        _LOGGER.info(
            "Hikvision collage attached after delay "
            "(%s, total_seconds=%.3f, before_archive_seconds=%.3f, "
            "archive_seconds=%.3f, queue_seconds=%.3f, archive_wait_seconds=%.3f, "
            "download_seconds=%.3f, ffmpeg_seconds=%.3f, retry_wait_seconds=%.3f, "
            "archive_attempts=%d, delivery_wait_seconds=%.3f, telegram_seconds=%.3f).",
            _log_context(window.events[0]),
            total_seconds,
            timings.started_at - window.observed_at,
            timings.ready_at - timings.started_at,
            sum(attempt.queue_seconds for attempt in timings.attempts),
            sum(attempt.archive_wait_seconds for attempt in timings.attempts),
            sum(attempt.download_seconds for attempt in timings.attempts),
            sum(attempt.ffmpeg_seconds for attempt in timings.attempts),
            timings.retry_wait_seconds,
            len(timings.attempts),
            max(0.0, confirmed_at - timings.ready_at - telegram_seconds),
            telegram_seconds,
        )

    def _schedule_deliveries(self, window: _Window) -> None:
        if self._stopping:
            return
        for chat_id, recipient in window.recipients.items():
            if not recipient.finished and (
                recipient.task is None or recipient.task.done()
            ):
                task = asyncio.create_task(
                    self._update_recipient(window, chat_id, recipient)
                )
                recipient.task = task
                self._track(task)

    def _schedule_live_lookup(self, window: _Window, *, refresh: bool = True) -> None:
        if (
            self._stopping
            or window.live_url is not None
            or window.live_lookup_attempts >= _LIVE_CATALOG_ATTEMPTS
        ):
            return
        opening = window.events[0]
        current = window.stream_generation == self._stream_generation
        if not current and opening.channel_name is None:
            return
        pending = window.live_lookup
        if pending is not None and not pending.done():
            if not refresh:
                return
            if window.live_lookup_refreshes:
                window.live_lookup_retry_requested = True
                return
            pending.cancel()
        if opening.channel_name is None and window.name is not None:
            opening = replace(opening, channel_name=window.name)
        if refresh:
            window.live_lookup_retry_requested = False
            window.live_lookup_attempts += 1
            if self._register_live is not None:
                window.live_url = self._register_live(opening)
        if window.live_url is None and current and self._wait_for_live is not None:
            window.live_lookup_refreshes = refresh
            window.live_lookup = asyncio.create_task(
                self._complete_live_lookup(window, opening, self._wait_for_live)
            )
            self._track(window.live_lookup)

    async def _complete_live_lookup(
        self,
        window: _Window,
        opening: CameraEvent,
        wait_for_live: Callable[[CameraEvent], Awaitable[str | None]],
    ) -> None:
        deadline = window.observed_at + _WINDOW_RETENTION_SECONDS
        try:
            async with asyncio.timeout(deadline - monotonic()):
                url = await wait_for_live(opening)
                if (
                    url is not None
                    and opening.channel_name is None
                    and window.name is not None
                ):
                    opening = replace(opening, channel_name=window.name)
                    url = await wait_for_live(opening)
        except TimeoutError:
            return

        original = window.events[0]
        if (
            self._stopping
            or monotonic() >= deadline
            or (
                window.stream_generation != self._stream_generation
                and original.channel_name is None
            )
            or opening.occurred_at
            < self._name_changed_at.get(opening.channel_id, opening.occurred_at)
        ):
            return
        if url is None:
            if window.live_lookup_retry_requested:
                window.live_lookup = None
                self._schedule_live_lookup(window)
                if window.live_url is not None:
                    window.revision += 1
                    self._schedule_deliveries(window)
            return
        confirmed_name = window.name
        current_name = self._names.get(opening.channel_id)
        expected_name = opening.channel_name
        if expected_name is not None and any(
            name is not None and name.casefold() != expected_name.casefold()
            for name in (confirmed_name, current_name)
        ):
            return
        window.live_url = url
        window.revision += 1
        self._schedule_deliveries(window)

    def _track(self, task: asyncio.Task[None]) -> None:
        self._work.add(task)
        task.add_done_callback(self._delivery_done)

    def _delivery_done(self, task: asyncio.Task[None]) -> None:
        self._work.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.error("Hikvision notification processing failed.")

    async def _update_recipient(
        self, window: _Window, chat_id: int, recipient: _Recipient
    ) -> None:
        if recipient.message_id is None:
            revision = (
                window.revision
                if len(window.events) == 1
                and window.frame_times is None
                and window.recovery is None
                else 0
            )
            text = format_camera_message(
                window.camera_label, window.events[:1], time_zone=self._time_zone
            )
            keyboard = window.viewer_keyboard
            sent = await self._send_initial(
                text, chat_id, _log_context(window.events[0]), keyboard
            )
            if sent is None or sent.message_id <= 0:
                recipient.finished = True
                self._release_delivered_collage(window)
                return
            recipient.message_id = sent.message_id
            recipient.revision = revision
            recipient.last_text = text
            recipient.last_keyboard = keyboard

        while window.revision > recipient.revision:
            recipient.revision = window.revision
            photo_was_confirmed = recipient.photo_status is DeliveryStatus.CONFIRMED
            await self._edit(window, chat_id, recipient, recipient.message_id)
            if (
                not photo_was_confirmed
                and recipient.photo_status is DeliveryStatus.CONFIRMED
            ):
                self._log_slow_collage(
                    window, monotonic(), recipient.photo_edit_seconds
                )
        self._release_delivered_collage(window)

    @staticmethod
    def _release_delivered_collage(window: _Window) -> None:
        if window.collage is not None and all(
            recipient.finished
            or recipient.photo_status
            in (DeliveryStatus.CONFIRMED, DeliveryStatus.REJECTED)
            for recipient in window.recipients.values()
        ):
            window.collage = None
            if window.collage_expiry is not None:
                window.collage_expiry.cancel()
                window.collage_expiry = None

    async def _edit(
        self, window: _Window, chat_id: int, recipient: _Recipient, message_id: int
    ) -> None:
        context = _log_context(window.events[0])
        keyboard = window.viewer_keyboard
        caption = None
        if (
            window.frame_times is not None
            and recipient.photo_status is not DeliveryStatus.REJECTED
        ):
            caption = format_camera_message(
                window.camera_label,
                window.events,
                time_zone=self._time_zone,
                frame_times=window.frame_times,
                recovery=window.recovery,
            )
            if camera_message_length(caption) > MessageLimit.CAPTION_LENGTH:
                _LOGGER.warning(
                    "Hikvision archive caption exceeds the Telegram limit (%s).",
                    context,
                )
                if recipient.photo_status in (
                    DeliveryStatus.UNCONFIRMED,
                    DeliveryStatus.CONFIRMED,
                ):
                    return
                caption = None
            elif recipient.photo_status is DeliveryStatus.CONFIRMED:
                await self._edit_caption(
                    chat_id, message_id, caption, context, keyboard
                )
                return
            elif self._can_upload_collage(window) and await self._edit_photo(
                chat_id, message_id, recipient, window, caption, context, keyboard
            ):
                return
            if (
                caption is not None
                and not self._can_upload_collage(window)
                and recipient.photo_status is DeliveryStatus.UNCONFIRMED
            ):
                # The upload may have reached Telegram before its reply timed out.
                result = await self._edit_caption(
                    chat_id, message_id, caption, context, keyboard
                )
                if result.status is DeliveryStatus.CONFIRMED:
                    recipient.photo_status = DeliveryStatus.CONFIRMED
                if result.category != "rejected":
                    return
                caption = None
        text = format_camera_message(
            window.camera_label,
            window.events,
            time_zone=self._time_zone,
            recovery=window.recovery,
        )
        if (
            text == recipient.last_text and keyboard == recipient.last_keyboard
        ) or camera_message_length(text) > MessageLimit.CAPTION_LENGTH:
            return
        result = await deliver(
            partial(
                self._bot.edit_message_text,
                text=text,
                chat_id=chat_id,
                message_id=message_id,
                parse_mode="HTML",
                reply_markup=keyboard,
                read_timeout=_TELEGRAM_RESPONSE_TIMEOUT_SECONDS,
            ),
            policy=_delivery_policy("text edit", context),
        )
        if result.status is DeliveryStatus.CONFIRMED:
            recipient.last_text = text
            recipient.last_keyboard = keyboard
        elif result.status is DeliveryStatus.UNCONFIRMED:
            # A newer revision may need to restore the last confirmed text.
            recipient.last_text = None
        # The previous media request could have changed the original message to a photo.
        elif (
            result.category == "rejected"
            and recipient.photo_status is DeliveryStatus.UNCONFIRMED
            and caption is not None
        ):
            caption_result = await self._edit_caption(
                chat_id, message_id, caption, context, keyboard, pending_photo=recipient
            )
            if caption_result.status is DeliveryStatus.CONFIRMED:
                recipient.photo_status = DeliveryStatus.CONFIRMED

    async def _edit_photo(
        self,
        chat_id: int,
        message_id: int,
        recipient: _Recipient,
        window: _Window,
        caption: str,
        context: str,
        keyboard: InlineKeyboardMarkup | None,
    ) -> bool:
        async def attempt() -> None:
            collage = window.collage
            assert collage is not None  # Checked before each attempt by deliver().
            with recipient.measure_photo_request():
                await self._bot.edit_message_media(
                    chat_id=chat_id,
                    message_id=message_id,
                    media=InputMediaPhoto(
                        collage.jpeg,
                        caption=caption,
                        parse_mode="HTML",
                        filename="hall.jpg",
                    ),
                    reply_markup=keyboard,
                    read_timeout=_TELEGRAM_RESPONSE_TIMEOUT_SECONDS,
                )

        result = await deliver(
            attempt,
            policy=_delivery_policy("photo edit", context),
            can_attempt=lambda: self._can_upload_collage(window),
        )
        if result.status is DeliveryStatus.CONFIRMED:
            recipient.photo_status = result.status
            return True
        if result.status is DeliveryStatus.UNCONFIRMED and result.attempts:
            recipient.photo_status = result.status
            return False
        if result.category == "rejected" and recipient.photo_status is None:
            recipient.photo_status = DeliveryStatus.REJECTED
        # A rate limit applies to other requests in this chat too. A future
        # revision can still attach the photo when the limit is lifted.
        return self._can_upload_collage(window) and result.category == "rate_limit"

    async def _edit_caption(
        self,
        chat_id: int,
        message_id: int,
        caption: str,
        context: str,
        keyboard: InlineKeyboardMarkup | None,
        *,
        pending_photo: _Recipient | None = None,
    ) -> DeliveryResult:
        async def attempt() -> None:
            with (
                pending_photo.measure_photo_request()
                if pending_photo is not None
                else nullcontext()
            ):
                await self._bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=message_id,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                    read_timeout=_TELEGRAM_RESPONSE_TIMEOUT_SECONDS,
                )

        return await deliver(attempt, policy=_delivery_policy("caption edit", context))

    async def _send_initial(
        self,
        text: str,
        chat_id: int,
        context: str,
        keyboard: InlineKeyboardMarkup | None,
    ) -> Message | None:
        sent: Message | None = None

        async def attempt() -> None:
            nonlocal sent
            sent = await self._bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_markup=keyboard,
                read_timeout=_TELEGRAM_RESPONSE_TIMEOUT_SECONDS,
            )

        result = await deliver(attempt, policy=_delivery_policy("text send", context))
        return sent if result.status is DeliveryStatus.CONFIRMED else None
