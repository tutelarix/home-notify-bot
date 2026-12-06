"""
Keep private event link metadata and prepare authorized recordings on demand.
"""

import asyncio
import json
import logging
import os
import re
import sqlite3
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum, auto
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, time
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx

from app.core.config import (
    HIKVISION_RECORDING_LINKS_FILENAME,
    HIKVISION_RECORDING_SIDECAR_SUFFIXES,
    HikvisionConfig,
    sqlite_file_uri,
)
from app.hikvision.hikvision_archive import (
    MAX_RECORDING_PREPARATION_SECONDS,
    MIN_RECORDING_FFMPEG_VERSION,
    ArchiveFailure,
    ArchiveVideo,
    HikvisionArchive,
    RecordingEvidence,
    RecordingTimings,
    recording_end_at,
    recording_ffmpeg,
)
from app.hikvision.hikvision_client import (
    CameraSource,
    HikvisionClient,
    HikvisionError,
    RecorderAuth,
    RecorderTransport,
)
from app.hikvision.hikvision_models import CameraEvent
from app.utils.logging import LOGGER_NAME

_LINK_LIFETIME_SECONDS = 24 * 60 * 60
_CACHE_SECONDS = 2 * 60
_RETRY_ARCHIVE_SECONDS = 5
_CATALOG_RETRY_SECONDS = 1
_MAX_VIDEO_JOBS = 2
_LINK_TOKEN = re.compile(r"(?P<issued>[0-9]{1,12})\.[0-9a-f]{32}")
_NEIGHBOR_EVIDENCE_SUFFIX = "/neighbor"
_SQLITE_TIMEOUT_SECONDS = 2
_MEDIA_LINK_LOOKUP_ALLOWANCE_SECONDS = 10
_MEDIA_PHASE_WAIT_SECONDS = (
    MAX_RECORDING_PREPARATION_SECONDS + _MEDIA_LINK_LOOKUP_ALLOWANCE_SECONDS
)
_ARCHIVE_MAIN_STREAM_SUFFIX = "01"
_RECORDER_ZONE = ZoneInfo("Europe/Kyiv")
_LOGGER = logging.getLogger(LOGGER_NAME)
_LINKS_SCHEMA = (
    "CREATE TABLE recording_links "
    "(token TEXT PRIMARY KEY, issued INTEGER NOT NULL, recorder TEXT NOT NULL, "
    "channel INTEGER NOT NULL, opened_at TEXT NOT NULL, camera TEXT NOT NULL)"
)
_CAMERA_EVIDENCE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS recording_camera_evidence "
    "(token TEXT PRIMARY KEY REFERENCES recording_links(token) ON DELETE CASCADE, "
    "serial_hash TEXT, port INTEGER, name_hash TEXT, pending INTEGER NOT NULL)"
)
_SEGMENT_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS recording_segments "
    "(token TEXT PRIMARY KEY REFERENCES recording_links(token) ON DELETE CASCADE, "
    "fingerprint TEXT NOT NULL, archive_end TEXT NOT NULL)"
)
_SQLITE_DATABASE_HEADER = b"SQLite format 3\0"
_RECORDING_SCHEMA_OBJECTS = {
    ("table", "recording_links"),
    ("table", "recording_camera_evidence"),
    ("table", "recording_segments"),
}


class RecordingStatus(Enum):
    """
    Viewer states when MP4 bytes are currently unavailable.
    """

    WAITING = auto()
    RETRY_LATER = auto()
    UNAVAILABLE = auto()
    EXPIRED = auto()


@dataclass(frozen=True, slots=True)
class _CameraEvidence:
    serial_hash: str | None
    port: int | None
    name_hash: str | None


_EMPTY_CAMERA_EVIDENCE = _CameraEvidence(None, None, None)


@dataclass(frozen=True, slots=True)
class _Link:
    channel: int
    opened_at: datetime
    camera: str | None
    evidence: _CameraEvidence | None = None
    pending: bool = False


@dataclass(frozen=True, slots=True)
class _Catalog:
    requested_at: float
    sources: dict[int, CameraSource]
    unchanged_since: dict[int, datetime]


@dataclass(frozen=True, slots=True)
class _RecordingJob:
    task: asyncio.Task[ArchiveVideo | RecordingStatus]
    preparing: asyncio.Event


class HikvisionRecordings:
    """
    Bind a protected viewer link to one camera and first event for 24 hours.
    """

    def __init__(
        self,
        config: HikvisionConfig,
        directory: Path,
        *,
        ffmpeg_slots: asyncio.Semaphore | None = None,
    ) -> None:
        self._config = config
        self._ffmpeg_slots = ffmpeg_slots
        self._path = directory / HIKVISION_RECORDING_LINKS_FILENAME
        self._database_lock = Lock()
        self._scope = _fingerprint(config.recorder.address, config.recorder.username)
        self._captures: dict[str, asyncio.Task[None]] = {}
        self._jobs: dict[str, _RecordingJob] = {}
        self._preparation_slots = asyncio.Semaphore(_MAX_VIDEO_JOBS)
        self._cache: OrderedDict[
            str, tuple[ArchiveVideo | RecordingStatus, asyncio.TimerHandle]
        ] = OrderedDict()
        self._catalog: asyncio.Task[_Catalog | RecordingStatus] | None = None
        self._last_catalog: _Catalog | None = None
        self._ffmpeg: str | None = None
        self._stopping = False

    async def start(self) -> None:
        """
        Check FFmpeg and start the initial catalog lookup for recordings.
        """
        if self._catalog is None:
            self._stopping = False
            self._ffmpeg = await recording_ffmpeg()
            if self._ffmpeg is not None:
                self._request_catalog()
            else:
                _LOGGER.warning(
                    "Hikvision event recordings require FFmpeg %d.%d.%d or newer. "
                    "Install a release build with libx264 and restart the bot.",
                    *MIN_RECORDING_FFMPEG_VERSION,
                )

    def register(self, event: CameraEvent) -> str | None:
        """
        Reserve a reusable link and confirm its recorder channel in the background.

        :param event: First event of the notification window.
        :return: Opaque link token, or None until the recorder channel is known.
        """
        if self._stopping or self._ffmpeg is None:
            return None
        before = self._last_catalog
        if before is None or event.channel_id not in before.sources:
            self._request_catalog()
            return None
        issued = int(time())
        token = f"{issued}.{uuid4().hex}"
        task = asyncio.create_task(
            self._capture(token, issued, event, before, monotonic())
        )
        self._captures[token] = task
        return token

    async def resolve(self, token: str) -> ArchiveVideo | RecordingStatus:
        """
        Find or queue the recording referenced by an already authorized request.

        :param token: URL token identifying the event.
        :return: MP4 data or a safe state for rendering.
        """
        match = _LINK_TOKEN.fullmatch(token)
        if self._stopping or match is None:
            return RecordingStatus.UNAVAILABLE
        age = time() - int(match["issued"])
        if age >= _LINK_LIFETIME_SECONDS:
            self._forget(token)
            return RecordingStatus.EXPIRED
        if age < 0:
            return RecordingStatus.UNAVAILABLE
        if self._ffmpeg is None:
            return RecordingStatus.UNAVAILABLE
        if token in self._captures or token in self._jobs:
            return RecordingStatus.WAITING
        if cached := self._cache.get(token):
            return cached[0]
        try:
            link = await asyncio.to_thread(self._lookup, token)
        except OSError, sqlite3.Error, TypeError, ValueError:
            return RecordingStatus.UNAVAILABLE
        if link is None:
            return RecordingStatus.UNAVAILABLE
        if time() - int(match["issued"]) >= _LINK_LIFETIME_SECONDS:
            return RecordingStatus.EXPIRED
        if self._stopping:
            return RecordingStatus.UNAVAILABLE
        if cached := self._cache.get(token):
            return cached[0]
        if token not in self._jobs:
            preparing = asyncio.Event()
            task = asyncio.create_task(
                self._prepare(token, link, int(match["issued"]), preparing)
            )
            self._jobs[token] = _RecordingJob(task, preparing)
        return RecordingStatus.WAITING

    async def media(self, token: str) -> ArchiveVideo | RecordingStatus:
        """
        Resolve a player request even if its prepared clip left the cache.

        :param token: URL token identifying the event.
        :return: MP4 data or a terminal state for this request.
        """
        match = _LINK_TOKEN.fullmatch(token)
        if match is None:
            return RecordingStatus.UNAVAILABLE
        expires_at = int(match["issued"]) + _LINK_LIFETIME_SECONDS
        try:
            loop = asyncio.get_running_loop()
            async with asyncio.timeout(_MEDIA_PHASE_WAIT_SECONDS) as deadline:
                while (result := await self.resolve(token)) is RecordingStatus.WAITING:
                    task = self._captures.get(token)
                    if task is not None:
                        await asyncio.shield(task)
                    elif job := self._jobs.get(token):
                        await job.preparing.wait()
                        deadline.reschedule(loop.time() + _MEDIA_PHASE_WAIT_SECONDS)
                        result = await asyncio.shield(job.task)
                        if time() >= expires_at:
                            return RecordingStatus.EXPIRED
                        return result
                return result
        except TimeoutError:
            return (
                RecordingStatus.EXPIRED
                if time() >= expires_at
                else RecordingStatus.UNAVAILABLE
            )

    async def stop(self) -> None:
        """
        Finish issued links and cancel downloads and FFmpeg work on shutdown.
        """
        self._stopping = True
        jobs = tuple(self._jobs.values())
        for job in jobs:
            job.preparing.set()
            job.task.cancel()
        await asyncio.gather(
            *self._captures.values(),
            *(job.task for job in jobs),
            return_exceptions=True,
        )
        self._jobs.clear()
        catalog = (self._catalog,) if self._catalog is not None else ()
        for task in catalog:
            task.cancel()
        await asyncio.gather(*catalog, return_exceptions=True)
        self._catalog = None
        self._last_catalog = None
        self._ffmpeg = None
        for token in tuple(self._cache):
            self._forget(token)

    async def _capture(
        self,
        token: str,
        issued: int,
        event: CameraEvent,
        before: _Catalog,
        received_at: float,
    ) -> None:
        try:
            if before.unchanged_since[event.channel_id] > event.occurred_at:
                return
            original = before.sources[event.channel_id]
            original_camera = _camera(original)
            names = {
                name.casefold()
                for name in (original.name, event.channel_name)
                if name is not None
            }
            if len(names) > 1:
                return
            check_name = original_camera is None or event.channel_name is not None
            evidence = _CameraEvidence(
                _identity_hash(original.serial),
                original.port,
                _identity_hash(next(iter(names), None)) if check_name else None,
            )
            link = _Link(
                event.channel_id,
                event.occurred_at,
                original_camera,
                evidence,
                pending=True,
            )
            await asyncio.to_thread(self._store, token, issued, link)
            outcome = await self._confirm_camera(token, link, received_at=received_at)
            if isinstance(outcome, RecordingStatus):
                self._remember(token, outcome)
        except OSError, sqlite3.Error, NotImplementedError:
            _LOGGER.warning("Hikvision could not register an event recording link.")
        finally:
            self._captures.pop(token, None)

    async def _confirm_camera(
        self, token: str, link: _Link, *, received_at: float | None = None
    ) -> _Link | RecordingStatus:
        after = await asyncio.shield(self._request_catalog())
        if (
            isinstance(after, _Catalog)
            and received_at is not None
            and after.requested_at < received_at
        ):
            # The fresh query follows receipt even if the recorder clock leads.
            after = await asyncio.shield(self._request_catalog())
        if isinstance(after, RecordingStatus):
            return after
        current = after.sources.get(link.channel)
        state = _camera_status(link, current)
        if state is RecordingStatus.RETRY_LATER:
            return state
        confirmed = (
            replace(_observe_camera(link, current), pending=False)
            if state is None and current is not None
            else None
        )
        await asyncio.to_thread(self._finish_capture, token, confirmed)
        return confirmed if confirmed is not None else RecordingStatus.UNAVAILABLE

    def _http(self) -> httpx.AsyncClient:
        recorder = self._config.recorder
        return httpx.AsyncClient(
            base_url=recorder.address,
            auth=RecorderAuth(recorder.username, self._config.password),
            transport=RecorderTransport(trust_env=False),
            trust_env=False,
            headers={"Accept-Encoding": "identity"},
        )

    def _request_catalog(self) -> asyncio.Task[_Catalog | RecordingStatus]:
        if self._catalog is None or self._catalog.done():
            self._catalog = asyncio.create_task(self._refresh_catalog())
        return self._catalog

    async def _refresh_catalog(self) -> _Catalog | RecordingStatus:
        requested = monotonic()
        try:
            async with self._http() as http:
                client = HikvisionClient(http)
                try:
                    sources = await client.camera_sources()
                except HikvisionError as error:
                    if (
                        _source_failure(error.status_code)
                        is not RecordingStatus.RETRY_LATER
                    ):
                        raise
                    await asyncio.sleep(_CATALOG_RETRY_SECONDS)
                    sources = await client.camera_sources()
        except HikvisionError as error:
            return _source_failure(error.status_code)
        except OSError:
            return RecordingStatus.RETRY_LATER
        except NotImplementedError:
            return RecordingStatus.UNAVAILABLE
        checked = datetime.fromtimestamp(time(), UTC)
        previous = self._last_catalog
        unchanged_since = {
            channel: previous.unchanged_since[channel]
            if previous is not None and previous.sources.get(channel) == source
            else checked
            for channel, source in sources.items()
        }
        catalog = _Catalog(requested, sources, unchanged_since)
        self._last_catalog = catalog
        return catalog

    async def _prepare(
        self, token: str, link: _Link, issued: int, preparing: asyncio.Event
    ) -> ArchiveVideo | RecordingStatus:
        try:
            loop = asyncio.get_running_loop()
            started = loop.time()
            frame_seconds = queue_seconds = 0.0
            end = recording_end_at(link.opened_at)
            expires_at = issued + _LINK_LIFETIME_SECONDS
            async with asyncio.timeout(None) as frame_wait:
                while True:
                    valid_for = expires_at - time()
                    if valid_for <= 0:
                        return RecordingStatus.EXPIRED
                    remaining = (end - datetime.now(UTC)).total_seconds()
                    if remaining > 0:
                        if frame_wait.when() is None:
                            frame_wait.reschedule(
                                loop.time() + _MEDIA_PHASE_WAIT_SECONDS
                            )
                        frame_started = loop.time()
                        await asyncio.sleep(min(remaining, valid_for))
                        frame_seconds += loop.time() - frame_started
                        continue
                    # HTTP requests have their own deadlines. Keep the recording
                    # in the FIFO even if every current request stops waiting.
                    frame_wait.reschedule(None)
                    queue_started = loop.time()
                    async with self._preparation_slots:
                        queue_seconds += loop.time() - queue_started
                        if time() >= expires_at:
                            return RecordingStatus.EXPIRED
                        # The wall clock can change while a job waits for a slot.
                        if end > datetime.now(UTC):
                            continue
                        preparing.set()
                        result = await self._prepare_clip(token, link)
                        if isinstance(result, ArchiveVideo):
                            mp4_seconds = result.timings.mp4_seconds
                            archive_seconds = max(
                                0.0,
                                loop.time()
                                - started
                                - frame_seconds
                                - queue_seconds
                                - mp4_seconds,
                            )
                            result = replace(
                                result,
                                timings=RecordingTimings(
                                    frame_seconds,
                                    queue_seconds,
                                    archive_seconds,
                                    mp4_seconds,
                                ),
                            )
                        self._remember(token, result)
                        return result
        except TimeoutError:
            return RecordingStatus.RETRY_LATER
        except OverflowError, ValueError:
            return RecordingStatus.UNAVAILABLE
        finally:
            self._jobs.pop(token, None)
            preparing.set()

    async def _prepare_clip(
        self, token: str, link: _Link
    ) -> ArchiveVideo | RecordingStatus:
        try:
            ready = await self._confirm_camera(token, link) if link.pending else link
            return (
                ready
                if isinstance(ready, RecordingStatus)
                else await self._load_clip(token, ready)
            )
        except HikvisionError as error:
            return _source_failure(error.status_code)
        except OSError, sqlite3.Error, NotImplementedError:
            return RecordingStatus.UNAVAILABLE

    async def _load_clip(
        self, token: str, link: _Link
    ) -> ArchiveVideo | RecordingStatus:
        ffmpeg = self._ffmpeg
        if ffmpeg is None:
            return RecordingStatus.UNAVAILABLE
        async with self._http() as http:
            client = HikvisionClient(http)
            observed = link

            async def recheck_camera() -> RecordingStatus | None:
                nonlocal observed
                current = (await client.camera_sources()).get(link.channel)
                if (state := _camera_status(observed, current)) is not None:
                    return state
                assert current is not None
                verified = _observe_camera(observed, current)
                if verified != observed:
                    await asyncio.to_thread(self._finish_capture, token, verified)
                    observed = verified
                return None

            if (state := await recheck_camera()) is not None:
                return state
            archive = HikvisionArchive(
                http,
                ffmpeg,
                recorder_zone=_RECORDER_ZONE,
                ffmpeg_slots=self._ffmpeg_slots,
            )
            track_id = int(f"{link.channel}{_ARCHIVE_MAIN_STREAM_SUFFIX}")

            async def confirm_segment(
                evidence: RecordingEvidence,
            ) -> bool | ArchiveFailure:
                if failure := await asyncio.to_thread(
                    self._archive_evidence_failure, token, evidence
                ):
                    return failure
                if (state := await recheck_camera()) is not None:
                    return ArchiveFailure(
                        "download",
                        "camera channel could not be verified",
                        retryable=state is RecordingStatus.RETRY_LATER,
                    )
                return await asyncio.to_thread(self._confirm_segment, token, evidence)

            result = await archive.recording(
                link.opened_at, track_id=track_id, confirm_segment=confirm_segment
            )
            if isinstance(result, ArchiveFailure):
                if result.invalidates_recording:
                    await asyncio.to_thread(self._invalidate_segment, token)
                    return RecordingStatus.UNAVAILABLE
                return (
                    _source_failure(result.http_status)
                    if result.retryable
                    else RecordingStatus.UNAVAILABLE
                )
            if (state := await recheck_camera()) is not None:
                return state
            return result

    def _forget(self, token: str) -> None:
        if cached := self._cache.pop(token, None):
            cached[1].cancel()

    def _remember(self, token: str, result: ArchiveVideo | RecordingStatus) -> None:
        self._forget(token)
        if len(self._cache) >= _MAX_VIDEO_JOBS:
            self._forget(next(iter(self._cache)))
        lifetime = (
            _RETRY_ARCHIVE_SECONDS
            if result is RecordingStatus.RETRY_LATER
            else _CACHE_SECONDS
        )
        timer = asyncio.get_running_loop().call_later(lifetime, self._forget, token)
        self._cache[token] = result, timer

    def _initialize_store(self) -> None:
        # Publish the initialized database without replacing an existing file.
        with TemporaryDirectory(
            dir=self._path.parent, prefix="hikvision-links-"
        ) as tmp:
            database = Path(tmp) / self._path.name
            os.close(os.open(database, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute(_LINKS_SCHEMA)
                connection.execute(_CAMERA_EVIDENCE_SCHEMA)
            try:
                os.link(database, self._path)
            except FileExistsError:
                pass

    def _open(self) -> sqlite3.Connection:
        # SQLite can recover or remove journals during the first database read.
        has_sidecars = False
        for suffix in HIKVISION_RECORDING_SIDECAR_SUFFIXES:
            sidecar = self._path.with_name(self._path.name + suffix)
            try:
                if not S_ISREG(sidecar.lstat().st_mode):
                    raise OSError("Unexpected recording link database sidecar.")
                with sidecar.open("rb") as stream:
                    has_sidecars = True
                    if (
                        stream.read(len(_SQLITE_DATABASE_HEADER))
                        == _SQLITE_DATABASE_HEADER
                    ):
                        raise OSError(
                            "Recording link sidecar name belongs to a separate database."
                        )
            except FileNotFoundError:
                continue
        try:
            mode = self._path.lstat().st_mode
        except FileNotFoundError:
            if has_sidecars:
                raise OSError("Recording link sidecars have no database.") from None
            self._initialize_store()
            mode = self._path.lstat().st_mode
        if not S_ISREG(mode):
            raise OSError("Recording link database is not a regular file.")
        # Inspect the main file without replaying or removing a foreign journal.
        uri = f"{sqlite_file_uri(self._path)}?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as probe:
            objects = set(
                probe.execute(
                    "SELECT type, name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
                )
            )
        has_links = ("table", "recording_links") in objects
        if not has_links or objects - _RECORDING_SCHEMA_OBJECTS:
            raise OSError("Cannot verify the recording link database ownership.")
        connection = sqlite3.connect(self._path, timeout=_SQLITE_TIMEOUT_SECONDS)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(_CAMERA_EVIDENCE_SCHEMA)
            connection.execute(_SEGMENT_SCHEMA)
            return connection
        except sqlite3.Error, OSError:
            connection.close()
            raise

    def _store(self, token: str, issued: int, link: _Link) -> None:
        evidence = link.evidence
        assert evidence is not None
        with self._database_lock, closing(self._open()) as connection, connection:
            connection.execute(
                "DELETE FROM recording_links WHERE issued <= ?",
                (issued - _LINK_LIFETIME_SECONDS,),
            )
            connection.execute(
                "INSERT INTO recording_links VALUES (?, ?, ?, ?, ?, ?)",
                (
                    token,
                    issued,
                    self._scope,
                    link.channel,
                    link.opened_at.isoformat(),
                    link.camera or "",
                ),
            )
            connection.execute(
                "INSERT INTO recording_camera_evidence VALUES (?, ?, ?, ?, ?)",
                (
                    token,
                    evidence.serial_hash,
                    evidence.port,
                    evidence.name_hash,
                    link.pending,
                ),
            )

    def _finish_capture(self, token: str, link: _Link | None) -> None:
        with self._database_lock, closing(self._open()) as connection, connection:
            if link is None:
                connection.execute(
                    "DELETE FROM recording_links WHERE token IN (?, ?)",
                    (token, token + _NEIGHBOR_EVIDENCE_SUFFIX),
                )
            else:
                evidence = link.evidence
                assert evidence is not None
                updated = connection.execute(
                    "UPDATE recording_links SET camera = ? WHERE token = ?",
                    (link.camera or "", token),
                )
                if not updated.rowcount:
                    return
                connection.execute(
                    "INSERT INTO recording_camera_evidence VALUES (?, ?, ?, ?, 0) "
                    "ON CONFLICT(token) DO UPDATE SET serial_hash = excluded.serial_hash, "
                    "port = excluded.port, name_hash = excluded.name_hash, pending = 0",
                    (token, evidence.serial_hash, evidence.port, evidence.name_hash),
                )

    def _lookup(self, token: str) -> _Link | None:
        if not self._path.is_file():
            return None
        with self._database_lock, closing(self._open()) as connection:
            row = connection.execute(
                "SELECT channel, opened_at, camera, pending, "
                "serial_hash, port, name_hash FROM recording_links "
                "LEFT JOIN recording_camera_evidence USING (token) "
                "WHERE recording_links.token = ? AND recorder = ?",
                (token, self._scope),
            ).fetchone()
        if row is None:
            return None
        channel, opened_at, camera, pending, serial_hash, port, name_hash = row
        return _Link(
            int(channel),
            datetime.fromisoformat(opened_at),
            str(camera) or None,
            _CameraEvidence(serial_hash, port, name_hash)
            if pending is not None
            else None,
            bool(pending),
        )

    def _archive_evidence_failure(
        self, token: str, evidence: RecordingEvidence
    ) -> ArchiveFailure | None:
        with self._database_lock, closing(self._open()) as connection:
            result = _merge_archive_evidence(connection, token, _archive_ends(evidence))
            return result if isinstance(result, ArchiveFailure) else None

    def _confirm_segment(
        self, token: str, evidence: RecordingEvidence
    ) -> bool | ArchiveFailure:
        with self._database_lock, closing(self._open()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            ends = _merge_archive_evidence(connection, token, _archive_ends(evidence))
            if isinstance(ends, ArchiveFailure):
                return ends
            fingerprint, *neighbors = ends
            entries = [(token, fingerprint, ends[fingerprint])]
            if neighbors:
                neighbor_token = token + _NEIGHBOR_EVIDENCE_SUFFIX
                # Older versions accept only the original tables and columns.
                # Store extra evidence on an internal, non-viewable link with
                # the same lifetime so the old cleanup also deletes its evidence.
                connection.execute(
                    "INSERT OR IGNORE INTO recording_links "
                    "SELECT ?, issued, '', channel, opened_at, '' FROM recording_links WHERE token = ?",
                    (neighbor_token, token),
                )
                neighbor = neighbors[0]
                entries.append((neighbor_token, neighbor, ends[neighbor]))
            connection.executemany(
                "INSERT INTO recording_segments VALUES (?, ?, ?) "
                "ON CONFLICT(token) DO UPDATE SET fingerprint = excluded.fingerprint, "
                "archive_end = excluded.archive_end",
                entries,
            )
            return True

    def _invalidate_segment(self, token: str) -> None:
        with self._database_lock, closing(self._open()) as connection, connection:
            connection.execute(
                "INSERT INTO recording_segments VALUES (?, '', '') "
                "ON CONFLICT(token) DO UPDATE SET fingerprint = ''",
                (token,),
            )


def _archive_ends(evidence: RecordingEvidence) -> dict[str, str]:
    return {key: end.isoformat(timespec="microseconds") for key, end in evidence}


def _merge_archive_evidence(
    connection: sqlite3.Connection, token: str, ends: dict[str, str]
) -> dict[str, str] | ArchiveFailure:
    row = connection.execute(
        "SELECT main.fingerprint, main.archive_end, neighbor.fingerprint, neighbor.archive_end "
        "FROM recording_segments AS main LEFT JOIN recording_segments AS neighbor "
        "ON neighbor.token = ? WHERE main.token = ?",
        (token + _NEIGHBOR_EVIDENCE_SUFFIX, token),
    ).fetchone()
    if row is None:
        return ends
    conflict = ArchiveFailure(
        "search",
        "recording evidence changed",
        retryable=False,
        invalidates_recording=True,
    )
    fingerprint, end, neighbor, neighbor_end = row
    if not fingerprint:
        return conflict
    if fingerprint.startswith("{"):
        saved = json.loads(fingerprint)
        if not isinstance(saved, dict) or not saved:
            return conflict
    else:
        saved = {fingerprint: end}
        if neighbor is not None:
            saved[neighbor] = neighbor_end
    if any(
        not isinstance(value, str) or (key in ends and ends[key] < value)
        for key, value in saved.items()
    ):
        return conflict
    if saved.keys() - ends.keys() and ends.keys() - saved.keys():
        # A disjoint snapshot can be a neighboring file. Require a known file
        # before using it. Distinct files with the same end necessarily overlap.
        if saved.keys().isdisjoint(ends) and set(saved.values()).isdisjoint(
            ends.values()
        ):
            return ArchiveFailure(
                "search", "previous archive segment is missing", awaiting_segment=True
            )
        return conflict
    merged = saved | ends
    return merged if len(merged) <= 2 else conflict


def _fingerprint(left: str, right: str) -> str:
    return sha256(f"{left}\0{right}".encode()).hexdigest()


def _camera(source: CameraSource) -> str | None:
    if source.serial is None or source.port is None:
        return None
    return _fingerprint(source.serial, str(source.port))


def _identity_hash(value: str | None) -> str | None:
    return sha256(value.encode()).hexdigest() if value is not None else None


def _observe_camera(link: _Link, current: CameraSource) -> _Link:
    evidence = link.evidence or _EMPTY_CAMERA_EVIDENCE
    observed = _CameraEvidence(
        evidence.serial_hash or _identity_hash(current.serial),
        evidence.port if evidence.port is not None else current.port,
        evidence.name_hash
        or _identity_hash(current.name.casefold() if current.name else None),
    )
    return replace(
        link,
        camera=link.camera or _camera(current),
        evidence=link.evidence if observed == _EMPTY_CAMERA_EVIDENCE else observed,
    )


def _camera_status(link: _Link, current: CameraSource | None) -> RecordingStatus | None:
    if current is None:
        return RecordingStatus.RETRY_LATER
    camera = _camera(current)
    if camera is not None and camera == link.camera:
        # A confirmed serial and port survive changes to the display name.
        return None
    evidence = link.evidence
    if evidence is not None:
        identifiers = (
            (evidence.serial_hash, _identity_hash(current.serial)),
            (evidence.port, current.port),
        )
        current_name = _identity_hash(current.name.casefold() if current.name else None)
        if any(
            before is not None and after is not None and before != after
            for before, after in (*identifiers, (evidence.name_hash, current_name))
        ):
            return RecordingStatus.UNAVAILABLE
        if any(before is not None and after is None for before, after in identifiers):
            return RecordingStatus.RETRY_LATER
        if (
            evidence.name_hash is not None
            and current_name is None
            and evidence.serial_hash is None
            and (evidence.port is None or camera is not None)
        ):
            # A new serial and port cannot replace the only comparable name.
            return RecordingStatus.RETRY_LATER
    if link.camera is not None:
        if camera is None:
            return RecordingStatus.RETRY_LATER
        if link.camera != camera:
            return RecordingStatus.UNAVAILABLE
    return None


def _source_failure(status: int | None) -> RecordingStatus:
    if (
        status is None
        or status >= HTTPStatus.INTERNAL_SERVER_ERROR
        or status in {HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS}
    ):
        return RecordingStatus.RETRY_LATER
    return RecordingStatus.UNAVAILABLE
