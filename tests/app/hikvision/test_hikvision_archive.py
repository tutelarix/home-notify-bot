import asyncio
import re
import shutil
import subprocess
from array import array
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Self
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.hikvision.hikvision_archive import (
    ArchiveCollage,
    ArchiveFailure,
    ArchiveVideo,
    HikvisionArchive,
    ffmpeg_process_slots,
    recording_ffmpeg,
)
from app.hikvision.hikvision_client import RecorderAuth
from app.hikvision.hikvision_timing import recording_bounds

_FFMPEG = shutil.which("ffmpeg")
_OPENING = datetime.fromisoformat("2026-11-22T17:50:22+02:00")
_URI = "rtsp://recorder.invalid/Streaming/tracks/301/?starttime=20261122T175020Z&endtime=20261122T175030Z&name=fixture"
_SEARCH = "/ISAPI/ContentMgmt/search"
_DOWNLOAD = "/ISAPI/ContentMgmt/download"


def _match(
    uri: str, *, track: int = 301, start: str = "17:50:20", end: str = "17:50:30"
) -> str:
    return (
        "<searchMatchItem>"
        f"<trackID>{track}</trackID><timeSpan>"
        f"<startTime>2026-11-22T{start}Z</startTime>"
        f"<endTime>2026-11-22T{end}Z</endTime>"
        f"</timeSpan><mediaSegmentDescriptor><playbackURI>{uri.replace('&', '&amp;')}</playbackURI>"
        "</mediaSegmentDescriptor></searchMatchItem>"
    )


def _search_response(*matches: str) -> httpx.Response:
    return httpx.Response(
        200,
        content=(
            "<CMSearchResult><responseStatus>true</responseStatus>"
            "<responseStatusStrg>OK</responseStatusStrg><matchList>"
            + "".join(matches)
            + "</matchList></CMSearchResult>"
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "match",
    [
        _match(_URI.replace("recorder.invalid", "other.invalid")),
        _match(_URI, start="17:50:21"),
        _match(_URI + "&StartTime=20261122T175022Z"),
    ],
)
async def test_archive_rejects_unverified_playback_reference(match: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _SEARCH
        return _search_response(match)

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid",
        transport=httpx.MockTransport(respond),
    ) as http:
        archive = HikvisionArchive(http, "unused-ffmpeg")
        assert await archive.collage(_OPENING, track_id=301) == ArchiveFailure(
            "search", "archive match could not be verified", retryable=False
        )


@pytest.mark.asyncio
async def test_archive_does_not_take_frames_from_a_partial_search_page() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _SEARCH
        page = _search_response(_match(_URI)).content
        return httpx.Response(200, content=page.replace(b">OK<", b">MORE<"))

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        archive = HikvisionArchive(http, "unused-ffmpeg")
        assert await archive.collage(_OPENING, track_id=301) == ArchiveFailure(
            "search", "incomplete archive search", retryable=False
        )


@pytest.mark.asyncio
async def test_archive_reports_a_safe_search_connection_failure() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("private address in transport error", request=request)

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        result = await HikvisionArchive(http, "unused-ffmpeg").collage(
            _OPENING, track_id=301
        )
    assert result == ArchiveFailure("search", "recorder connection failed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "started_at", ["2026-10-25T03:59:58+03:00", "2026-10-25T03:00:01+02:00"]
)
async def test_archive_rejects_targets_in_a_repeated_recorder_hour(
    started_at: str,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        pytest.fail("Ambiguous local time cannot identify a recording")

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        archive = HikvisionArchive(
            http, "unused-ffmpeg", recorder_zone=ZoneInfo("Europe/Kyiv")
        )
        result = await archive.collage(datetime.fromisoformat(started_at), track_id=301)

    assert result == ArchiveFailure(
        "prepare", "ambiguous recorder clock time", retryable=False
    )


@pytest.mark.asyncio
async def test_archive_uses_local_time_on_both_sides_of_the_spring_clock_change() -> (
    None
):
    ranges = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _SEARCH
        payload = ElementTree.fromstring(request.content)
        ranges.append(
            (payload.findtext(".//startTime"), payload.findtext(".//endTime"))
        )
        if len(ranges) > 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            text="<CMSearchResult><responseStatus>true</responseStatus>"
            "<responseStatusStrg>NO MATCHES</responseStatusStrg></CMSearchResult>",
        )

    async with (
        httpx.AsyncClient(
            base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
        ) as http,
        asyncio.timeout(2),
    ):
        archive = HikvisionArchive(
            http, "unused-ffmpeg", recorder_zone=ZoneInfo("Europe/Kyiv")
        )
        result = await archive.collage(
            datetime.fromisoformat("2026-03-29T02:59:58+02:00"), track_id=301
        )

    assert result == ArchiveFailure("search", "HTTP 503", 503)
    assert ranges == [
        ("2026-03-29T02:59:54Z", "2026-03-29T03:00:01Z"),
        ("2026-03-29T04:00:01Z", "2026-03-29T04:00:06Z"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_parameters", ['algorithm="unknown", qop="auth"', 'qop="auth-int, extended"']
)
async def test_archive_can_retry_after_an_unsupported_digest_challenge(
    bad_parameters: str,
) -> None:
    attempts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        assert request.url.path == _SEARCH
        attempts += 1
        if "Authorization" in request.headers:
            return httpx.Response(503)
        parameters = bad_parameters if attempts == 1 else 'algorithm="MD5", qop="auth"'
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": (
                    f'Digest realm="private realm", nonce="fictional", {parameters}'
                )
            },
        )

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid",
        auth=RecorderAuth("operator", "fictional"),
        transport=httpx.MockTransport(respond),
    ) as http:
        archive = HikvisionArchive(http, "unused-ffmpeg")
        assert await archive.collage(_OPENING, track_id=301) == ArchiveFailure(
            "search", "unsupported recorder authentication", 401
        )
        assert await archive.collage(_OPENING, track_id=301) == ArchiveFailure(
            "search", "HTTP 503", 503
        )
    assert attempts == 3


@pytest.mark.asyncio
async def test_archive_reports_denied_download_without_polling_again() -> None:
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        return httpx.Response(403)

    async with (
        httpx.AsyncClient(
            base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
        ) as http,
        asyncio.timeout(2),
    ):
        result = await HikvisionArchive(http, "unused-ffmpeg").collage(
            _OPENING, track_id=301
        )
    assert result == ArchiveFailure("download", "HTTP 403", 403)
    assert requests == [_SEARCH, _DOWNLOAD]


@pytest.mark.asyncio
async def test_archive_search_has_a_fresh_deadline_after_waiting_for_a_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued_search_started = asyncio.Event()
    release_slots = asyncio.Event()
    finish_search = asyncio.Event()
    first_searches: asyncio.Queue[None] = asyncio.Queue()
    searches = 0
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal searches
        assert request.url.path == _SEARCH
        searches += 1
        if searches <= 2:
            first_searches.put_nowait(None)
            await release_slots.wait()
        else:
            queued_search_started.set()
            await finish_search.wait()
        return httpx.Response(503)

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        archive = HikvisionArchive(http, "unused-ffmpeg")
        async with asyncio.TaskGroup() as jobs:
            for _ in range(2):
                jobs.create_task(archive.collage(_OPENING, track_id=301))
            async with asyncio.timeout(2):
                for _ in range(2):
                    await first_searches.get()
            queued = jobs.create_task(archive.collage(_OPENING, track_id=301))
            await asyncio.sleep(0)
            elapsed = 55
            release_slots.set()
            async with asyncio.timeout(2):
                await queued_search_started.wait()
            elapsed = 65
            await asyncio.sleep(0.001)
            finish_search.set()

    result = queued.result()
    assert result == ArchiveFailure("search", "HTTP 503", 503)
    assert result.timings.queue_seconds >= 55
    assert result.timings.archive_wait_seconds >= 10
    assert result.timings.download_seconds == 0
    assert result.timings.ffmpeg_seconds == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["cancel", "deadline"])
async def test_archive_closes_recording_before_cleanup_on_stop(
    monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    opened = asyncio.Event()
    release = Event()
    closed = Event()
    clips: list[Path] = []
    read_bytes = Path.read_bytes

    def read_recording(path: Path) -> bytes:
        if path.name != "recording-0.bin":
            return read_bytes(path)
        try:
            with path.open("rb") as stream:
                clips.append(path)
                loop.call_soon_threadsafe(opened.set)
                assert release.wait(10)
                return stream.read()
        finally:
            closed.set()

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        return httpx.Response(200, content=b"synthetic recording")

    monkeypatch.setattr(Path, "read_bytes", read_recording)
    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        archive = HikvisionArchive(http, "unused-ffmpeg")
        work = asyncio.create_task(archive.collage(_OPENING, track_id=301))
        try:
            await asyncio.wait_for(opened.wait(), 2)
            if stop == "deadline":
                elapsed = 61
            else:
                work.cancel()
            # Let the timeout or cancellation run while the file is still open.
            for _ in range(3):
                await asyncio.sleep(0)
            if stop == "cancel":
                work.cancel()
                await asyncio.sleep(0)
            assert not closed.is_set()
            assert not work.done()
            assert clips[0].exists()
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(work, return_exceptions=True), 2)

    assert closed.is_set()
    assert not clips[0].parent.exists()
    if stop == "cancel":
        assert work.cancelled()
    else:
        assert work.result() == ArchiveFailure("decode", "deadline")


def _stamp_camera_clock(
    video: bytes,
    start: datetime,
    *,
    skip_seconds: int = 0,
    camera_elapsed: Callable[[float], float] | None = None,
    allow_repeated_clock: bool = False,
) -> bytes:
    # Inject fixture wall clocks before timestamped video packets. The first
    # timestamp is for the actual leading video, independent of search XML.
    parts = [b"IMKH"]
    previous_packet = 0
    first_pts = None
    last_second = -1
    for match in re.finditer(rb"\x00\x00\x01\xe0", video):
        pos = match.start()
        header = video[pos + 7 : pos + 14]
        if len(header) != 7 or header[0] & 0x80 == 0 or header[1] < 5:
            continue
        a, b, c, d, e = header[2:]
        pts = ((a & 14) << 29) | (b << 22) | ((c & 254) << 14) | (d << 7) | (e >> 1)
        if first_pts is None:
            first_pts = pts
        video_elapsed = (pts - first_pts) / 90_000
        elapsed = video_elapsed
        if camera_elapsed is not None:
            elapsed = camera_elapsed(elapsed)
        second = int(video_elapsed if allow_repeated_clock else elapsed)
        if second < skip_seconds or second <= last_second:
            continue
        last_second = second
        time = start + timedelta(seconds=elapsed)
        packed = (
            ((time.year - 2000) << 32)
            | (time.month << 28)
            | (time.day << 23)
            | (time.hour << 18)
            | (time.minute << 12)
            | (time.second << 6)
            | 0x20
            | (time.microsecond * 32 // 1_000_000)
        )
        clock = b"\x40\x0eHK\x01\x00" + packed.to_bytes(5, "big") + bytes(5)
        description = (
            b"\xe0\xff\x00\x10" + clock + b"\x00\x04\x02\xe0\x00\x00" + bytes(4)
        )
        program = (
            b"\x00\x00\x01\xbc" + len(description).to_bytes(2, "big") + description
        )
        parts.extend((video[previous_packet:pos], program))
        previous_packet = pos
    return b"".join((*parts, video[previous_packet:]))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("download_seconds", "decoder_seconds", "failure"),
    [
        (0, 16, None),
        (0, 25, "FFmpeg timeout"),
        (50, 11, "archive deadline during FFmpeg"),
    ],
)
async def test_archive_bounds_ffmpeg_without_repeating_completed_download(
    monkeypatch: pytest.MonkeyPatch,
    download_seconds: int,
    decoder_seconds: int,
    failure: str | None,
) -> None:
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    decoding = asyncio.Event()
    finished = asyncio.Event()
    requests = []
    # These packets mark the three requested camera seconds at +0, +2 and +7.
    packets = bytes.fromhex(
        "000001e000108080052100010001"
        "000001e0001080800521000b7e41"
        "000001e0001080800521002739e1"
    )
    recording = _stamp_camera_clock(
        packets, _OPENING.replace(tzinfo=None) - timedelta(seconds=1)
    )

    class Decoder:
        def __init__(self, outputs: tuple[Path, ...]) -> None:
            self._outputs = outputs
            self._returncode: int | None = None

        @property
        def returncode(self) -> int | None:
            return self._returncode

        async def wait(self) -> int:
            if len(self._outputs) == 3:
                decoding.set()
                await finished.wait()
            if self._returncode is None:
                for path in self._outputs:
                    path.write_bytes(b"\xff\xd8synthetic-jpeg\xff\xd9")
                self._returncode = 0
            return self._returncode

        def kill(self) -> None:
            self._returncode = 1
            finished.set()

    async def create_decoder(*args: str, **kwargs: object) -> Decoder:
        outputs = tuple(
            Path(args[index + 2])
            for index, arg in enumerate(args)
            if arg == "-frames:v"
        )
        return Decoder(outputs)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal elapsed
        requests.append(request.url.path)
        assert len(requests) <= 2
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        elapsed = download_seconds
        return httpx.Response(200, content=recording)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_decoder)
    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        archive = HikvisionArchive(http, "stub-ffmpeg")
        work = asyncio.create_task(archive.collage(_OPENING, track_id=301))
        try:
            await asyncio.wait_for(decoding.wait(), download_seconds + 2)
            elapsed += decoder_seconds
            await asyncio.sleep(0.001)
            if failure is None:
                finished.set()
            result = await asyncio.wait_for(work, 3)
        finally:
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)

    if failure is None:
        assert isinstance(result, ArchiveCollage)
        assert result.times == tuple(
            _OPENING + timedelta(seconds=offset) for offset in (-1, 1, 6)
        )
    else:
        assert result == ArchiveFailure("decode", failure, retryable=False)
    assert requests == [_SEARCH, _DOWNLOAD]


@pytest.mark.asyncio
async def test_archive_waits_for_decoder_exit_when_cancelled_during_timeout_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    waiting = asyncio.Event()
    killed = asyncio.Event()
    exited = asyncio.Event()
    clips: list[Path] = []
    packet = bytes.fromhex("000001e000108080052100010001")
    recording = _stamp_camera_clock(
        packet, _OPENING.replace(tzinfo=None) - timedelta(seconds=1)
    )

    class Decoder:
        @property
        def returncode(self) -> int | None:
            return -1 if exited.is_set() else None

        async def wait(self) -> int:
            waiting.set()
            await exited.wait()
            return -1

        def kill(self) -> None:
            killed.set()

    async def create_decoder(*args: str, **kwargs: object) -> Decoder:
        clips.append(Path(args[args.index("-i") + 1]))
        return Decoder()

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        return httpx.Response(200, content=recording)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_decoder)
    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        archive = HikvisionArchive(http, "stub-ffmpeg")
        work = asyncio.create_task(archive.collage(_OPENING, track_id=301))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            elapsed = 25
            await asyncio.wait_for(killed.wait(), 2)
            with clips[0].open("rb"):
                for _ in range(2):
                    work.cancel()
                    await asyncio.sleep(0)
                assert not work.done()
                assert clips[0].exists()
        finally:
            exited.set()
            await asyncio.wait_for(asyncio.gather(work, return_exceptions=True), 2)

    assert work.cancelled()
    assert not clips[0].parent.exists()


@pytest.fixture
def seekable_recording() -> bytes:
    # Stamp the three target seconds at +3, +5 and +10 after the clip starts.
    packets = bytes.fromhex(
        "000001e000108080052100010001"
        "000001e000108080052100113d61"
        "000001e0001080800521001bbba1"
        "000001e000108080052100377741"
    )
    return _stamp_camera_clock(
        packets, _OPENING.replace(tzinfo=None) - timedelta(seconds=4)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("seek_failure", [None, "exit", "start"])
async def test_archive_seeks_in_parallel_and_reuses_clip_for_fallback(
    monkeypatch: pytest.MonkeyPatch, seekable_recording: bytes, seek_failure: str | None
) -> None:
    requests: list[str] = []
    sought: list[Path] = []
    all_seeks_started = asyncio.Event()
    reference_passes = 0
    jpeg = b"\xff\xd8verified-jpeg\xff\xd9"

    class Decoder:
        def __init__(self, args: tuple[str, ...]) -> None:
            self._args = args
            self.returncode: int | None = None

        async def wait(self) -> int:
            nonlocal reference_passes
            outputs = tuple(
                Path(self._args[index + 2])
                for index, arg in enumerate(self._args)
                if arg == "-frames:v"
            )
            if "-ss" in self._args:
                assert len(outputs) == 1
                await asyncio.wait_for(all_seeks_started.wait(), 2)
                if seek_failure == "exit" and outputs[0].name.endswith("-1.jpg"):
                    # A decoder can leave a usable-looking file before failing.
                    outputs[0].write_bytes(b"\xff\xd8unverified-jpeg\xff\xd9")
                    self.returncode = 1
                    return self.returncode
            elif len(outputs) == 3:
                reference_passes += 1
                assert all(not path.exists() for path in outputs)
            else:
                assert outputs[0].name == "collage.jpg"
                inputs = [
                    Path(self._args[index + 1]).read_bytes()
                    for index, arg in enumerate(self._args)
                    if arg == "-i"
                ]
                assert inputs == [jpeg] * 3
            for path in outputs:
                path.write_bytes(jpeg)
            self.returncode = 0
            return self.returncode

        def kill(self) -> None:
            self.returncode = -1

    async def create_decoder(*args: str, **kwargs: object) -> Decoder:
        if "-ss" in args:
            output = Path(args[-1])
            sought.append(output)
            assert args[args.index("-threads") + 1] == "1"
            if len(sought) == 3:
                all_seeks_started.set()
            if seek_failure == "start" and output.name.endswith("-1.jpg"):
                raise OSError("Stub process start failed")
        return Decoder(args)

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        return httpx.Response(200, content=seekable_recording)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_decoder)
    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        result = await HikvisionArchive(http, "stub-ffmpeg").collage(
            _OPENING, track_id=301
        )

    assert len(set(sought)) == 3
    assert reference_passes == int(seek_failure is not None)
    assert isinstance(result, ArchiveCollage)
    assert result.times == tuple(
        _OPENING + timedelta(seconds=offset) for offset in (-1, 1, 6)
    )
    assert requests == [_SEARCH, _DOWNLOAD]


@pytest.mark.asyncio
async def test_archive_shares_four_process_slots_and_drains_cancelled_starts(
    monkeypatch: pytest.MonkeyPatch, seekable_recording: bytes
) -> None:
    clip_paths: list[Path] = []
    starting = asyncio.Event()
    allow_start = asyncio.Event()
    killed: list[Path] = []
    finished = asyncio.Event()

    class Decoder:
        def __init__(self, path: Path) -> None:
            self._path = path

        @property
        def returncode(self) -> int | None:
            return -1 if finished.is_set() else None

        async def wait(self) -> int:
            await finished.wait()
            return -1

        def kill(self) -> None:
            killed.append(self._path)

    async def create_decoder(*args: str, **kwargs: object) -> Decoder:
        clip = Path(args[args.index("-i") + 1])
        clip_paths.append(clip)
        if len(clip_paths) == 4:
            starting.set()
        await allow_start.wait()
        return Decoder(clip)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        return httpx.Response(200, content=seekable_recording)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_decoder)
    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        archive = HikvisionArchive(http, "stub-ffmpeg")
        jobs = [
            asyncio.create_task(archive.collage(_OPENING, track_id=301))
            for _ in range(2)
        ]
        try:
            await asyncio.wait_for(starting.wait(), 2)
            await asyncio.sleep(0)
            assert len(clip_paths) == 4
            assert len(set(clip_paths)) == 2
            for job in jobs:
                job.cancel()
            await asyncio.sleep(0)
            assert all(not job.done() for job in jobs)
            assert all(clip.exists() for clip in clip_paths)
            allow_start.set()
            async with asyncio.timeout(2):
                while len(killed) < 4:
                    await asyncio.sleep(0)
            assert all(clip.exists() for clip in clip_paths)
        finally:
            for job in jobs:
                job.cancel()
            allow_start.set()
            finished.set()
            await asyncio.wait_for(asyncio.gather(*jobs, return_exceptions=True), 2)

    assert all(job.cancelled() for job in jobs)
    assert all(not clip.parent.exists() for clip in clip_paths)


@pytest.mark.asyncio
async def test_archive_discards_queued_seeks_after_decoder_timeout(
    monkeypatch: pytest.MonkeyPatch, seekable_recording: bytes
) -> None:
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    started = 0
    waiting = 0
    ready = asyncio.Event()

    class Decoder:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self._stopped = asyncio.Event()

        async def wait(self) -> int:
            nonlocal waiting
            waiting += 1
            if waiting == 4:
                ready.set()
            await self._stopped.wait()
            return -1

        def kill(self) -> None:
            self.returncode = -1
            self._stopped.set()

    async def create_decoder(*args: str, **kwargs: object) -> Decoder:
        nonlocal started
        started += 1
        return Decoder()

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        return httpx.Response(200, content=seekable_recording)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_decoder)
    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        archive = HikvisionArchive(http, "stub-ffmpeg")
        jobs = [
            asyncio.create_task(archive.collage(_OPENING, track_id=301))
            for _ in range(2)
        ]
        try:
            await asyncio.wait_for(ready.wait(), 2)
            elapsed = 25
            result = await asyncio.wait_for(asyncio.gather(*jobs), 2)
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)

    assert started == 4
    assert result == [ArchiveFailure("decode", "FFmpeg timeout", retryable=False)] * 2


async def _make_color_clip(
    ffmpeg: str,
    clip: Path,
    *,
    ending_seconds: int = 6,
    gap: bool = False,
    audio_delay: int | None = None,
) -> None:
    filters = "concat=n=3:v=1:a=0"
    if gap:
        filters += ",select='not(between(t,6,7.4))'"
    audio_input = []
    audio_output = []
    if audio_delay is not None:
        # The event window is video time 1–31. Include tones outside the window.
        clock = f"(t+{audio_delay})"
        cue_start = max(3, audio_delay + 1)
        tone = "0.4*sin(2*PI*440*t)"
        audio = (
            f"aevalsrc='{tone}*(between({clock},0,0.5)"
            f"+between({clock},{cue_start},{cue_start + 1})"
            f"+between({clock},31.5,32))':s=48000:d={ending_seconds + 8}"
        )
        audio_input = [
            "-itsoffset",
            str(audio_delay),
            "-f",
            "lavfi",
            "-i",
            audio,
        ]
        audio_output = ["-map", "3:a:0", "-c:a", "mp2"]
    await asyncio.to_thread(
        subprocess.run,
        [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=64x64:d=4",
            "-f",
            "lavfi",
            "-i",
            "color=lime:s=64x64:d=4",
            "-f",
            "lavfi",
            "-i",
            f"color=blue:s=64x64:d={ending_seconds}",
            *audio_input,
            "-filter_complex",
            filters,
            *audio_output,
            *(["-fps_mode", "passthrough"] if gap else []),
            "-c:v",
            "mpeg2video",
            "-f",
            "vob",
            str(clip),
        ],
        check=True,
        timeout=15,
    )


@pytest.mark.asyncio
@pytest.mark.skipif(_FFMPEG is None, reason="FFmpeg is not installed")
async def test_collages_and_videos_share_four_ffmpeg_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seekable_recording: bytes
) -> None:
    assert _FFMPEG is not None
    clip = tmp_path / "synthetic.mpg"
    await _make_color_clip(_FFMPEG, clip, ending_seconds=26)
    video = _stamp_camera_clock(clip.read_bytes(), _OPENING - timedelta(seconds=4))
    four_running = asyncio.Event()
    video_downloaded = asyncio.Event()
    transcoding = asyncio.Event()
    release = asyncio.Event()
    active = 0
    peak = 0
    temporary_environment = {key: str(tmp_path) for key in ("TMPDIR", "TMP", "TEMP")}
    for key, value in temporary_environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:FICTIONAL_SECRET")

    class Decoder:
        def __init__(self, args: tuple[str, ...]) -> None:
            self.returncode: int | None = None
            self._args = args

        async def wait(self) -> int:
            nonlocal active
            await release.wait()
            if self.returncode is None:
                args = self._args
                if "-progress" in args:
                    Path(args[args.index("-progress") + 1]).write_text(
                        "out_time_us=30000000\nprogress=end\n", encoding="ascii"
                    )
                    Path(args[-1]).write_text(
                        "0,0,0,3600,1,0\n0,3600,3600,3600,1,0\n", encoding="ascii"
                    )
                else:
                    output = Path(args[-1])
                    output.write_bytes(
                        b"synthetic-mp4"
                        if output.suffix == ".mp4"
                        else b"\xff\xd8synthetic-jpeg\xff\xd9"
                    )
                self.returncode = 0
                active -= 1
            return self.returncode

        def kill(self) -> None:
            nonlocal active
            self.returncode = -1
            active -= 1
            release.set()

    async def create_decoder(*args: str, **kwargs: object) -> Decoder:
        nonlocal active, peak
        environment = kwargs["env"]
        assert isinstance(environment, dict)
        assert all(
            environment[key] == value for key, value in temporary_environment.items()
        )
        assert "TELEGRAM_BOT_TOKEN" not in environment
        active += 1
        peak = max(peak, active)
        if active == 4:
            four_running.set()
        if args[-1].endswith(".mp4"):
            transcoding.set()
        return Decoder(args)

    def response(request: httpx.Request, data: bytes) -> httpx.Response:
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        if data is video:
            video_downloaded.set()
        return httpx.Response(200, content=data)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_decoder)
    async with (
        httpx.AsyncClient(
            base_url="http://recorder.invalid",
            transport=httpx.MockTransport(
                lambda req: response(req, seekable_recording)
            ),
        ) as collage_http,
        httpx.AsyncClient(
            base_url="http://recorder.invalid",
            transport=httpx.MockTransport(lambda req: response(req, video)),
        ) as video_http,
    ):
        slots = ffmpeg_process_slots()
        collages = HikvisionArchive(collage_http, "stub-ffmpeg", ffmpeg_slots=slots)
        videos = HikvisionArchive(video_http, "stub-ffmpeg", ffmpeg_slots=slots)
        jobs: list[asyncio.Task[ArchiveCollage | ArchiveVideo | ArchiveFailure]] = [
            asyncio.create_task(collages.collage(_OPENING, track_id=301))
            for _ in range(2)
        ]
        try:
            await asyncio.wait_for(four_running.wait(), 2)
            jobs.extend(
                asyncio.create_task(videos.recording(_OPENING, track_id=301))
                for _ in range(2)
            )
            await asyncio.wait_for(video_downloaded.wait(), 2)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(transcoding.wait(), 0.05)
            release.set()
            results = await asyncio.wait_for(asyncio.gather(*jobs), 2)
        finally:
            release.set()
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)

    assert [type(result) for result in results] == [
        ArchiveCollage,
        ArchiveCollage,
        ArchiveVideo,
        ArchiveVideo,
    ]
    assert peak == 4


@pytest.mark.asyncio
async def test_event_recording_reports_conflicting_segments_before_download() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _SEARCH
        search = ElementTree.fromstring(request.content)
        assert search.findtext(".//startTime") == "2026-11-22T17:50:16Z"
        assert search.findtext(".//endTime") == "2026-11-22T17:50:51Z"
        return _search_response(_match(_URI), _match(_URI.replace("fixture", "other")))

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        result = await HikvisionArchive(http, "unused-ffmpeg").recording(
            _OPENING, track_id=301
        )
    assert isinstance(result, ArchiveFailure)
    assert result.invalidates_recording and not result.retryable


@pytest.mark.asyncio
async def test_event_recording_rejects_offset_that_disagrees_with_archive() -> None:
    def unexpected_request(request: httpx.Request) -> httpx.Response:
        pytest.fail("An inconsistent event offset must not select an archive hour.")

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid",
        transport=httpx.MockTransport(unexpected_request),
    ) as http:
        archive = HikvisionArchive(
            http, "unused-ffmpeg", recorder_zone=ZoneInfo("Europe/Kyiv")
        )
        result = await archive.recording(_OPENING.astimezone(UTC), track_id=301)
    assert isinstance(result, ArchiveFailure) and not result.retryable


@pytest.mark.asyncio
@pytest.mark.skipif(_FFMPEG is None, reason="FFmpeg is not installed")
@pytest.mark.parametrize(
    "mode",
    [
        "complete",
        "clock step",
        "growing",
        "growing with confirmed bounds",
        "growing with interrupted retry",
        "missing frames",
        "repeated time",
    ],
)
async def test_event_recording_uses_verified_camera_time(
    tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if await recording_ffmpeg() is None:
        pytest.skip("A supported event recording build of FFmpeg is required")
    assert _FFMPEG is not None
    clip = tmp_path / "synthetic.mpg"
    await _make_color_clip(
        _FFMPEG, clip, ending_seconds=26, gap=mode == "missing frames"
    )
    opening = _OPENING
    incomplete = b""
    incomplete_downloads = 0
    confirmed_bounds = mode in {
        "growing with confirmed bounds",
        "growing with interrupted retry",
    }
    if mode.startswith("growing"):
        opening = datetime.now(_OPENING.tzinfo).replace(microsecond=0) - timedelta(
            seconds=26
        )
        initial_clip = tmp_path / "growing.mpg"
        if confirmed_bounds:
            await _make_color_clip(_FFMPEG, initial_clip, ending_seconds=26, gap=True)
            incomplete_downloads = 1
        else:
            await _make_color_clip(_FFMPEG, initial_clip, ending_seconds=2)
            incomplete_downloads = 2
        incomplete = _stamp_camera_clock(
            initial_clip.read_bytes(), opening - timedelta(seconds=4)
        )
        if confirmed_bounds:
            local_opening = opening.replace(tzinfo=None)
            assert (
                recording_bounds(
                    incomplete,
                    local_opening - timedelta(seconds=3),
                    local_opening + timedelta(seconds=27),
                )
                is not None
            )
        monkeypatch.setattr("app.hikvision.hikvision_archive._RECHECK_SECONDS", 0.01)
        monkeypatch.setattr(
            "app.hikvision.hikvision_archive._RECORDING_REDOWNLOAD_SECONDS", 0.01
        )

    def camera_elapsed(elapsed: float) -> float:
        if elapsed > 9:
            if mode == "clock step":
                return elapsed + 1
            if mode == "repeated time":
                return elapsed - 2
        return elapsed

    recording = _stamp_camera_clock(
        clip.read_bytes(),
        opening - timedelta(seconds=4),
        camera_elapsed=camera_elapsed,
        allow_repeated_clock=mode == "repeated time",
    )
    start = opening - timedelta(seconds=2)
    end = opening + timedelta(seconds=8)
    uri = _URI.replace("20261122T175020Z", start.strftime("%Y%m%dT%H%M%SZ")).replace(
        "20261122T175030Z", end.strftime("%Y%m%dT%H%M%SZ")
    )
    match = (
        _match(uri)
        .replace("2026-11-22T17:50:20Z", start.strftime("%Y-%m-%dT%H:%M:%SZ"))
        .replace("2026-11-22T17:50:30Z", end.strftime("%Y-%m-%dT%H:%M:%SZ"))
    )
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        root = ElementTree.fromstring(request.content)
        if request.url.path == _SEARCH:
            assert root.findtext(".//trackID") == "301"
            assert root.findtext(".//startTime") == (
                opening - timedelta(seconds=6)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            assert root.findtext(".//endTime") == (
                opening + timedelta(seconds=29)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            # The reported recording end precedes the actual verified video end.
            return _search_response(match)
        assert request.url.path == _DOWNLOAD
        assert root.findtext("playbackURI") == uri
        if incomplete_downloads:
            assert datetime.now(opening.tzinfo) >= opening + timedelta(seconds=27)
        download_number = calls.count(_DOWNLOAD)
        if mode == "growing with interrupted retry" and download_number == 2:
            return httpx.Response(503)
        body = incomplete if download_number <= incomplete_downloads else recording
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        result = await HikvisionArchive(http, _FFMPEG).recording(opening, track_id=301)
    if mode == "growing with interrupted retry":
        assert calls.count(_DOWNLOAD) == 3
    elif incomplete_downloads:
        assert calls.count(_DOWNLOAD) == incomplete_downloads + 1
    else:
        assert calls == [_SEARCH, _DOWNLOAD]
    if mode in {"clock step", "missing frames", "repeated time"}:
        assert isinstance(result, ArchiveFailure)
        if mode == "missing frames":
            assert result.reason == "incomplete or oversized MP4"
            assert not result.retryable
        if mode == "repeated time":
            assert result.invalidates_recording
        return
    assert isinstance(result, ArchiveVideo)
    assert result.mp4[4:8] == b"ftyp"
    output = tmp_path / "output.mp4"
    output.write_bytes(result.mp4)
    completed = await asyncio.to_thread(
        subprocess.run,
        [
            _FFMPEG,
            "-hide_banner",
            "-v",
            "error",
            "-i",
            str(output),
            "-progress",
            "pipe:1",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=15,
    )
    assert b"frame=750" in completed.stdout.splitlines()


@pytest.mark.asyncio
@pytest.mark.skipif(_FFMPEG is None, reason="FFmpeg is not installed")
@pytest.mark.parametrize(
    "delay", [None, 0, 2, 10], ids=["silent", "audio", "delayed-audio", "late-stream"]
)
async def test_recording_trims_audio_on_the_video_timeline(
    tmp_path: Path, delay: int | None
) -> None:
    if await recording_ffmpeg() is None:
        pytest.skip("A supported event recording build of FFmpeg is required")
    assert _FFMPEG is not None
    clip = tmp_path / "synthetic.mpg"
    await _make_color_clip(_FFMPEG, clip, ending_seconds=26, audio_delay=delay)
    source = _stamp_camera_clock(clip.read_bytes(), _OPENING - timedelta(seconds=4))

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        return httpx.Response(200, content=source)

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        result = await HikvisionArchive(http, _FFMPEG).recording(_OPENING, track_id=301)
    assert isinstance(result, ArchiveVideo)
    output = tmp_path / "recording.mp4"
    output.write_bytes(result.mp4)
    sample_rate = 48_000
    decoded = await asyncio.to_thread(
        subprocess.run,
        [
            _FFMPEG,
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(output),
            "-map",
            "0:a:0",
            "-c:a",
            "pcm_s16le",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-af",
            "aresample=async=1:first_pts=0",
            "-f",
            "s16le",
            "pipe:1",
        ],
        capture_output=True,
        timeout=15,
    )
    if delay is None:
        assert decoded.returncode != 0
        assert not decoded.stdout
        return
    assert decoded.returncode == 0, decoded.stderr.decode(errors="replace")
    samples = array("h", decoded.stdout)
    assert len(samples) / sample_rate == pytest.approx(30, abs=0.12)

    def peak(start: float, end: float) -> int:
        return max(
            abs(sample)
            for sample in samples[int(start * sample_rate) : int(end * sample_rate)]
        )

    cue_at = max(3, delay + 1) - 1
    assert peak(0, cue_at - 0.2) < 200
    assert peak(cue_at + 0.2, cue_at + 0.8) > 3_000
    assert peak(cue_at + 1.2, 29.95) < 200


@pytest.mark.asyncio
async def test_recording_keeps_full_video_and_audio_above_previous_mp4_limit(
    tmp_path: Path,
) -> None:
    ffmpeg = await recording_ffmpeg()
    if ffmpeg is None:
        pytest.skip("A supported event recording build of FFmpeg is required")
    clip = tmp_path / "detailed.mpg"
    # Seeded noise preserves enough detail across frames to exceed the old cap.
    await asyncio.to_thread(
        subprocess.run,
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=gray:s=640x360:d=34,noise=alls=20:allf=t+u:all_seed=42",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=34",
            "-c:v",
            "mpeg2video",
            "-q:v",
            "4",
            "-c:a",
            "mp2",
            "-f",
            "vob",
            str(clip),
        ],
        check=True,
        timeout=30,
    )
    source = _stamp_camera_clock(clip.read_bytes(), _OPENING - timedelta(seconds=4))

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        return httpx.Response(200, content=source)

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid",
        transport=httpx.MockTransport(respond),
    ) as http:
        result = await HikvisionArchive(http, ffmpeg).recording(_OPENING, track_id=301)

    assert isinstance(result, ArchiveVideo), result
    assert 16 * 1024**2 < len(result.mp4) <= 32 * 1024**2
    output = tmp_path / "detailed.mp4"
    output.write_bytes(result.mp4)
    playback = await asyncio.to_thread(
        subprocess.run,
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-progress",
            "pipe:2",
            "-i",
            str(output),
            "-map",
            "0:v:0",
            "-f",
            "null",
            "-",
            "-map",
            "0:a:0",
            "-f",
            "s16le",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    assert b"frame=750" in playback.stderr.splitlines()
    assert len(playback.stdout) / (48_000 * 2) == pytest.approx(30, abs=0.12)


@pytest.mark.asyncio
async def test_early_event_recording_gets_full_archive_preparation_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ffmpeg = await recording_ffmpeg()
    if ffmpeg is None:
        pytest.skip("A supported event recording build of FFmpeg is required")
    clip = tmp_path / "early-view.mpg"
    await _make_color_clip(ffmpeg, clip, ending_seconds=26)
    source = _stamp_camera_clock(clip.read_bytes(), _OPENING - timedelta(seconds=4))
    opened_at = _OPENING + timedelta(seconds=2)
    clip_end = _OPENING + timedelta(seconds=27)
    elapsed = 0.0
    loop = asyncio.get_running_loop()
    clock = loop.time
    sleep = asyncio.sleep

    class RecorderClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(opened_at.timestamp() + elapsed, tz)

    async def wait_for_clip_end(seconds: float) -> None:
        nonlocal elapsed
        assert seconds == 25
        elapsed += seconds
        await sleep(0.01)

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal elapsed
        if request.url.path == _SEARCH:
            assert RecorderClock.now(UTC) == clip_end
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        elapsed += 40
        await sleep(0.01)
        return httpx.Response(200, content=source)

    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    monkeypatch.setattr("app.hikvision.hikvision_archive.datetime", RecorderClock)
    monkeypatch.setattr(asyncio, "sleep", wait_for_clip_end)
    async with httpx.AsyncClient(
        base_url="http://recorder.invalid",
        transport=httpx.MockTransport(respond),
    ) as http:
        result = await HikvisionArchive(http, ffmpeg).recording(_OPENING, track_id=301)
    assert isinstance(result, ArchiveVideo), result
    assert result.mp4[4:8] == b"ftyp"


@pytest.mark.asyncio
@pytest.mark.skipif(_FFMPEG is None, reason="FFmpeg is not installed")
@pytest.mark.parametrize(
    ("stop", "expected", "expected_downloads"),
    [
        (
            "late confirmation",
            ArchiveFailure("decode", "incomplete or oversized MP4", retryable=False),
            1,
        ),
        (
            "rejected clip",
            ArchiveFailure("decode", "incomplete or oversized MP4", retryable=False),
            2,
        ),
        ("temporary response", ArchiveFailure("recording", "HTTP 503", 503), 2),
        ("active transfer", ArchiveFailure("recording", "deadline"), 2),
        (
            "camera check",
            ArchiveFailure("download", "camera channel could not be verified"),
            1,
        ),
    ],
)
async def test_recording_preserves_the_result_when_a_download_is_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
    expected: ArchiveFailure,
    expected_downloads: int,
) -> None:
    if await recording_ffmpeg() is None:
        pytest.skip("A supported event recording build of FFmpeg is required")
    assert _FFMPEG is not None
    clip = tmp_path / "incomplete.mpg"
    await _make_color_clip(_FFMPEG, clip, ending_seconds=26, gap=True)
    recording = _stamp_camera_clock(clip.read_bytes(), _OPENING - timedelta(seconds=4))
    clip_end = _OPENING + timedelta(seconds=27)
    archive_now = clip_end
    elapsed = 0.0
    confirmations = 0
    downloads = 0
    loop = asyncio.get_running_loop()
    clock = loop.time
    sleep = asyncio.sleep

    class RecorderClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(archive_now.timestamp(), tz)

    async def confirm_segment(
        _fingerprint: str, _end: datetime
    ) -> bool | ArchiveFailure:
        nonlocal confirmations, archive_now
        confirmations += 1
        if stop == "late confirmation" and confirmations == 2:
            archive_now = clip_end + timedelta(seconds=60)
        if stop == "camera check" and confirmations == 2:
            return expected
        return True

    async def wait_for_retry(seconds: float) -> None:
        nonlocal elapsed
        if stop in {"rejected clip", "temporary response"} and downloads == 2:
            elapsed = 61.0
        await sleep(seconds)

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal downloads, elapsed
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        downloads += 1
        assert downloads <= 2
        if downloads == 2:
            if stop == "temporary response":
                return httpx.Response(503)
            if stop == "active transfer":
                elapsed = 61.0
                await sleep(1)
        return httpx.Response(200, content=recording)

    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    monkeypatch.setattr("app.hikvision.hikvision_archive.datetime", RecorderClock)
    monkeypatch.setattr("app.hikvision.hikvision_archive._RECHECK_SECONDS", 0.01)
    monkeypatch.setattr(
        "app.hikvision.hikvision_archive._RECORDING_REDOWNLOAD_SECONDS", 0
    )
    monkeypatch.setattr(asyncio, "sleep", wait_for_retry)
    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        result = await HikvisionArchive(http, _FFMPEG).recording(
            _OPENING, track_id=301, confirm_segment=confirm_segment
        )
    assert downloads == expected_downloads
    assert result == expected


class _LargeRecording(httpx.AsyncByteStream):
    def __init__(self, video: bytes, padding_mib: int) -> None:
        self._video = video
        self._padding_mib = padding_mib

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._video
        padding_packet = b"\x00\x00\x01\xbe\xff\xfa" + b"\xff" * 65530
        for _ in range(self._padding_mib * 16):
            yield padding_packet


class _InterruptedRecording(_LargeRecording):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in super().__aiter__():
            yield chunk
        yield b"x"
        raise httpx.ReadError("Recording connection interrupted")


@pytest.mark.asyncio
@pytest.mark.parametrize("response_kind", ["complete", "interrupted", "declared"])
async def test_oversized_recording_is_a_terminal_archive_failure(
    response_kind: str,
) -> None:
    downloads = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal downloads
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        downloads += 1
        assert downloads == 1
        if response_kind == "declared":
            return httpx.Response(
                200,
                headers={"Content-Length": str(97 * 1024**2)},
                stream=_InterruptedRecording(b"", 1),
            )
        stream = (
            _InterruptedRecording(b"", 96)
            if response_kind == "interrupted"
            else _LargeRecording(b"clip", 97)
        )
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        archive = HikvisionArchive(http, "unused-ffmpeg")
        assert await archive.collage(_OPENING, track_id=301) == ArchiveFailure(
            "download", "recording exceeds 96 MiB", retryable=False
        )
    assert downloads == 1


@pytest.mark.asyncio
@pytest.mark.skipif(_FFMPEG is None, reason="FFmpeg is not installed")
async def test_recording_larger_than_32_mib_can_produce_a_collage(
    tmp_path: Path,
) -> None:
    assert _FFMPEG is not None
    clip = tmp_path / "fixture.mpg"
    await _make_color_clip(_FFMPEG, clip)
    recording = _stamp_camera_clock(clip.read_bytes(), _OPENING - timedelta(seconds=4))
    downloads = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal downloads
        if request.url.path == _SEARCH:
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        downloads += 1
        assert downloads == 1
        return httpx.Response(200, stream=_LargeRecording(recording, 33))

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        collage = await HikvisionArchive(http, _FFMPEG).collage(_OPENING, track_id=301)

    assert isinstance(collage, ArchiveCollage)
    assert collage.times == tuple(
        _OPENING + timedelta(seconds=offset) for offset in (-1, 1, 6)
    )
    assert len(await _read_collage_pixels(_FFMPEG, collage.jpeg)) == 9
    assert downloads == 1


@pytest.mark.asyncio
@pytest.mark.skipif(_FFMPEG is None, reason="FFmpeg is not installed")
@pytest.mark.parametrize(
    ("alias", "split"), [(False, False), (True, False), (False, True)]
)
async def test_collage_uses_camera_clock_and_waits_for_last_frame(
    tmp_path: Path,
    alias: bool,
    split: bool,
) -> None:
    assert _FFMPEG is not None
    clip = tmp_path / "fixture.mpg"
    await _make_color_clip(_FFMPEG, clip)
    seen = []
    reference = _URI.replace("recorder.invalid", "192.0.2.3") if alias else _URI
    recording = _stamp_camera_clock(
        clip.read_bytes(), _OPENING - timedelta(seconds=4), skip_seconds=1
    )
    first = reference.replace("175030Z", "175026Z")
    second = reference.replace("175020Z", "175026Z")

    class RecorderPeer:
        def get_extra_info(self, name: str) -> tuple[str, int]:
            assert name == "server_addr"
            return "192.0.2.3", 80

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        root = ElementTree.fromstring(request.content)
        if request.url.path == _SEARCH:
            assert root.findtext(".//trackID") == "301"
            assert root.findtext(".//startTime") == "2026-11-22T17:50:18Z"
            assert root.findtext(".//endTime") == "2026-11-22T17:50:30Z"
            if len(seen) == 1:
                response = _search_response(
                    _match(reference.replace("175030Z", "175027Z"), end="17:50:27")
                )
            else:
                matches = (
                    (
                        _match(first, end="17:50:26"),
                        _match(second, start="17:50:26"),
                    )
                    if split
                    else (_match(reference),)
                )
                response = _search_response(
                    _match(_URI.replace("/301/", "/201/"), track=201),
                    *matches,
                )
            if alias:
                response.extensions["network_stream"] = RecorderPeer()
            return response
        assert request.url.path == _DOWNLOAD
        requested = root.findtext("playbackURI")
        assert requested in ({first, second} if split else {reference})
        return httpx.Response(200, content=recording)

    opening = _OPENING.replace(microsecond=990_000) if alias else _OPENING
    async with httpx.AsyncClient(
        base_url="http://recorder.invalid",
        transport=httpx.MockTransport(respond),
    ) as http:
        collage = await HikvisionArchive(http, _FFMPEG).collage(opening, track_id=301)

    assert isinstance(collage, ArchiveCollage)
    assert collage.times == tuple(
        opening + timedelta(seconds=offset) for offset in (-1, 1, 6)
    )
    assert seen == [_SEARCH, _SEARCH] + [_DOWNLOAD] * (2 if split else 1)
    assert collage.timings.archive_wait_seconds >= 2
    assert collage.timings.download_seconds > 0
    assert collage.timings.ffmpeg_seconds > 0
    pixels = await _read_collage_pixels(_FFMPEG, collage.jpeg)
    assert len(pixels) == 9
    for channel, start in enumerate(range(0, 9, 3)):
        rgb = pixels[start : start + 3]
        assert (
            rgb[channel]
            > max(value for index, value in enumerate(rgb) if index != channel) + 100
        )


@pytest.mark.asyncio
@pytest.mark.skipif(_FFMPEG is None, reason="FFmpeg is not installed")
@pytest.mark.parametrize("clock_jump", [False, True])
async def test_fractional_event_keeps_sparse_frames_in_the_requested_second(
    tmp_path: Path, clock_jump: bool
) -> None:
    assert _FFMPEG is not None
    clip = tmp_path / "fixture.mpg"
    red_duration = "3.6" if clock_jump else "4"
    await asyncio.to_thread(
        subprocess.run,
        [
            _FFMPEG,
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=red:s=640x480:r=10:d={red_duration}",
            "-f",
            "lavfi",
            "-i",
            "color=lime:s=640x480:r=10:d=10",
            "-filter_complex",
            "concat=n=2:v=1:a=0",
            "-c:v",
            "mpeg2video",
            "-g",
            "1",
            "-bf",
            "0",
            "-f",
            "vob",
            str(clip),
        ],
        check=True,
        timeout=15,
    )

    def elapsed(seconds: float) -> float:
        return seconds + 0.4 if clock_jump and seconds >= 3.6 else seconds

    phase = 0 if clock_jump else 93_750
    recording = _stamp_camera_clock(
        clip.read_bytes(),
        _OPENING - timedelta(seconds=4) + timedelta(microseconds=phase),
        camera_elapsed=elapsed,
    )
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == _SEARCH:
            assert len(requests) == 1
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        return httpx.Response(200, content=recording)

    opening = _OPENING.replace(microsecond=990_000)
    async with httpx.AsyncClient(
        base_url="http://recorder.invalid",
        transport=httpx.MockTransport(respond),
    ) as http:
        collage = await HikvisionArchive(http, _FFMPEG).collage(opening, track_id=301)

    assert isinstance(collage, ArchiveCollage)
    assert collage.times[0] == opening - timedelta(seconds=1)
    pixels = await _read_collage_pixels(_FFMPEG, collage.jpeg)
    red, green, blue = pixels[:3]
    assert red > max(green, blue) + 100


@pytest.mark.asyncio
@pytest.mark.skipif(_FFMPEG is None, reason="FFmpeg is not installed")
@pytest.mark.parametrize("release_name", ["Release", "Release %done", "Release %03d"])
async def test_collage_accepts_frames_explicitly_stamped_at_start_of_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release_name: str
) -> None:
    assert _FFMPEG is not None
    work = tmp_path / release_name / "tmp"
    work.mkdir(parents=True)
    monkeypatch.setattr(
        "app.hikvision.hikvision_archive.TemporaryDirectory",
        partial(TemporaryDirectory, dir=work),
    )
    clip = tmp_path / "fixture.mpg"
    await asyncio.to_thread(
        subprocess.run,
        [
            _FFMPEG,
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=640x480:r=10:d=13",
            "-vf",
            "select='eq(n,0)+eq(n,30)+eq(n,50)+eq(n,100)+eq(n,120)'",
            "-fps_mode",
            "passthrough",
            "-c:v",
            "mpeg2video",
            "-g",
            "1",
            "-bf",
            "0",
            "-f",
            "vob",
            str(clip),
        ],
        check=True,
        timeout=15,
    )
    recording = _stamp_camera_clock(clip.read_bytes(), _OPENING - timedelta(seconds=4))
    paths = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == _SEARCH:
            assert len(paths) == 1
            return _search_response(_match(_URI))
        assert request.url.path == _DOWNLOAD
        return httpx.Response(200, content=recording)

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid",
        transport=httpx.MockTransport(respond),
    ) as http:
        collage = await HikvisionArchive(http, _FFMPEG).collage(_OPENING, track_id=301)

    assert isinstance(collage, ArchiveCollage)
    assert collage.times == tuple(
        _OPENING + timedelta(seconds=offset) for offset in (-1, 1, 6)
    )
    assert len(await _read_collage_pixels(_FFMPEG, collage.jpeg)) == 9


@pytest.mark.asyncio
@pytest.mark.skipif(_FFMPEG is None, reason="FFmpeg is not installed")
@pytest.mark.parametrize(
    "overlap",
    [
        "conflicting",
        "identical",
        "forbidden",
        "missing",
        "unreadable",
        "bad reference",
        "missing track",
        "vanishes",
        "replaced",
        "replaced after failure",
        "inconsistent interval",
    ],
)
async def test_overlapping_segments_only_attach_when_the_frames_agree(
    tmp_path: Path, overlap: str
) -> None:
    assert _FFMPEG is not None
    clip = tmp_path / "fixture.mpg"
    await _make_color_clip(_FFMPEG, clip)
    video = clip.read_bytes()
    actual_start = _OPENING - timedelta(seconds=4)
    overlap_start = (
        actual_start if overlap == "identical" else actual_start - timedelta(seconds=1)
    )
    recordings = {
        _URI: _stamp_camera_clock(video, actual_start),
        _URI.replace("fixture", "overlap"): _stamp_camera_clock(video, overlap_start),
    }
    downloaded: list[str] = []
    searches = 0
    short_record = _URI.replace("175030Z", "175027Z")
    vanished_record = short_record.replace("fixture", "vanished")
    disappears = {"vanishes", "replaced", "replaced after failure"}

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal searches
        if request.url.path == _SEARCH:
            assert not downloaded
            searches += 1
            if overlap == "bad reference":
                return _search_response(
                    _match(_URI),
                    _match(_URI.replace("recorder.invalid", "other.invalid")),
                )
            if overlap == "missing track":
                return _search_response(
                    _match(_URI), _match(_URI).replace("<trackID>301</trackID>", "")
                )
            if overlap == "inconsistent interval":
                return _search_response(
                    _match(_URI), _match(_URI, start="17:50:10", end="17:50:20")
                )
            if overlap in disappears:
                if searches == 1:
                    if overlap != "vanishes":
                        return _search_response(_match(vanished_record, end="17:50:27"))
                    return _search_response(
                        _match(short_record, end="17:50:27"),
                        _match(vanished_record, end="17:50:27"),
                    )
                if overlap == "replaced after failure" and searches == 2:
                    return httpx.Response(503)
                return _search_response(_match(_URI))
            return _search_response(*(_match(uri) for uri in recordings))
        assert request.url.path == _DOWNLOAD
        root = ElementTree.fromstring(request.content)
        uri = root.findtext("playbackURI")
        assert uri is not None
        downloaded.append(uri)
        if overlap in disappears:
            if uri == vanished_record:
                return httpx.Response(404)
            return httpx.Response(200, content=recordings[_URI])
        if uri != _URI:
            if overlap in {"forbidden", "missing"}:
                return httpx.Response(403 if overlap == "forbidden" else 404)
            if overlap == "unreadable":
                return httpx.Response(200, content=b"fictional unreadable clip")
        return httpx.Response(200, content=recordings[uri])

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid",
        transport=httpx.MockTransport(respond),
    ) as http:
        archive = HikvisionArchive(http, _FFMPEG)
        collage = await archive.collage(_OPENING, track_id=301)
        if overlap == "replaced after failure":
            assert collage == ArchiveFailure("search", "HTTP 503", 503)
            assert isinstance(collage, ArchiveFailure)
            collage = await archive.collage(
                _OPENING, track_id=301, previous_failure=collage
            )

    if overlap in disappears:
        assert searches == (3 if overlap == "replaced after failure" else 2)
        assert downloaded == (
            [_URI, vanished_record] if overlap == "vanishes" else [vanished_record]
        )
        assert collage == ArchiveFailure(
            "verify overlap", "HTTP 404", 404, retryable=False
        )
        return
    invalid = {"bad reference", "missing track", "inconsistent interval"}
    assert downloaded == ([] if overlap in invalid else list(recordings))
    if overlap == "identical":
        assert isinstance(collage, ArchiveCollage)
    elif overlap in {"forbidden", "missing"}:
        status = 403 if overlap == "forbidden" else 404
        assert collage == ArchiveFailure(
            "verify overlap", f"HTTP {status}", status, retryable=False
        )
    elif overlap == "unreadable":
        assert collage == ArchiveFailure(
            "verify overlap",
            "camera clock does not cover target times",
            retryable=False,
        )
    elif overlap in invalid:
        assert collage == ArchiveFailure(
            "search", "archive match could not be verified", retryable=False
        )
    else:
        assert collage == ArchiveFailure(
            "verify overlap", "recordings disagree on a frame", retryable=False
        )


@pytest.mark.asyncio
@pytest.mark.skipif(_FFMPEG is None, reason="FFmpeg is not installed")
@pytest.mark.parametrize("versions", ["long first", "short first", "identical"])
async def test_search_checks_intervals_of_the_same_recording(
    tmp_path: Path, versions: str
) -> None:
    assert _FFMPEG is not None
    clip = tmp_path / "fixture.mpg"
    await _make_color_clip(_FFMPEG, clip)
    recording = _stamp_camera_clock(clip.read_bytes(), _OPENING - timedelta(seconds=4))
    short = _URI.replace("175030Z", "175027Z")
    later = _URI.replace("175020Z", "175027Z").replace("name=fixture", "name=later")
    short_match = _match(short, end="17:50:27")
    long_match = _match(_URI)
    entries = {
        "long first": (long_match, short_match),
        "short first": (short_match, long_match),
        "identical": (short_match, short_match),
    }
    downloads: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _SEARCH:
            return _search_response(*entries[versions], _match(later, start="17:50:27"))
        assert request.url.path == _DOWNLOAD
        reference = ElementTree.fromstring(request.content).findtext("playbackURI")
        assert reference is not None
        downloads.append(reference)
        if reference == _URI:
            return httpx.Response(404)
        assert reference in {short, later}
        return httpx.Response(200, content=recording)

    async with httpx.AsyncClient(
        base_url="http://recorder.invalid", transport=httpx.MockTransport(respond)
    ) as http:
        result = await HikvisionArchive(http, _FFMPEG).collage(_OPENING, track_id=301)

    if versions == "identical":
        assert isinstance(result, ArchiveCollage)
        assert downloads == [short, later]
    else:
        assert isinstance(result, ArchiveFailure)
        assert result == ArchiveFailure(
            "search", "conflicting recording intervals", retryable=False
        )
        assert not downloads


async def _read_collage_pixels(ffmpeg: str, jpeg: bytes) -> bytes:
    result = await asyncio.to_thread(
        subprocess.run,
        [
            ffmpeg,
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-vf",
            "scale=1:3",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        input=jpeg,
        capture_output=True,
        check=True,
        timeout=15,
    )
    return result.stdout
