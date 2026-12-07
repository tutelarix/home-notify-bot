"""
Look up and assemble frames from a Hikvision recorder's local archive.
"""

import asyncio
import os
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from hashlib import sha256
from http import HTTPStatus
from ipaddress import ip_address
from itertools import groupby, islice, pairwise
from pathlib import Path
from shutil import which
from statistics import median
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4
from xml.etree import ElementTree as ET

import httpx

from app.hikvision.hikvision_client import RecorderAuthenticationError
from app.hikvision.hikvision_models import decode_xml
from app.hikvision.hikvision_timing import (
    VIDEO_CLOCK_TICKS_PER_SECOND,
    VIDEO_PTS_MODULUS,
    AmbiguousFrameTime,
    VideoFrameWindow,
    archive_audio_offset,
    frame_windows,
    recording_span,
    recording_timing,
)

_SEARCH_PATH = "/ISAPI/ContentMgmt/search"
_DOWNLOAD_PATH = "/ISAPI/ContentMgmt/download"
_XML_HEADERS = {"Content-Type": "application/xml"}
_ARCHIVE_BUDGET_SECONDS = 60
MAX_RECORDING_PREPARATION_SECONDS = 2 * _ARCHIVE_BUDGET_SECONDS
_ARCHIVE_ACCESS_DENIED = {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}
_DECODER_BUDGET_SECONDS = 24
_FFMPEG_VERSION_TIMEOUT_SECONDS = 5
# The recording startup runs the version and encoder probes in sequence.
RECORDING_FFMPEG_PROBE_BUDGET_SECONDS = 2 * _FFMPEG_VERSION_TIMEOUT_SECONDS
MIN_RECORDING_FFMPEG_VERSION = (9, 0, 2)
_FFMPEG_VERSION = re.compile(
    rb"^ffmpeg version n?([0-9]+)\.([0-9]+)(?:\.([0-9]+))?([+-]\S+)?(?=\s|$)"
)
_FFMPEG_NON_RELEASE_SUFFIX = re.compile(
    rb"[-+](?:(?:[0-9]+-)?g[0-9a-f]{4,}(?=[+-]|$)"
    rb"|(?:git|dev|alpha|beta|pre|rc|snapshot|nightly|dirty)(?=[0-9.+-]|$))",
    re.IGNORECASE,
)
_FFMPEG_X264_ENCODER = re.compile(rb"(?m)^[ \t]*V\S{5}[ \t]+libx264[ \t]")
_MAX_FFMPEG_PROCESSES = 4
_SEEK_LEAD_SECONDS = 2
_RECHECK_SECONDS = 2
_RECORDING_REDOWNLOAD_SECONDS = 4
_MAX_RECORDING_REDOWNLOAD_SECONDS = 16
_PARTIAL_RECORDING_PREPARATION_SECONDS = 30
_MAX_RECORDING_PARTS = 2
_FRAME_OFFSETS_SECONDS = (-1, 1, 6)
_RECORDING_BEFORE_SECONDS = 3
_RECORDING_AFTER_SECONDS = 27
_RECORDING_AUDIO_SAMPLE_RATE_HZ = 48_000
_RECORDING_PROBE_DURATION_US = (
    VIDEO_PTS_MODULUS * 1_000_000 // VIDEO_CLOCK_TICKS_PER_SECOND
)
_RECORDING_DURATION_TOLERANCE_SECONDS = 0.25
_RECORDING_JOIN_CLOCK_TOLERANCE_SECONDS = 1 / 32
_MAX_RECORDING_JOIN_TAIL_SECONDS = 1
_RECORDING_GAP_TOLERANCE_SECONDS = 0.5
_RECORDING_PTS_ROUNDING_TOLERANCE_TICKS = 1
_RECORDING_CADENCE_INTERVALS = 3
_MAX_RECORDING_FRAME_GAP_SECONDS = 1
_RECORDING_GAP_FRAME_PERIODS = 4
_SEARCH_BEFORE_SECONDS = 3
_SEARCH_AFTER_SECONDS = 2
_MAX_XML_BYTES = 256 * 1024
_MAX_RECORDING_MIB = 96
_MAX_RECORDING_BYTES = _MAX_RECORDING_MIB * 1024 * 1024
_MAX_JPEG_BYTES = 1024 * 1024
_MAX_MP4_BYTES = 32 * 1024 * 1024
_XML_CHUNK_BYTES = 64 * 1024


def main_archive_track(channel_id: int) -> int:
    """
    Map a recorder channel to its main-stream archive track.

    :param channel_id: Recorder channel number.
    :return: Archive track ending in 01 for that channel.
    """
    return int(f"{channel_id}01")


def recording_end_at(opened_at: datetime) -> datetime:
    """
    Calculate the instant at which the full event recording can exist.

    :param opened_at: First event timestamp with an explicit recorder offset.
    :return: End of the recording window in UTC.
    :raises ValueError: If the event timestamp lacks a time zone.
    """
    if opened_at.utcoffset() is None:
        raise ValueError("The event timestamp requires a time zone.")
    return opened_at.astimezone(UTC) + timedelta(seconds=_RECORDING_AFTER_SECONDS)


async def recording_ffmpeg() -> str | None:
    """
    Locate a release-numbered FFmpeg build that can encode event recordings.

    :return: The executable path, or None if the minimum version cannot be verified.
    """
    executable = which("ffmpeg")
    if executable is None:
        return None
    version = _FFMPEG_VERSION.match(await _ffmpeg_probe(executable, "-version"))
    if (
        version is not None
        and not _FFMPEG_NON_RELEASE_SUFFIX.search(version[4] or b"")
        and (int(version[1]), int(version[2]), int(version[3] or 0))
        >= MIN_RECORDING_FFMPEG_VERSION
        and _FFMPEG_X264_ENCODER.search(await _ffmpeg_probe(executable, "-encoders"))
    ):
        return executable
    return None


async def _ffmpeg_probe(executable: str, option: str) -> bytes:
    started = asyncio.create_task(
        _start_ffmpeg(
            executable, option, seek_timed_out=None, stdout=asyncio.subprocess.PIPE
        )
    )
    try:
        process = await asyncio.shield(started)
        assert process is not None
        async with asyncio.timeout(_FFMPEG_VERSION_TIMEOUT_SECONDS):
            output, _ = await process.communicate()
        return output if process.returncode == 0 else b""
    except OSError, NotImplementedError, TimeoutError:
        return b""
    finally:
        await _wait_for_file_user(asyncio.create_task(_stop_ffmpeg(started)))


@dataclass(frozen=True, slots=True)
class ArchiveTimings:
    """
    Monotonic durations accumulated during one archive attempt.
    """

    queue_seconds: float = 0.0
    archive_wait_seconds: float = 0.0
    download_seconds: float = 0.0
    ffmpeg_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class ArchiveCollage:
    """
    JPEG displaying the three chronological frames and their camera times.
    """

    jpeg: bytes
    times: tuple[datetime, ...]
    timings: ArchiveTimings = field(
        default_factory=ArchiveTimings, repr=False, compare=False
    )


@dataclass(frozen=True, slots=True)
class RecordingTimings:
    """
    Elapsed preparation stages in seconds for a finished event recording.
    """

    frame_wait_seconds: float = 0.0
    queue_seconds: float = 0.0
    archive_seconds: float = 0.0
    mp4_seconds: float = 0.0

    @property
    def total_seconds(self) -> float:
        """
        Add the elapsed stages of the completed preparation.

        :return: Total wait from queuing the request to preparing the video.
        """
        return (
            self.frame_wait_seconds
            + self.queue_seconds
            + self.archive_seconds
            + self.mp4_seconds
        )


@dataclass(frozen=True, slots=True)
class ArchiveVideo:
    """
    A verified event excerpt in a browser-playable MP4 container.
    """

    mp4: bytes = field(repr=False)
    partial: bool = False
    timings: RecordingTimings = field(default_factory=RecordingTimings, compare=False)


type RecordingEvidence = tuple[tuple[str, datetime], ...]
type ConfirmRecording = Callable[[RecordingEvidence], Awaitable[bool | ArchiveFailure]]


@dataclass(frozen=True, slots=True)
class ArchiveFailure:
    """
    Describe where archive acquisition stopped using safe diagnostic values.
    """

    stage: str
    reason: str
    http_status: int | None = None
    retryable: bool = True
    invalidates_recording: bool = field(default=False, repr=False, compare=False)
    _evidence: _SearchEvidence | None = field(default=None, repr=False, compare=False)
    timings: ArchiveTimings = field(
        default_factory=ArchiveTimings, repr=False, compare=False
    )
    _mp4_limit_reached: bool = field(default=False, repr=False, compare=False)
    awaiting_segment: bool = field(default=False, repr=False, compare=False)


@dataclass(slots=True)
class _RecordingProgress:
    waiting_failure: ArchiveFailure | None = None
    fallback: ArchiveVideo | None = None
    mp4_seconds: float = 0.0

    @contextmanager
    def measure_mp4(self) -> Iterator[None]:
        clock = asyncio.get_running_loop().time
        started = clock()
        try:
            yield
        finally:
            self.mp4_seconds += clock() - started


@dataclass(slots=True)
class _Progress:
    _stage: str = field(default="prepare", init=False)
    _stage_started: float = field(init=False)
    _seconds: defaultdict[str, float] = field(
        default_factory=lambda: defaultdict(float), init=False
    )
    ffmpeg_running: bool = False

    def __post_init__(self) -> None:
        self._stage_started = asyncio.get_running_loop().time()

    @property
    def stage(self) -> str:
        return self._stage

    def enter(self, stage: str) -> None:
        now = asyncio.get_running_loop().time()
        self._seconds[self._stage] += now - self._stage_started
        self._stage = stage
        self._stage_started = now

    @contextmanager
    def measure(self, operation: str) -> Iterator[None]:
        clock = asyncio.get_running_loop().time
        started = clock()
        try:
            yield
        finally:
            self._seconds[operation] += clock() - started

    def timings(self) -> ArchiveTimings:
        self.enter("finished")
        return ArchiveTimings(
            queue_seconds=self._seconds["queue"],
            archive_wait_seconds=self._seconds["search"] + self._seconds["wait"],
            download_seconds=self._seconds["transfer"],
            ffmpeg_seconds=self._seconds["ffmpeg"],
        )


class _FFmpegTimeout(Exception):
    """
    Report a local FFmpeg deadline separately from the archive deadline.
    """


class _OversizedRecording(Exception):
    """
    Stop a download once the recording exceeds the byte limit.
    """

    def __init__(self, *, excerpt: ArchiveVideo | None = None) -> None:
        super().__init__()
        self._excerpt = excerpt

    @property
    def excerpt(self) -> ArchiveVideo | None:
        """
        Return the independently verified excerpt from an adjacent file.

        :return: Verified excerpt, if one was prepared before stopping.
        """
        return self._excerpt


type _RecordingKey = tuple[str, datetime, tuple[tuple[str, str], ...]]


@dataclass(frozen=True, slots=True)
class _Segment:
    reference: str
    start: datetime
    end: datetime
    recording_key: _RecordingKey


@dataclass(frozen=True, slots=True)
class _RecordingPart:
    clip: Path
    start: datetime
    end: datetime
    bounds: tuple[int, int]
    audio_offset: int
    event_pts: tuple[int, int] | None

    @property
    def trimmed_event_pts(self) -> tuple[int, int] | None:
        if self.event_pts is None:
            return None
        first, last = self.event_pts
        return (
            self.event_pts
            if 0 <= first <= last < self.bounds[1] - self.bounds[0]
            else None
        )


@dataclass(frozen=True, slots=True)
class _RecordingStreams:
    video_size: str
    audio_layout: str
    audio_samples: int
    audio_bounds: tuple[int, int] | None
    audio_gap_seconds: float
    video_frames: list[tuple[int, int]]
    largest_video_gap_seconds: float
    frame_period_seconds: float

    def contains(
        self,
        event_pts: tuple[int, int],
        *,
        shift: int = 0,
        source_parts: Sequence[_RecordingStreams] = (),
    ) -> bool:
        first, last = (tick + shift for tick in event_pts)
        covered_through: int | None = None
        # The container can hold a frame on screen across a hole in the source.
        # The join retains each source's cadence, including when it changes at the seam.
        frames = iter(self.video_frames)
        for source in source_parts or (self,):
            period = round(source.frame_period_seconds * VIDEO_CLOCK_TICKS_PER_SECOND)
            for index, (pts, duration) in enumerate(
                islice(frames, len(source.video_frames))
            ):
                # Adjacent decoded timestamps can differ by one MPEG tick after rounding.
                if pts > first and (
                    covered_through is None
                    or pts - covered_through > _RECORDING_PTS_ROUNDING_TOLERANCE_TICKS
                ):
                    return False
                cadence = (
                    _local_frame_period(source.video_frames, index, period)
                    if duration > period
                    else period
                )
                end = pts + min(duration, cadence)
                covered_through = (
                    end if covered_through is None else max(covered_through, end)
                )
                if covered_through > last:
                    return True
        return False


def _local_frame_period(
    frames: Sequence[tuple[int, int]], index: int, period: int
) -> int:
    interval = min(index, len(frames) - 2)
    candidate = frames[interval + 1][0] - frames[interval][0]
    if candidate <= period:
        return period
    # Require consecutive matching intervals so a lone missing frame does not
    # look like a change in cadence. Use the source PTS before any join shifts.
    windows = range(
        max(0, interval - _RECORDING_CADENCE_INTERVALS + 1),
        min(interval, len(frames) - _RECORDING_CADENCE_INTERVALS - 1) + 1,
    )
    for start in windows:
        window = frames[start : start + _RECORDING_CADENCE_INTERVALS + 1]
        if all(
            abs(right[0] - left[0] - candidate)
            <= _RECORDING_PTS_ROUNDING_TOLERANCE_TICKS
            for left, right in pairwise(window)
        ):
            return candidate
    return period


@dataclass(frozen=True, slots=True)
class _SearchEvidence:
    track_id: int
    opened_at: str
    segments: tuple[_Segment, ...]


@dataclass(frozen=True, slots=True)
class _Frame:
    path: Path
    window: VideoFrameWindow


def ffmpeg_process_slots() -> asyncio.Semaphore:
    """
    Create the process budget shared by archives in the same application.

    :return: Semaphore limiting the number of simultaneous FFmpeg processes.
    """
    return asyncio.Semaphore(_MAX_FFMPEG_PROCESSES)


class _FFmpeg:
    def __init__(self, executable: str, slots: asyncio.Semaphore) -> None:
        self._executable = executable
        self._slots = slots

    async def run(
        self,
        *args: str,
        seek_timed_out: asyncio.Event | None = None,
        timeout_seconds: int = _DECODER_BUDGET_SECONDS,
    ) -> bool:
        """
        Run FFmpeg within the archive's shared process limit.

        :param args: FFmpeg arguments.
        :param seek_timed_out: Shared timeout signal for a group of short seeks.
        :param timeout_seconds: Maximum run time for this FFmpeg process.
        :return: Whether FFmpeg exited successfully.
        """
        async with self._slots:
            return await _run_ffmpeg(
                self._executable,
                *args,
                seek_timed_out=seek_timed_out,
                timeout_seconds=timeout_seconds,
            )


class HikvisionArchive:
    """
    Fetch clips via the authenticated ISAPI session and decode them locally.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        ffmpeg: str,
        *,
        recorder_zone: tzinfo | None = None,
        ffmpeg_slots: asyncio.Semaphore | None = None,
    ) -> None:
        self._http = http
        self._ffmpeg = _FFmpeg(ffmpeg, ffmpeg_slots or ffmpeg_process_slots())
        self._recorder_zone = recorder_zone
        self._slots = asyncio.Semaphore(2)

    async def recording(
        self,
        opened_at: datetime,
        *,
        track_id: int,
        confirm_segment: ConfirmRecording | None = None,
    ) -> ArchiveVideo | ArchiveFailure:
        """
        Load a continuous excerpt around the first event from its verified track.

        :param opened_at: First event timestamp carrying its recorder offset.
        :param track_id: Verified recorder archive track.
        :param confirm_segment: Optional check of archive evidence before downloading.
            False rejects a recording ID or end time; a failure can report a
            temporarily unavailable or changed camera.
        :return: Verified MP4 bytes or safe failure details.
        """
        if opened_at.utcoffset() is None:
            return ArchiveFailure("prepare", "missing time zone", retryable=False)
        stage = "prepare"
        progress = _RecordingProgress()
        try:
            zone = self._recorder_zone or opened_at.tzinfo
            origin = opened_at.astimezone(UTC)
            if origin.astimezone(zone).utcoffset() != opened_at.utcoffset():
                return ArchiveFailure(
                    "prepare",
                    "event offset disagrees with archive clock",
                    retryable=False,
                )
            start = (origin - timedelta(seconds=_RECORDING_BEFORE_SECONDS)).astimezone(
                zone
            )
            end_utc = recording_end_at(opened_at)
            end = end_utc.astimezone(zone)
            if start.utcoffset() != end.utcoffset() or any(
                t.replace(fold=0).utcoffset() != t.replace(fold=1).utcoffset()
                for t in (start, end)
            ):
                return ArchiveFailure(
                    "prepare", "ambiguous recorder clock time", retryable=False
                )
            lower, upper = start.replace(tzinfo=None), end.replace(tzinfo=None)
            remaining = (end_utc - datetime.now(UTC)).total_seconds()
            if remaining > 0:
                # Future recorder timestamps must not keep the job waiting indefinitely.
                async with asyncio.timeout(_ARCHIVE_BUDGET_SECONDS):
                    await asyncio.sleep(remaining)
            stage = "queue"
            async with asyncio.timeout(_ARCHIVE_BUDGET_SECONDS), self._slots:
                result = await self._recording_interval(
                    track_id,
                    lower,
                    upper,
                    origin.astimezone(zone).replace(tzinfo=None),
                    end_utc,
                    confirm_segment,
                    progress,
                )
                if isinstance(result, ArchiveVideo):
                    return replace(
                        result,
                        timings=RecordingTimings(mp4_seconds=progress.mp4_seconds),
                    )
                return result
        except _OversizedRecording:
            return ArchiveFailure(
                "download",
                f"recording exceeds {_MAX_RECORDING_MIB} MiB",
                retryable=False,
            )
        except _FFmpegTimeout:
            if progress.fallback is not None:
                return replace(
                    progress.fallback,
                    timings=RecordingTimings(mp4_seconds=progress.mp4_seconds),
                )
            return ArchiveFailure("decode", "FFmpeg timeout", retryable=False)
        except AmbiguousFrameTime:
            return ArchiveFailure(
                "decode",
                "ambiguous video clock time",
                retryable=False,
                invalidates_recording=True,
            )
        except TimeoutError:
            if progress.fallback is not None:
                return replace(
                    progress.fallback,
                    timings=RecordingTimings(mp4_seconds=progress.mp4_seconds),
                )
            return progress.waiting_failure or ArchiveFailure("recording", "deadline")
        except httpx.HTTPError as error:
            return _http_failure("recording", error)
        except OSError, ValueError, OverflowError, NotImplementedError:
            return ArchiveFailure(
                stage, "unable to prepare archive recording", retryable=False
            )

    async def _recording_interval(
        self,
        track_id: int,
        lower: datetime,
        upper: datetime,
        opening: datetime,
        end_utc: datetime,
        confirm_segment: ConfirmRecording | None,
        progress: _RecordingProgress,
    ) -> ArchiveVideo | ArchiveFailure:
        observed: dict[_RecordingKey, _Segment] = {}
        downloaded: tuple[_Segment, ...] = ()
        retry_after: datetime | None = None
        retry_delay = _RECORDING_REDOWNLOAD_SECONDS
        failure: ArchiveFailure | None = None
        missing_segment: ArchiveFailure | None = None
        pending_until = end_utc + timedelta(seconds=_ARCHIVE_BUDGET_SECONDS)
        partial_after = pending_until - timedelta(
            seconds=_PARTIAL_RECORDING_PREPARATION_SECONDS
        )
        tried_partial = False
        with TemporaryDirectory(prefix="hikvision-event-") as folder:
            directory = Path(folder)
            while True:
                try:
                    matches = await self._search(
                        track_id, (lower, upper), interval=True
                    )
                except httpx.HTTPError as error:
                    if progress.fallback is None or not _temporary_recording_error(
                        _http_failure("search", error).http_status
                    ):
                        raise
                    if datetime.now(UTC) >= pending_until:
                        return progress.fallback
                    await asyncio.sleep(_RECHECK_SECONDS)
                    continue
                if isinstance(matches, ArchiveFailure):
                    if (
                        progress.fallback is not None
                        and matches.retryable
                        and _temporary_recording_error(matches.http_status)
                    ):
                        return progress.fallback
                    return matches
                matches = tuple(sorted(matches, key=lambda match: match.start))
                current = observed.copy()
                for match in matches:
                    previous = current.get(match.recording_key)
                    if previous is not None and match.end < previous.end:
                        return _recording_conflict("recording interval changed")
                    current[match.recording_key] = match
                known = sorted(current.values(), key=lambda match: match.start)
                if len(known) > _MAX_RECORDING_PARTS or any(
                    left.end > right.start for left, right in pairwise(known)
                ):
                    return _recording_conflict("conflicting recording intervals")
                now = datetime.now(UTC)
                awaiting_recording = now < pending_until
                allow_partial = now >= partial_after
                redownload = (
                    awaiting_recording
                    and retry_after is not None
                    and retry_after <= now
                )
                ready_to_download = (
                    (len(matches) == len(known) or allow_partial)
                    and (failure is None or awaiting_recording)
                    and (
                        matches != downloaded
                        or redownload
                        or (allow_partial and not tried_partial)
                    )
                )
                if matches and (ready_to_download or missing_segment is not None):
                    evidence = tuple(
                        (
                            sha256(repr(match.recording_key).encode()).hexdigest(),
                            match.end,
                        )
                        for match in matches
                    )
                    with TemporaryDirectory(dir=directory) as attempt:
                        try:
                            result = await self._prepare_recording_parts(
                                matches,
                                evidence,
                                confirm_segment,
                                lower,
                                upper,
                                opening,
                                Path(attempt),
                                progress,
                                partial_after=partial_after,
                                retry=(
                                    (pending_until, failure)
                                    if failure and missing_segment is None
                                    else None
                                ),
                            )
                        except _OversizedRecording as error:
                            if error.excerpt is None:
                                raise
                            return error.excerpt
                        except httpx.HTTPError as error:
                            missing_segment = None
                            result = _http_failure("recording", error)
                            status = result.http_status
                            if (
                                status == HTTPStatus.NOT_FOUND
                                and progress.fallback is not None
                            ):
                                return progress.fallback
                            if not (
                                _temporary_recording_error(status)
                                or (len(matches) > 1 and status == HTTPStatus.NOT_FOUND)
                            ) or (len(matches) == 1 and failure is None):
                                return result
                        else:
                            missing_segment = None
                            if isinstance(result, ArchiveVideo):
                                if (
                                    not result.partial
                                    or datetime.now(UTC) >= pending_until
                                ):
                                    return result
                                progress.fallback = result
                                result = ArchiveFailure(
                                    "recording", "awaiting full recording"
                                )
                            if isinstance(result, ArchiveFailure):
                                if result.awaiting_segment:
                                    missing_segment = result
                                    result = None
                                elif (
                                    result._mp4_limit_reached
                                    and progress.fallback is not None
                                ):
                                    return progress.fallback
                                elif (
                                    result is failure
                                    or not result.retryable
                                    or result.stage not in {"decode", "recording"}
                                ):
                                    return result
                                else:
                                    result = replace(result, retryable=False)
                    if result is not None:
                        failure = result
                    if matches != downloaded:
                        retry_delay = _RECORDING_REDOWNLOAD_SECONDS
                    downloaded = matches
                    tried_partial = allow_partial
                    retry_after = datetime.now(UTC) + timedelta(seconds=retry_delay)
                    retry_delay = min(
                        retry_delay * 2, _MAX_RECORDING_REDOWNLOAD_SECONDS
                    )
                if missing_segment is None:
                    observed = current
                    if datetime.now(UTC) >= pending_until:
                        return (
                            progress.fallback
                            or failure
                            or ArchiveFailure(
                                "recording", "no verified recording", retryable=False
                            )
                        )
                # Missing saved evidence can clear within the preparation budget
                # even for an older clip. Do not retain its unconfirmed snapshot.
                # Preserve the completed result if the budget ends during backoff.
                progress.waiting_failure = missing_segment or failure
                await asyncio.sleep(_RECHECK_SECONDS)
                progress.waiting_failure = missing_segment

    async def _prepare_recording_parts(
        self,
        segments: tuple[_Segment, ...],
        evidence: RecordingEvidence,
        confirm_segment: ConfirmRecording | None,
        lower: datetime,
        upper: datetime,
        opening: datetime,
        directory: Path,
        progress: _RecordingProgress,
        *,
        partial_after: datetime,
        retry: tuple[datetime, ArchiveFailure] | None,
    ) -> ArchiveVideo | ArchiveFailure | None:
        def can_prepare_partial() -> bool:
            return progress.fallback is None and datetime.now(UTC) >= partial_after

        parts: list[_RecordingPart] = []
        download_error: httpx.HTTPError | None = None
        oversized: _OversizedRecording | None = None
        cutoff_failure: ArchiveFailure | None = None
        for index, segment in enumerate(segments):
            if confirm_segment is not None:
                confirmed = await confirm_segment(evidence)
                if isinstance(confirmed, ArchiveFailure):
                    return confirmed
                if not confirmed:
                    return _recording_conflict("recording evidence changed")
            if retry is not None and datetime.now(UTC) >= retry[0]:
                cutoff_failure = retry[1]
                break
            clip = directory / f"source-{index}.ps"
            try:
                downloaded = await self._download(segment, clip)
            except httpx.HTTPError as error:
                status = _http_failure("recording", error).http_status
                if len(segments) == 1 or (
                    not _temporary_recording_error(status)
                    and status != HTTPStatus.NOT_FOUND
                ):
                    raise
                download_error = error
                continue
            except _OversizedRecording as error:
                if len(segments) == 1:
                    raise
                oversized = error
                continue
            if downloaded:
                with progress.measure_mp4():
                    reading = asyncio.create_task(asyncio.to_thread(clip.read_bytes))
                    recording = await _wait_for_file_user(reading)
                    part = await asyncio.to_thread(
                        _recording_part,
                        clip,
                        recording,
                        lower,
                        upper,
                        opening,
                        use_span=len(segments) > 1 or can_prepare_partial(),
                    )
                    del recording
                if part is not None:
                    parts.append(part)

        parts.sort(key=lambda part: part.start)
        if any(left.end > right.start for left, right in pairwise(parts)):
            return _recording_conflict("recording camera times overlap")
        covers_interval = (
            bool(parts) and parts[0].start == lower and parts[-1].end == upper
        )
        full_single = covers_interval and len(parts) == 1
        allow_partial = can_prepare_partial()
        oversized_neighbor = (
            oversized is not None and retry is None and progress.fallback is None
        )
        with progress.measure_mp4():
            if (
                (covers_interval or allow_partial)
                and len(parts) == len(segments) == 2
                and all(left.end == right.start for left, right in pairwise(segments))
                and (joined := _recording_join_parts(parts, opening)) is not None
            ):
                return await _join_recording(
                    self._ffmpeg,
                    parts,
                    joined,
                    directory,
                    progress,
                    partial=not covers_interval,
                    allow_partial=allow_partial,
                )
            single_part = parts[0] if full_single else None
            if single_part is None and (allow_partial or oversized_neighbor):
                single_part = next(
                    (part for part in parts if part.trimmed_event_pts is not None), None
                )
            if single_part is not None:
                result = await _render_recording(
                    self._ffmpeg, single_part, directory, partial=not full_single
                )
                if (
                    oversized is not None
                    and not allow_partial
                    and isinstance(result, ArchiveFailure)
                ):
                    raise oversized
                if (
                    oversized_neighbor
                    and isinstance(result, ArchiveVideo)
                    and result.partial
                ):
                    # A byte-limit failure will not clear as the neighbor grows.
                    # Deliver only the excerpt verified independently of that file.
                    raise _OversizedRecording(excerpt=result)
                if (
                    cutoff_failure is None
                    or isinstance(result, ArchiveVideo)
                    or result.invalidates_recording
                ):
                    return result
        if oversized is not None and not allow_partial:
            raise oversized
        if cutoff_failure is not None:
            return progress.fallback or cutoff_failure
        if download_error is not None:
            raise download_error
        # The recorder has not supplied enough footage to attempt a render.
        # Keep any earlier failure without blocking a newly grown file.
        return None

    async def collage(
        self,
        opened_at: datetime,
        *,
        track_id: int,
        previous_failure: ArchiveFailure | None = None,
    ) -> ArchiveCollage | ArchiveFailure:
        """
        Assemble the three archive frames around the opening event.

        :param opened_at: Event timestamp carrying the recorder's wall-clock offset.
        :param track_id: Verified recorder archive track.
        :param previous_failure: Retryable result from this archive for the same event.
        :return: JPEG and frame times or failure details, with attempt timings.
        """
        event_time = opened_at.isoformat()
        evidence = previous_failure._evidence if previous_failure else None
        observed: dict[_RecordingKey, _Segment] = {}
        if (
            evidence is not None
            and evidence.track_id == track_id
            and evidence.opened_at == event_time
        ):
            observed.update(
                (segment.recording_key, segment) for segment in evidence.segments
            )
        progress = _Progress()
        result = await self._collect(opened_at, track_id, observed, progress)
        result = replace(result, timings=progress.timings())
        if isinstance(result, ArchiveFailure) and result.retryable and observed:
            return replace(
                result,
                _evidence=_SearchEvidence(
                    track_id, event_time, tuple(observed.values())
                ),
            )
        return result

    async def _collect(
        self,
        opened_at: datetime,
        track_id: int,
        observed: dict[_RecordingKey, _Segment],
        progress: _Progress,
    ) -> ArchiveCollage | ArchiveFailure:
        if opened_at.tzinfo is None:
            return ArchiveFailure("prepare", "missing time zone")
        last_failure = None
        has_overlap = False
        try:
            origin = opened_at.astimezone(UTC)
            zone = self._recorder_zone or opened_at.tzinfo
            times = tuple(
                (origin + timedelta(seconds=offset)).astimezone(zone)
                for offset in _FRAME_OFFSETS_SECONDS
            )
            # The tested recorder indexes recordings by local clock digits
            # even when its archive XML labels that clock with a trailing Z.
            if any(
                time.replace(fold=0).utcoffset() != time.replace(fold=1).utcoffset()
                for time in times
            ):
                return ArchiveFailure(
                    "prepare", "ambiguous recorder clock time", retryable=False
                )
            targets = tuple(time.replace(tzinfo=None) for time in times)
            queries = tuple(
                tuple(time.replace(tzinfo=None) for time in group)
                for _, group in groupby(times, datetime.utcoffset)
            )
            loop = asyncio.get_running_loop()
            queue_remaining = float(_ARCHIVE_BUDGET_SECONDS)
            archive_deadline = loop.time() + _ARCHIVE_BUDGET_SECONDS
            async with asyncio.timeout(None) as budget:
                while True:
                    queued_at = loop.time()
                    if queued_at >= archive_deadline:
                        raise TimeoutError
                    progress.enter("queue")
                    budget.reschedule(queued_at + queue_remaining)
                    async with self._slots:
                        queue_wait = loop.time() - queued_at
                        if queue_wait >= queue_remaining:
                            raise TimeoutError
                        queue_remaining -= queue_wait
                        archive_deadline += queue_wait
                        budget.reschedule(archive_deadline)
                        progress.enter("search")
                        for query in queries:
                            matches = await self._search(track_id, query)
                            if isinstance(matches, ArchiveFailure):
                                return matches
                            # Refresh recordings still listed and retain any omitted ones.
                            for segment in matches:
                                observed[segment.recording_key] = segment
                            has_overlap = any(
                                sum(
                                    clip.start <= target < clip.end
                                    for clip in observed.values()
                                )
                                > 1
                                for target in targets
                            )
                        progress.enter("prepare frames")
                        with TemporaryDirectory(
                            prefix="hikvision-frames-"
                        ) as directory:
                            path = Path(directory)
                            frames = await self._locate(
                                tuple(observed.values()), targets, path, progress
                            )
                            if isinstance(frames, ArchiveFailure):
                                if (
                                    not frames.retryable
                                    or frames.http_status in _ARCHIVE_ACCESS_DENIED
                                ):
                                    return replace(
                                        frames,
                                        retryable=frames.retryable and not has_overlap,
                                    )
                                last_failure = frames
                            else:
                                progress.enter("compose")
                                progress.ffmpeg_running = True
                                with progress.measure("ffmpeg"):
                                    jpeg = await _render_collage(
                                        self._ffmpeg, frames, path
                                    )
                                progress.ffmpeg_running = False
                                if jpeg is not None:
                                    return ArchiveCollage(jpeg, times)
                                last_failure = ArchiveFailure(
                                    "compose", "no usable JPEG"
                                )
                    progress.enter("wait")
                    await asyncio.sleep(_RECHECK_SECONDS)
        except _FFmpegTimeout:
            return ArchiveFailure(progress.stage, "FFmpeg timeout", retryable=False)
        except TimeoutError:
            if progress.ffmpeg_running:
                return ArchiveFailure(
                    progress.stage, "archive deadline during FFmpeg", retryable=False
                )
            if progress.stage == "wait" and last_failure is not None:
                return ArchiveFailure(
                    last_failure.stage,
                    f"deadline: {last_failure.reason}",
                    last_failure.http_status,
                    retryable=not has_overlap,
                )
            return ArchiveFailure(progress.stage, "deadline", retryable=not has_overlap)
        except httpx.HTTPError as error:
            return replace(
                _http_failure(progress.stage, error), retryable=not has_overlap
            )
        except OSError:
            return ArchiveFailure(
                progress.stage,
                "local I/O error",
                retryable=not has_overlap,
            )
        except AmbiguousFrameTime:
            return ArchiveFailure(
                "decode", "ambiguous video clock time", retryable=False
            )
        except ValueError, OverflowError:
            return ArchiveFailure(
                progress.stage,
                "invalid data",
                retryable=not has_overlap,
            )
        except NotImplementedError:
            return ArchiveFailure(
                progress.stage, "unsupported operation", retryable=not has_overlap
            )

    async def _search(
        self, track_id: int, targets: tuple[datetime, ...], *, interval: bool = False
    ) -> tuple[_Segment, ...] | ArchiveFailure:
        payload = _search_request(track_id, min(targets), max(targets))
        async with self._http.stream(
            "POST", _SEARCH_PATH, content=payload, headers=_XML_HEADERS
        ) as response:
            response.raise_for_status()
            hosts = _response_hosts(self._http.base_url.host, response)
            body = bytearray()
            async for chunk in response.aiter_bytes(_XML_CHUNK_BYTES):
                body.extend(chunk)
                if len(body) > _MAX_XML_BYTES:
                    raise ValueError(
                        "Recorder archive response exceeds its size limit."
                    )
        root = decode_xml(bytes(body))
        if root.tag != "CMSearchResult" or root.findtext("responseStatus") != "true":
            raise ValueError("Recorder archive search failed.")
        status = root.findtext("responseStatusStrg")
        if status == "MORE":
            return ArchiveFailure(
                "search", "incomplete archive search", retryable=False
            )
        if status not in {"OK", "NO MATCHES"}:
            raise ValueError("Recorder archive search response has no match status.")
        items = root.findall("matchList/searchMatchItem")
        segments: dict[_RecordingKey, _Segment] = {}
        for item in items:
            matched_track = item.findtext("trackID", "").strip()
            if (
                matched_track.isascii()
                and matched_track.isdecimal()
                and matched_track != str(track_id)
            ):
                continue
            try:
                if matched_track != str(track_id):
                    raise ValueError("Archive match has no usable track ID.")
                segment = _segment(item, hosts, track_id)
            except ValueError:
                return ArchiveFailure(
                    "search", "archive match could not be verified", retryable=False
                )
            previous = segments.get(segment.recording_key)
            if previous is not None and previous.end != segment.end:
                return ArchiveFailure(
                    "search",
                    "conflicting recording intervals",
                    retryable=False,
                    invalidates_recording=interval,
                )
            segments[segment.recording_key] = segment
        if (status == "NO MATCHES") == (not items):
            return tuple(
                segment
                for segment in segments.values()
                if (
                    segment.start < max(targets) and min(targets) < segment.end
                    if interval
                    else any(
                        segment.start <= target < segment.end for target in targets
                    )
                )
            )
        raise ValueError("Recorder archive search result contradicts its match status.")

    async def _locate(
        self,
        segments: tuple[_Segment, ...],
        targets: tuple[datetime, ...],
        path: Path,
        progress: _Progress,
    ) -> tuple[Path, ...] | ArchiveFailure:
        covered = tuple(
            {
                frame
                for frame, target in enumerate(targets)
                if segment.start <= target < segment.end
            }
            for segment in segments
        )
        if len(set().union(*covered)) != len(targets):
            return ArchiveFailure("search", "recordings do not cover target times")
        overlap = {
            frame
            for frame in range(len(targets))
            if sum(frame in part for part in covered) > 1
        }
        frames: dict[int, tuple[Path, bytes]] = {}
        failure = ArchiveFailure("decode", "camera clock does not cover target times")
        for index, (segment, segment_targets) in enumerate(zip(segments, covered)):
            clip = path / f"recording-{index}.bin"
            competing = segment_targets & overlap
            progress.enter("verify overlap" if competing else "download")
            try:
                with progress.measure("transfer"):
                    downloaded = await self._download(segment, clip)
            except _OversizedRecording:
                # Its target frames cannot be verified, even via an overlapping clip.
                return ArchiveFailure(
                    progress.stage,
                    f"recording exceeds {_MAX_RECORDING_MIB} MiB",
                    retryable=False,
                )
            except httpx.HTTPError as error:
                failure = _http_failure(progress.stage, error)
                if competing:
                    return replace(failure, retryable=False)
                if failure.http_status in _ARCHIVE_ACCESS_DENIED:
                    return failure
                continue
            if not downloaded:
                failure = ArchiveFailure(progress.stage, "empty recording")
                if competing:
                    return replace(failure, retryable=False)
                continue
            progress.enter("verify overlap" if competing else "decode")
            windows = await _clip_windows(clip, targets)
            candidates = {
                frame: _Frame(path / f"frame-{index}-{frame}.jpg", window)
                for frame, window in enumerate(windows)
                if window is not None and frame in segment_targets
            }
            checked: set[int] = set()
            failure = ArchiveFailure(
                "decode", "camera clock does not cover target times"
            )
            if candidates:
                progress.ffmpeg_running = True
                with progress.measure("ffmpeg"):
                    decoded = await _extract_frames(
                        self._ffmpeg,
                        clip,
                        tuple(candidates.values()),
                        allow_seek=not overlap,
                    )
                progress.ffmpeg_running = False
                failure = ArchiveFailure(
                    "decode",
                    "frames unavailable at target times"
                    if decoded
                    else "FFmpeg could not extract frames",
                )
                for frame, candidate in candidates.items():
                    jpeg = _read_jpeg(candidate.path)
                    if jpeg is None:
                        continue
                    checked.add(frame)
                    # A clock rollback can repeat a second across separate clips.
                    previous = frames.setdefault(frame, (candidate.path, jpeg))
                    if previous[1] != jpeg:
                        return ArchiveFailure(
                            "verify overlap",
                            "recordings disagree on a frame",
                            retryable=False,
                        )
            if not competing <= checked:
                return ArchiveFailure("verify overlap", failure.reason, retryable=False)
        if len(frames) != len(targets):
            return failure
        return tuple(frames[frame][0] for frame in range(len(targets)))

    async def _download(self, segment: _Segment, clip: Path) -> bool:
        request = ET.Element("downloadRequest")
        ET.SubElement(request, "playbackURI").text = segment.reference
        async with self._http.stream(
            "POST", _DOWNLOAD_PATH, content=ET.tostring(request), headers=_XML_HEADERS
        ) as response:
            response.raise_for_status()
            return await _write_clip(clip, response)


def _http_failure(stage: str, error: httpx.HTTPError) -> ArchiveFailure:
    if isinstance(error, RecorderAuthenticationError):
        return ArchiveFailure(
            stage, "unsupported recorder authentication", HTTPStatus.UNAUTHORIZED
        )
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return ArchiveFailure(stage, f"HTTP {status}", status)
    if isinstance(error, httpx.TimeoutException):
        return ArchiveFailure(stage, "recorder request timeout")
    if isinstance(error, httpx.ConnectError):
        return ArchiveFailure(stage, "recorder connection failed")
    return ArchiveFailure(stage, "recorder HTTP error")


def _search_request(track_id: int, first: datetime, last: datetime) -> bytes:
    start = first - timedelta(seconds=_SEARCH_BEFORE_SECONDS)
    end = last + timedelta(seconds=_SEARCH_AFTER_SECONDS)
    request = ET.Element("CMSearchDescription")
    ET.SubElement(request, "searchID").text = str(uuid4())
    ET.SubElement(ET.SubElement(request, "trackIDList"), "trackID").text = str(track_id)
    span = ET.SubElement(ET.SubElement(request, "timeSpanList"), "timeSpan")
    ET.SubElement(span, "startTime").text = start.isoformat(timespec="seconds") + "Z"
    ET.SubElement(span, "endTime").text = end.isoformat(timespec="seconds") + "Z"
    ET.SubElement(request, "maxResults").text = "20"
    ET.SubElement(request, "searchResultPostion").text = "0"
    return ET.tostring(request)


def _response_hosts(host: str, response: httpx.Response) -> set[str]:
    hosts = {_canonical_host(host)}
    stream = response.extensions.get("network_stream")
    if stream is not None:
        peer = stream.get_extra_info("server_addr")
        if isinstance(peer, tuple) and peer and isinstance(peer[0], str):
            hosts.add(_canonical_host(peer[0]))
    return hosts


def _canonical_host(host: str) -> str:
    try:
        return str(ip_address(host))
    except ValueError:
        return host.rstrip(".").lower()


def _segment(item: ET.Element, hosts: set[str], track_id: int) -> _Segment:
    reference = item.findtext("mediaSegmentDescriptor/playbackURI", "")
    url = urlsplit(reference)
    if (
        url.scheme != "rtsp"
        or url.hostname is None
        or _canonical_host(url.hostname) not in hosts
        or url.username is not None
        or url.path.rstrip("/").lower() != f"/streaming/tracks/{track_id}"
        or url.fragment
        or url.port == 0
    ):
        raise ValueError("Unexpected archive playback reference.")
    query = parse_qsl(url.query, keep_blank_values=True)
    start = _archive_boundary(item, query, "start")
    end = _archive_boundary(item, query, "end")
    if start >= end:
        raise ValueError("Invalid archive playback interval.")
    # An in-progress named recording can acquire a new end time and size.
    if any(key.lower() == "name" and value for key, value in query):
        identity = tuple(
            sorted(
                (key, value)
                for key, value in query
                if key.lower() not in {"endtime", "size"}
            )
        )
        resource = url._replace(query="").geturl()
    else:
        identity, resource = (), reference
    return _Segment(reference, start, end, (resource, start, identity))


def _archive_boundary(
    item: ET.Element, query: list[tuple[str, str]], edge: str
) -> datetime:
    span_time = datetime.fromisoformat(
        item.findtext(f"timeSpan/{edge}Time", "")
    ).replace(tzinfo=None)
    reference_times = [value for key, value in query if key.lower() == f"{edge}time"]
    if len(reference_times) > 1 or (
        reference_times
        and datetime.strptime(reference_times[0], "%Y%m%dT%H%M%SZ") != span_time
    ):
        raise ValueError(
            "Archive search and playback reference disagree on the clip time."
        )
    return span_time


async def _write_clip(path: Path, response: httpx.Response) -> bool:
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding == "identity" and "Transfer-Encoding" not in response.headers:
        with suppress(ValueError):
            if int(response.headers.get("Content-Length", "")) > _MAX_RECORDING_BYTES:
                raise _OversizedRecording
    size = 0
    with path.open("wb") as output:
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > _MAX_RECORDING_BYTES:
                raise _OversizedRecording
            output.write(chunk)
    return size > 0


async def _clip_windows(
    clip: Path, targets: tuple[datetime, ...]
) -> tuple[VideoFrameWindow | None, ...]:
    reading = asyncio.get_running_loop().run_in_executor(None, clip.read_bytes)
    recording = await _wait_for_file_user(reading)
    return await asyncio.to_thread(frame_windows, recording, targets)


def _recording_conflict(reason: str) -> ArchiveFailure:
    return ArchiveFailure("search", reason, retryable=False, invalidates_recording=True)


def _temporary_recording_error(status: int | None) -> bool:
    return (
        status is None
        or status >= HTTPStatus.INTERNAL_SERVER_ERROR
        or status in {HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS}
    )


def _recording_join_parts(
    parts: list[_RecordingPart], opening: datetime
) -> list[_RecordingPart] | None:
    left, right = parts
    gap = (right.start - left.end).total_seconds()
    event_in_tail = left.end <= opening < right.start
    start, end = left.bounds
    event_needs_tail = event_in_tail or (
        left.event_pts is not None and left.event_pts[1] >= end - start
    )
    if gap == 0 and not event_needs_tail:
        return parts
    if gap > _MAX_RECORDING_JOIN_TAIL_SECONDS:
        return None
    # Camera clock stamps can be sparse even across a continuous file boundary.
    # Try the tail through the next file's first stamp. Each encode and the
    # joined decode must still confirm the duration and video continuity.
    # A positive gap of even one camera tick allows the last marked frame in
    # the first file to participate in the seam check.
    end += round(gap * VIDEO_CLOCK_TICKS_PER_SECOND)
    if end >= VIDEO_PTS_MODULUS:
        return None
    event_pts = left.event_pts
    if event_in_tail:
        # The second file's first stamp and the decoded seam constrain the
        # continuation of the first clock. Verify it on the joined video.
        until_right = (right.start - opening).total_seconds()
        event = end - start - round(until_right * VIDEO_CLOCK_TICKS_PER_SECOND)
        tick = round(
            _RECORDING_JOIN_CLOCK_TOLERANCE_SECONDS * VIDEO_CLOCK_TICKS_PER_SECOND
        )
        event_pts = event - tick, event + tick
    return [
        replace(left, end=right.start, bounds=(start, end), event_pts=event_pts),
        right,
    ]


def _recording_part(
    clip: Path,
    recording: bytes,
    lower: datetime,
    upper: datetime,
    opening: datetime,
    *,
    use_span: bool,
) -> _RecordingPart | None:
    start, end = lower, upper
    timing = recording_timing(recording, start, end, event_at=opening)
    if timing is None and use_span and (span := recording_span(recording)) is not None:
        start, end = max(lower, span[0]), min(upper, span[1])
        if start < end and (start, end) != (lower, upper):
            timing = recording_timing(recording, start, end, event_at=opening)
    if timing is None:
        return None
    return _RecordingPart(
        clip,
        start,
        end,
        timing.bounds,
        archive_audio_offset(recording, timing.bounds),
        timing.event_pts,
    )


async def _render_recording(
    ffmpeg: _FFmpeg,
    part: _RecordingPart,
    directory: Path,
    *,
    partial: bool,
) -> ArchiveVideo | ArchiveFailure:
    event_pts = part.trimmed_event_pts
    if event_pts is None:
        return ArchiveFailure("recording", "event time is outside the verified bounds")
    output = directory / "event.mp4"
    result = await _encode_recording(
        ffmpeg,
        part.clip,
        part.bounds,
        output,
        part.audio_offset,
        timeout_seconds=_ARCHIVE_BUDGET_SECONDS if partial else _DECODER_BUDGET_SECONDS,
    )
    if isinstance(result, ArchiveFailure):
        return result
    if not result.contains(event_pts):
        return ArchiveFailure("recording", "event is outside the decoded recording")
    return await _read_recording(output, partial=partial)


async def _join_recording(
    ffmpeg: _FFmpeg,
    originals: list[_RecordingPart],
    parts: list[_RecordingPart],
    directory: Path,
    progress: _RecordingProgress,
    *,
    partial: bool,
    allow_partial: bool,
) -> ArchiveVideo | ArchiveFailure:
    event_index: int | None = None
    streams: list[_RecordingStreams] = []
    failure: ArchiveFailure | None = None
    input_paths = [directory / f"part-{index}.mp4" for index in range(len(parts))]
    for index, (original, part, output) in enumerate(
        zip(originals, parts, input_paths, strict=True)
    ):
        if (
            original != part
            and progress.fallback is None
            and original.trimmed_event_pts is not None
        ):
            fallback = await _render_recording(
                ffmpeg, original, directory, partial=True
            )
            if isinstance(fallback, ArchiveVideo):
                progress.fallback = fallback
        verified = await _encode_recording(
            ffmpeg, part.clip, part.bounds, output, part.audio_offset
        )
        if isinstance(verified, ArchiveFailure):
            failure = verified
            if not allow_partial:
                if not verified.retryable and progress.fallback is not None:
                    return progress.fallback
                return failure
            continue
        streams.append(verified)
        if part.event_pts is not None:
            trimmed_event = part.trimmed_event_pts
            contained = trimmed_event is not None and verified.contains(trimmed_event)
            if (
                not contained
                and original.event_pts is not None
                and trimmed_event is not None
            ):
                continue
            event_index = index
            if contained and original == part and progress.fallback is None:
                progress.fallback = await _read_recording(output, partial=True)

    audio_parts = [
        index for index, stream in enumerate(streams) if stream.audio_bounds is not None
    ]
    audio_layouts = {streams[index].audio_layout for index in audio_parts}
    if (
        failure is None
        and event_index is not None
        and len({part.video_size for part in streams}) == 1
        and len(audio_layouts) <= 1
    ):
        listing = directory / "parts.txt"
        durations = [
            (right.start - left.start).total_seconds()
            for left, right in pairwise(parts)
        ] + [(parts[-1].end - parts[-1].start).total_seconds()]
        left, right = streams
        # The seam follows the first file's cadence. The concat offset can
        # move the decoded timestamp by one MPEG tick when rounded.
        seam_interval_limit = (
            left.frame_period_seconds
            + _RECORDING_JOIN_CLOCK_TOLERANCE_SECONDS
            + _RECORDING_PTS_ROUNDING_TOLERANCE_TICKS / VIDEO_CLOCK_TICKS_PER_SECOND
        )
        seam_gap = (
            durations[0]
            + (right.video_frames[0][0] - sum(left.video_frames[-1]))
            / VIDEO_CLOCK_TICKS_PER_SECOND
        )
        audio_seam_gap = 0.0
        if left.audio_bounds is not None and right.audio_bounds is not None:
            audio_seam_gap = (
                durations[0]
                + (right.audio_bounds[0] - left.audio_bounds[1])
                / _RECORDING_AUDIO_SAMPLE_RATE_HZ
            )
        # Keep the verified trim origin even if the first packet starts later.
        listing.write_text(
            "".join(
                f"file '{path.name}'\ninpoint 0\nduration {duration:.6f}\n"
                for path, duration in zip(input_paths, durations, strict=True)
            ),
            encoding="ascii",
        )
        output = directory / "event.mp4"
        inputs = [
            "-protocol_whitelist",
            "file,pipe",
            "-f",
            "concat",
            "-safe",
            "1",
            "-i",
            str(listing),
        ]
        audio_index = None
        offset = 0.0
        if len(audio_parts) == 1:
            audio_index = audio_parts[0]
            offset = sum(durations[:audio_index])
            # Concat takes its stream layout from the first file. Map the
            # original audio separately so a video-only file cannot drop it.
            inputs = [
                "-copyts",
                *inputs,
                "-itsoffset",
                f"{offset:.6f}",
                "-protocol_whitelist",
                "file,pipe",
                "-i",
                str(input_paths[audio_index]),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
            ]
        # The muxer can safely adjust slightly overlapping AAC priming timestamps.
        # Verify the decoded output below.
        if (
            seam_gap <= _RECORDING_JOIN_CLOCK_TOLERANCE_SECONDS
            and audio_seam_gap <= _RECORDING_DURATION_TOLERANCE_SECONDS
            and await ffmpeg.run(
                *inputs,
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-fs",
                str(_MAX_MP4_BYTES),
                str(output),
                timeout_seconds=_ARCHIVE_BUDGET_SECONDS,
            )
        ):
            expected = (parts[-1].end - parts[0].start).total_seconds()
            verified = await _validate_recording(ffmpeg, output, expected)
            if isinstance(verified, ArchiveFailure):
                failure = verified
            elif (
                len(verified.video_frames)
                == sum(len(part.video_frames) for part in streams)
                and verified.audio_layout == next(iter(audio_layouts), "")
                and (
                    audio_index is None
                    or _preserves_audio_position(
                        verified, left, streams[audio_index], offset
                    )
                )
                and verified.audio_gap_seconds
                <= max(
                    _RECORDING_DURATION_TOLERANCE_SECONDS,
                    left.audio_gap_seconds,
                    right.audio_gap_seconds,
                )
                and verified.largest_video_gap_seconds
                <= max(
                    seam_interval_limit,
                    *(stream.largest_video_gap_seconds for stream in streams),
                )
                and abs(
                    verified.audio_samples - sum(part.audio_samples for part in streams)
                )
                <= _RECORDING_DURATION_TOLERANCE_SECONDS
                * _RECORDING_AUDIO_SAMPLE_RATE_HZ
            ):
                event_pts = parts[event_index].event_pts
                assert event_pts is not None
                # The muxer can shift the track origin. Match the first frame
                # of the event's source in the decoded, concatenated track.
                first = sum(len(part.video_frames) for part in streams[:event_index])
                shift = (
                    verified.video_frames[first][0]
                    - streams[event_index].video_frames[0][0]
                )
                if verified.contains(event_pts, shift=shift, source_parts=streams):
                    return await _read_recording(output, partial=partial)

    if progress.fallback is not None and (
        allow_partial or (failure is not None and not failure.retryable)
    ):
        return progress.fallback
    return failure or ArchiveFailure("decode", "could not verify joined MP4")


def _preserves_audio_position(
    result: _RecordingStreams,
    first: _RecordingStreams,
    audio_source: _RecordingStreams,
    offset_seconds: float,
) -> bool:
    if result.audio_bounds is None or audio_source.audio_bounds is None:
        return False
    # Muxing may shift the entire clip. Verify audio against the output video origin.
    video_shift = (
        result.video_frames[0][0] - first.video_frames[0][0]
    ) / VIDEO_CLOCK_TICKS_PER_SECOND
    shift_samples = round(
        (offset_seconds + video_shift) * _RECORDING_AUDIO_SAMPLE_RATE_HZ
    )
    tolerance_samples = (
        _RECORDING_JOIN_CLOCK_TOLERANCE_SECONDS * _RECORDING_AUDIO_SAMPLE_RATE_HZ
    )
    return all(
        abs(actual - expected - shift_samples) <= tolerance_samples
        for actual, expected in zip(
            result.audio_bounds, audio_source.audio_bounds, strict=True
        )
    )


async def _read_recording(output: Path, *, partial: bool = False) -> ArchiveVideo:
    reading = asyncio.create_task(asyncio.to_thread(output.read_bytes))
    return ArchiveVideo(await _wait_for_file_user(reading), partial=partial)


async def _encode_recording(
    ffmpeg: _FFmpeg,
    clip: Path,
    bounds: tuple[int, int],
    output: Path,
    audio_offset: int,
    *,
    timeout_seconds: int = _ARCHIVE_BUDGET_SECONDS,
) -> _RecordingStreams | ArchiveFailure:
    start, end = bounds
    expected = (end - start) / VIDEO_CLOCK_TICKS_PER_SECOND
    clock = f"mod(PTS+{VIDEO_PTS_MODULUS}\\,{VIDEO_PTS_MODULUS})"
    # Use the clip boundary as the common origin, including when audio starts late.
    filters = (
        f"settb=1/{VIDEO_CLOCK_TICKS_PER_SECOND},"
        f"setpts={clock},trim=start_pts={start}:end_pts={end},setpts=PTS-{start}"
    )
    audio_filters = (
        f"asettb=1/{VIDEO_CLOCK_TICKS_PER_SECOND},"
        f"asetpts=mod(PTS+{VIDEO_PTS_MODULUS + audio_offset}\\,{VIDEO_PTS_MODULUS})"
        f"-{start},atrim=start=0:end={expected:.6f}"
    )
    rendered = await ffmpeg.run(
        "-xerror",
        "-copyts",
        "-protocol_whitelist",
        "file,pipe",
        "-f",
        "mpeg",
        # A quiet archive can declare its first audio stream well after video starts.
        "-probesize",
        str(_MAX_RECORDING_BYTES),
        "-analyzeduration",
        str(_RECORDING_PROBE_DURATION_US),
        "-i",
        str(clip),
        "-map",
        "0:v:0",
        "-map",
        "0:i:0x1c0?" if audio_offset else "0:a:0?",
        "-vf",
        filters,
        "-af",
        audio_filters,
        "-c:a",
        "aac",
        "-ar",
        str(_RECORDING_AUDIO_SAMPLE_RATE_HZ),
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-fps_mode",
        "vfr",
        "-enc_time_base:v",
        f"1:{VIDEO_CLOCK_TICKS_PER_SECOND}",
        "-movflags",
        "+faststart",
        "-fs",
        str(_MAX_MP4_BYTES),
        str(output),
        timeout_seconds=timeout_seconds,
    )
    if not rendered:
        size = output.stat().st_size if output.is_file() else 0
        return ArchiveFailure(
            "decode",
            "FFmpeg could not render the recording",
            retryable=size < _MAX_MP4_BYTES,
            _mp4_limit_reached=size >= _MAX_MP4_BYTES,
        )
    return await _validate_recording(ffmpeg, output, expected)


async def _validate_recording(
    ffmpeg: _FFmpeg, output: Path, expected: float
) -> _RecordingStreams | ArchiveFailure:
    size = output.stat().st_size if output.is_file() else 0
    frames = output.with_suffix(".frames.txt")
    if (
        0 < size <= _MAX_MP4_BYTES
        and await ffmpeg.run(
            "-xerror",
            "-copyts",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(output),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c:a",
            "pcm_s16le",
            "-c:v",
            "wrapped_avframe",
            "-fps_mode",
            "passthrough",
            "-enc_time_base:v",
            f"1:{VIDEO_CLOCK_TICKS_PER_SECOND}",
            "-f",
            "framecrc",
            str(frames),
            timeout_seconds=_ARCHIVE_BUDGET_SECONDS,
        )
        and frames.is_file()
    ):
        streams = _recording_streams(frames, expected)
        if streams is not None:
            return streams
    return ArchiveFailure(
        "decode",
        "incomplete or oversized MP4",
        retryable=size < _MAX_MP4_BYTES,
        _mp4_limit_reached=size >= _MAX_MP4_BYTES,
    )


def _recording_streams(frames: Path, expected: float) -> _RecordingStreams | None:
    video: list[tuple[int, int]] = []
    video_size = audio_layout = ""
    audio_samples = audio_gap = 0
    audio_start: int | None = None
    audio_end: int | None = None
    with frames.open(encoding="ascii") as frame_log:
        for line in frame_log:
            if line.startswith("#dimensions 0:"):
                video_size = line.partition(":")[2].strip()
            elif line.startswith("#channel_layout_name 1:"):
                audio_layout = line.partition(":")[2].strip()
            elif not line.startswith("#"):
                stream, _, pts, packet_duration, *_ = line.split(",")
                if stream.strip() == "0":
                    video.append((int(pts), int(packet_duration)))
                elif stream.strip() == "1":
                    audio_pts, samples = int(pts), int(packet_duration)
                    if audio_end is not None:
                        audio_gap = max(audio_gap, audio_pts - audio_end)
                    else:
                        audio_start = audio_pts
                    audio_end = audio_pts + samples
                    audio_samples += samples
    gaps = [right[0] - left[0] for left, right in pairwise(video)]
    if not gaps or min(gaps) <= 0:
        return None
    duration = (sum(video[-1]) - video[0][0]) / VIDEO_CLOCK_TICKS_PER_SECOND
    if abs(duration - expected) > _RECORDING_DURATION_TOLERANCE_SECONDS:
        return None
    if max(gaps) > min(
        _MAX_RECORDING_FRAME_GAP_SECONDS * VIDEO_CLOCK_TICKS_PER_SECOND,
        max(
            _RECORDING_GAP_TOLERANCE_SECONDS * VIDEO_CLOCK_TICKS_PER_SECOND,
            _RECORDING_GAP_FRAME_PERIODS * median(gaps),
        ),
    ):
        return None
    return _RecordingStreams(
        video_size,
        audio_layout,
        audio_samples,
        (audio_start, audio_end)
        if audio_start is not None and audio_end is not None
        else None,
        audio_gap / _RECORDING_AUDIO_SAMPLE_RATE_HZ,
        video,
        max(gaps) / VIDEO_CLOCK_TICKS_PER_SECOND,
        median(gaps) / VIDEO_CLOCK_TICKS_PER_SECOND,
    )


async def _wait_for_file_user[T](work: asyncio.Future[T]) -> T:
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # Keep the temporary directory alive until the file user has finished.
        while not work.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait((work,))
        if not work.cancelled():
            work.exception()
        raise


async def _extract_frames(
    ffmpeg: _FFmpeg, clip: Path, frames: tuple[_Frame, ...], *, allow_seek: bool
) -> bool:
    if (
        allow_seek
        and len(frames) == len(_FRAME_OFFSETS_SECONDS)
        and all(
            frame.window.seekable
            and frame.window.start > _SEEK_LEAD_SECONDS * VIDEO_CLOCK_TICKS_PER_SECOND
            for frame in frames
        )
    ):
        if await _seek_frames(ffmpeg, clip, frames):
            return True
        # An unsuccessful seek may still have written an output. The full
        # decode and its earlier-frame fallback must only see their own files.
        for frame in frames:
            frame.path.unlink(missing_ok=True)

    decoded = await _decode_frames(ffmpeg, clip, frames, earlier=False)
    fallback = tuple(
        frame
        for frame in frames
        if frame.window.start != frame.window.preferred
        and _read_jpeg(frame.path) is None
    )
    if fallback:
        recovered = await _decode_frames(ffmpeg, clip, fallback, earlier=True)
        return decoded and recovered
    return decoded


async def _seek_frames(ffmpeg: _FFmpeg, clip: Path, frames: tuple[_Frame, ...]) -> bool:
    timed_out = asyncio.Event()

    async def seek(frame: _Frame) -> bool:
        seek_at = frame.window.start / VIDEO_CLOCK_TICKS_PER_SECOND - _SEEK_LEAD_SECONDS
        return await _decode_frames(
            ffmpeg,
            clip,
            (frame,),
            earlier=False,
            seek_at=seek_at,
            seek_timed_out=timed_out,
        )

    try:
        async with asyncio.TaskGroup() as group:
            seeks = tuple(group.create_task(seek(frame)) for frame in frames)
    except ExceptionGroup as errors:
        if not all(
            isinstance(error, (_FFmpegTimeout, OSError)) for error in errors.exceptions
        ):
            raise
        if timed_out.is_set():
            raise _FFmpegTimeout from None
        raise errors.exceptions[0] from None
    return all(task.result() for task in seeks) and all(
        _read_jpeg(frame.path) is not None for frame in frames
    )


async def _decode_frames(
    ffmpeg: _FFmpeg,
    clip: Path,
    frames: tuple[_Frame, ...],
    *,
    earlier: bool,
    seek_at: float | None = None,
    seek_timed_out: asyncio.Event | None = None,
) -> bool:
    names = "".join(f"[source{index}]" for index in range(len(frames)))
    split = f",split={len(frames)}" if len(frames) > 1 else ""
    bound = ""
    if seek_at is not None:
        # A missed seek must stop at the end of this window, not the clip.
        bound = (
            f",setpts=mod(PTS+{VIDEO_PTS_MODULUS}\\,{VIDEO_PTS_MODULUS})"
            f",trim=end_pts={frames[0].window.end}"
        )
    filters = [f"[0:v:0]settb=1/{VIDEO_CLOCK_TICKS_PER_SECOND}{bound}{split}{names}"]
    outputs: list[str] = []
    for index, frame in enumerate(frames):
        # Both ends use the recorder clock. Compare them modulo the MPEG
        # clock to tolerate FFmpeg unwrapping and unrelated audio timestamps.
        selection = frame.window
        start, end = (
            (selection.start, selection.preferred)
            if earlier
            else (selection.preferred, selection.end)
        )
        window = (end - start) % VIDEO_PTS_MODULUS
        delta = f"mod(pts-{start}+{VIDEO_PTS_MODULUS},{VIDEO_PTS_MODULUS})"
        within_window = f"lt({delta},{window})"
        if seek_at is not None:
            # Require the first decoded frame to precede the entire window.
            lead = f"mod({selection.start}-start_pts+{VIDEO_PTS_MODULUS},{VIDEO_PTS_MODULUS})"
            within_window += f"*between({lead},1,{VIDEO_PTS_MODULUS // 2})"
        reverse = "reverse," if earlier else ""
        filters.append(
            f"[source{index}]select='{within_window}',"
            f"{reverse}select=not(n),setpts=PTS-STARTPTS,scale=800:-2,format=yuvj420p[frame{index}]"
        )
        outputs.extend(
            (
                "-map",
                f"[frame{index}]",
                "-update",
                "1",
                "-frames:v",
                "1",
                str(frame.path),
            )
        )
    seek = (
        (
            "-xerror",
            "-seek_timestamp",
            "1",
            "-ss",
            f"{seek_at:.6f}",
            "-noaccurate_seek",
            "-threads",
            "1",
        )
        if seek_at is not None
        else ()
    )
    return await ffmpeg.run(
        "-copyts",
        "-protocol_whitelist",
        "file,pipe",
        "-f",
        "mpeg",
        *seek,
        "-i",
        str(clip),
        "-filter_complex",
        ";".join(filters),
        *outputs,
        seek_timed_out=seek_timed_out,
    )


async def _render_collage(
    ffmpeg: _FFmpeg, frames: tuple[Path, ...], directory: Path
) -> bytes | None:
    output = directory / "collage.jpg"
    inputs = [
        parameter
        for frame in frames
        for parameter in (
            "-protocol_whitelist",
            "file,pipe",
            "-f",
            "mjpeg",
            "-i",
            str(frame),
        )
    ]
    joined = "".join(f"[{index}:v:0]" for index in range(len(frames)))
    if await ffmpeg.run(
        *inputs,
        "-filter_complex",
        f"{joined}vstack=inputs={len(frames)}[collage]",
        "-map",
        "[collage]",
        "-update",
        "1",
        "-frames:v",
        "1",
        str(output),
    ):
        return _read_jpeg(output)
    return None


async def _run_ffmpeg(
    ffmpeg: str,
    *args: str,
    seek_timed_out: asyncio.Event | None = None,
    timeout_seconds: int = _DECODER_BUDGET_SECONDS,
) -> bool:
    started = asyncio.create_task(
        _start_ffmpeg(ffmpeg, *args, seek_timed_out=seek_timed_out)
    )
    process = None
    try:
        process = await asyncio.shield(started)
        if process is None:
            return False
        async with asyncio.timeout(timeout_seconds):
            return await process.wait() == 0
    except TimeoutError:
        if seek_timed_out is not None:
            # Stop queued siblings even while the timed-out process is exiting.
            seek_timed_out.set()
        raise _FFmpegTimeout from None
    finally:
        if process is None or process.returncode is None:
            await _wait_for_file_user(asyncio.create_task(_stop_ffmpeg(started)))


async def _start_ffmpeg(
    ffmpeg: str,
    *args: str,
    seek_timed_out: asyncio.Event | None,
    stdout: int = asyncio.subprocess.DEVNULL,
) -> asyncio.subprocess.Process | None:
    if seek_timed_out is not None and seek_timed_out.is_set():
        return None
    try:
        return await asyncio.create_subprocess_exec(
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            *args,
            stdout=stdout,
            stderr=asyncio.subprocess.DEVNULL,
            env={
                key: os.environ[key]
                for key in ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR")
                if key in os.environ
            },
        )
    except OSError, NotImplementedError:
        if seek_timed_out is None:
            raise
        return None


async def _stop_ffmpeg(
    started: asyncio.Task[asyncio.subprocess.Process | None],
) -> None:
    # The OS can start the process even if the archive was already cancelled.
    try:
        process = await started
    except OSError, NotImplementedError:
        return
    if process is not None and process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()


def _read_jpeg(path: Path) -> bytes | None:
    if not path.is_file() or path.stat().st_size > _MAX_JPEG_BYTES:
        return None
    jpeg = path.read_bytes()
    return jpeg if jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9") else None
