"""
Look up and assemble frames from a Hikvision recorder's local archive.
"""

import asyncio
import os
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from http import HTTPStatus
from ipaddress import ip_address
from itertools import groupby
from pathlib import Path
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
    frame_windows,
)

_SEARCH_PATH = "/ISAPI/ContentMgmt/search"
_DOWNLOAD_PATH = "/ISAPI/ContentMgmt/download"
_XML_HEADERS = {"Content-Type": "application/xml"}
_ARCHIVE_BUDGET_SECONDS = 60
_ARCHIVE_ACCESS_DENIED = {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}
_DECODER_BUDGET_SECONDS = 24
_MAX_FFMPEG_PROCESSES = 4
_SEEK_LEAD_SECONDS = 2
_RECHECK_SECONDS = 2
_FRAME_OFFSETS_SECONDS = (-1, 1, 6)
_SEARCH_BEFORE_SECONDS = 3
_SEARCH_AFTER_SECONDS = 2
_MAX_XML_BYTES = 256 * 1024
_MAX_RECORDING_MIB = 96
_MAX_RECORDING_BYTES = _MAX_RECORDING_MIB * 1024 * 1024
_MAX_JPEG_BYTES = 1024 * 1024
_XML_CHUNK_BYTES = 64 * 1024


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
class ArchiveFailure:
    """
    Describe where collage acquisition stopped using safe diagnostic values.
    """

    stage: str
    reason: str
    http_status: int | None = None
    retryable: bool = True
    _evidence: _SearchEvidence | None = field(default=None, repr=False, compare=False)
    timings: ArchiveTimings = field(
        default_factory=ArchiveTimings, repr=False, compare=False
    )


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


type _RecordingKey = tuple[str, datetime, tuple[tuple[str, str], ...]]


@dataclass(frozen=True, slots=True)
class _Segment:
    reference: str
    start: datetime
    end: datetime
    recording_key: _RecordingKey


@dataclass(frozen=True, slots=True)
class _SearchEvidence:
    track_id: int
    opened_at: str
    segments: tuple[_Segment, ...]


@dataclass(frozen=True, slots=True)
class _Frame:
    path: Path
    window: VideoFrameWindow


class _FFmpeg:
    def __init__(self, executable: str) -> None:
        self._executable = executable
        self._slots = asyncio.Semaphore(_MAX_FFMPEG_PROCESSES)

    async def run(
        self, *args: str, seek_timed_out: asyncio.Event | None = None
    ) -> bool:
        """
        Run FFmpeg within the archive's shared process limit.

        :param args: FFmpeg arguments.
        :param seek_timed_out: Shared timeout signal for a group of short seeks.
        :return: Whether FFmpeg exited successfully.
        """
        async with self._slots:
            return await _run_ffmpeg(
                self._executable, *args, seek_timed_out=seek_timed_out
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
    ) -> None:
        self._http = http
        self._ffmpeg = _FFmpeg(ffmpeg)
        self._recorder_zone = recorder_zone
        self._slots = asyncio.Semaphore(2)

    async def collage(
        self,
        opened_at: datetime,
        *,
        track_id: int,
        previous_failure: ArchiveFailure | None = None,
    ) -> ArchiveCollage | ArchiveFailure:
        """
        Assemble the three Hall archive frames around the opening event.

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
            # The tested recorder indexes Hall recordings by local clock digits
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
            progress.enter("queue")
            loop = asyncio.get_running_loop()
            async with asyncio.timeout(_ARCHIVE_BUDGET_SECONDS) as budget:
                async with self._slots:
                    # Time spent waiting for a slot has its own deadline.
                    budget.reschedule(loop.time() + _ARCHIVE_BUDGET_SECONDS)
                    while True:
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
        self, track_id: int, targets: tuple[datetime, ...]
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
                    "search", "conflicting recording intervals", retryable=False
                )
            segments[segment.recording_key] = segment
        if (status == "NO MATCHES") == (not items):
            return tuple(
                segment
                for segment in segments.values()
                if any(segment.start <= target < segment.end for target in targets)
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
        outputs.extend(("-map", f"[frame{index}]", "-frames:v", "1", str(frame.path)))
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
        "-frames:v",
        "1",
        str(output),
    ):
        return _read_jpeg(output)
    return None


async def _run_ffmpeg(
    ffmpeg: str, *args: str, seek_timed_out: asyncio.Event | None = None
) -> bool:
    started = asyncio.create_task(
        _start_ffmpeg(ffmpeg, *args, seek_timed_out=seek_timed_out)
    )
    process = None
    try:
        process = await asyncio.shield(started)
        if process is None:
            return False
        async with asyncio.timeout(_DECODER_BUDGET_SECONDS):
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
    ffmpeg: str, *args: str, seek_timed_out: asyncio.Event | None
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
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env={
                key: os.environ[key]
                for key in ("PATH", "SystemRoot", "WINDIR")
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
