import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from weakref import ReferenceType, ref
from xml.etree.ElementTree import Element, SubElement, fromstring, tostring
from zoneinfo import ZoneInfo

import httpx
import pytest
from _fixtures import bot_app as _bot_app  # noqa: F401 - register pytest fixture
from telegram.error import TimedOut
from telegram.ext import Application
from telegram.request import HTTPXRequest

from app.bot import hikvision_obstruction
from app.bot.application import build_application
from app.bot.hikvision_obstruction import HikvisionObstructions
from app.core.config import Config, HikvisionConfig, HikvisionRecorder
from app.hikvision.hikvision_archive import (
    ArchiveCollage,
    ArchiveFailure,
    HikvisionArchive,
)
from app.hikvision.hikvision_client import (
    HikvisionClient,
    HikvisionError,
    RecorderTransport,
)
from app.hikvision.hikvision_models import (
    CameraEvent,
    EventKind,
    ObstructionBoundary,
    ObstructionJournal,
    ObstructionJournalCursor,
    ObstructionRecord,
    ObstructionRecovery,
    decode_obstruction_record,
)
from app.i18n.messages import translate

_START = datetime.fromisoformat("2026-11-22T17:50:22+02:00")
_CAMERA = "Workshop"
_CHANNEL = 2
_RECIPIENTS = (123, 456)
_SLEEP = asyncio.sleep
_REPLAY_CONFIG = Config(
    "123456:FICTIONAL_TOKEN",
    _RECIPIENTS,
    time_zone=ZoneInfo("UTC"),
    hikvision=HikvisionConfig(
        HikvisionRecorder("recorder.example.invalid", "operator"), "fictional-secret"
    ),
)


def _seconds(after: float) -> datetime:
    return _START + timedelta(seconds=after)


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_REPLAY_CONFIG], indirect=True)
async def test_obstruction_replay_survives_journal_outage_and_keeps_events_separate(
    bot_app: tuple[
        Application[Any, Any, Any, Any, Any, Any], list[dict[str, Any]], object
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, calls, _ = bot_app
    events: asyncio.Queue[CameraEvent] = asyncio.Queue()
    first_read = asyncio.Event()
    release_failure = asyncio.Event()
    failure_sent = asyncio.Event()
    release_second_failure = asyncio.Event()
    second_failure_sent = asyncio.Event()
    collage_requests: list[tuple[datetime, int]] = []
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0.0
    other_channel, other_name = 4, "Garage"

    channels = {_CHANNEL: _CAMERA, other_channel: other_name}
    rows = (
        (_CHANNEL, 0, ObstructionBoundary.START),
        (other_channel, 7, ObstructionBoundary.STOP),
        (_CHANNEL, 12, ObstructionBoundary.STOP),
        (_CHANNEL, 24, ObstructionBoundary.START),
        (_CHANNEL, 28, ObstructionBoundary.STOP),
    )

    class EventStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            while True:
                event = await events.get()
                root = Element(
                    "EventNotificationAlert",
                    xmlns="http://www.isapi.org/ver20/XMLSchema",
                )
                SubElement(root, "dynChannelID").text = str(event.channel_id)
                SubElement(root, "channelName").text = event.channel_name
                SubElement(root, "dateTime").text = event.occurred_at.isoformat()
                SubElement(root, "eventState").text = "active"
                SubElement(root, "eventType").text = event.kind.value
                payload = tostring(root)
                headers = (
                    "--fixture\r\nContent-Type: application/xml\r\n"
                    f"Content-Length: {len(payload)}\r\n\r\n"
                )
                yield headers.encode() + payload + b"\r\n"
                events.task_done()

    async def recorder(
        self: RecorderTransport, request: httpx.Request
    ) -> httpx.Response:
        if request.method == "GET":
            if request.url.path == "/ISAPI/Event/notification/alertStream":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "multipart/mixed; boundary=fixture"},
                    stream=EventStream(),
                )
            assert request.url.path == "/ISAPI/ContentMgmt/InputProxy/channels"
            root = Element("InputProxyChannelList")
            for channel, name in channels.items():
                item = SubElement(root, "InputProxyChannel")
                SubElement(item, "id").text = str(channel)
                SubElement(item, "name").text = name
            return httpx.Response(200, content=tostring(root))

        assert request.method == "POST"
        assert request.url.path == "/ISAPI/ContentMgmt/logSearch"
        if not first_read.is_set():
            first_read.set()
            await release_failure.wait()
            failure_sent.set()
            return httpx.Response(503)

        query = fromstring(request.content)
        start = datetime.fromisoformat(
            query.findtext("timeSpanList/timeSpan/startTime", "")
        )
        end = datetime.fromisoformat(
            query.findtext("timeSpanList/timeSpan/endTime", "")
        )
        if end >= _seconds(24) and not second_failure_sent.is_set():
            await release_second_failure.wait()
            second_failure_sent.set()
            return httpx.Response(503)
        root = Element("CMSearchResult", xmlns="http://www.isapi.org/ver20/XMLSchema")
        SubElement(root, "searchID").text = query.findtext("searchID")
        SubElement(root, "responseStatus").text = "true"
        matches = SubElement(root, "matchList")
        for channel, at, boundary in rows:
            stamp = _seconds(at)
            if not start <= stamp <= end:
                continue
            item = SubElement(SubElement(matches, "searchMatchItem"), "logDescriptor")
            SubElement(
                item, "metaId"
            ).text = f"log.hikvision.com/Alarm/{boundary.value}/{channel}"
            SubElement(item, "localId").text = f"D{channel}"
            SubElement(item, "StartDateTime").text = stamp.isoformat()
        SubElement(root, "numOfMatches").text = str(len(matches))
        SubElement(root, "responseStatusStrg").text = (
            "OK" if len(matches) else "NO MATCHES"
        )
        return httpx.Response(200, content=tostring(root))

    async def collage(
        self: HikvisionArchive, occurred_at: datetime, *, track_id: int
    ) -> ArchiveFailure:
        collage_requests.append((occurred_at, track_id))
        return ArchiveFailure("search", "no confirmed frame", retryable=False)

    async def wait_for_calls(count: int) -> None:
        async with asyncio.timeout(3):
            while len(calls) < count:
                await _SLEEP(0.005)
        assert len(calls) == count

    def message(camera: str, key: str, at: int) -> str:
        heading = translate("hikvision.heading").format(camera=camera)
        row = translate(key).format(
            time=_seconds(at).astimezone(UTC).strftime("%H:%M:%S")
        )
        return f"{heading}\n{row}"

    def check_sent(start: int, text: str) -> dict[int, int]:
        outgoing = calls[start : start + len(_RECIPIENTS)]
        assert {call["chat_id"] for call in outgoing} == set(_RECIPIENTS)
        assert all(
            call["text"] == text and "message_id" not in call for call in outgoing
        )
        return {
            call["chat_id"]: index for index, call in enumerate(outgoing, start + 1)
        }

    def check_recovery(
        start: int, text: str, at: int, seconds: int, ids: dict[int, int]
    ) -> None:
        recovery = translate("hikvision.obstruction_recovered").format(
            time=_seconds(at).astimezone(UTC).strftime("%H:%M:%S"),
            duration=translate("hikvision.seconds").format(count=seconds),
        )
        updates = calls[start : start + len(_RECIPIENTS)]
        assert {call["chat_id"]: call["message_id"] for call in updates} == ids
        assert all(call["text"] == f"{text}\n{recovery}" for call in updates)

    monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
    monkeypatch.setattr("app.bot.hikvision_monitor.which", lambda _: "fictional-ffmpeg")
    monkeypatch.setattr(HikvisionArchive, "collage", collage)
    monkeypatch.setattr(RecorderTransport, "handle_async_request", recorder)
    await app.start()
    try:
        events.put_nowait(_active(0))
        await wait_for_calls(2)
        async with asyncio.timeout(3):
            await first_read.wait()
        opening = message(_CAMERA, "hikvision.obstruction", 0)
        first_ids = check_sent(0, opening)

        events.put_nowait(
            CameraEvent(_CHANNEL, _seconds(3), EventKind.LINE_CROSSING, _CAMERA)
        )
        await wait_for_calls(4)
        check_sent(2, message(_CAMERA, "hikvision.line_crossing", 3))
        events.put_nowait(
            CameraEvent(other_channel, _seconds(4), EventKind.INTRUSION, other_name)
        )
        await wait_for_calls(6)
        check_sent(4, message(other_name, "hikvision.intrusion", 4))

        async with asyncio.timeout(3):
            release_failure.set()
            await failure_sent.wait()
        for at in (0, 1, 2, 2, 4, 5, 6, 9, 11, 13):
            elapsed = at
            events.put_nowait(_active(at))
            async with asyncio.timeout(3):
                await events.join()
        elapsed = 20
        await wait_for_calls(8)
        check_recovery(6, opening, 12, 12, first_ids)

        elapsed = 24
        events.put_nowait(_active(24))
        await wait_for_calls(10)
        next_opening = message(_CAMERA, "hikvision.obstruction", 24)
        second_ids = check_sent(8, next_opening)
        assert not second_failure_sent.is_set()
        release_second_failure.set()
        async with asyncio.timeout(3):
            await second_failure_sent.wait()
        elapsed = 31
        await wait_for_calls(12)
        check_recovery(10, next_opening, 28, 4, second_ids)
        assert collage_requests == [
            (_seconds(0), 201),
            (_seconds(3), 201),
            (_seconds(4), 401),
            (_seconds(24), 201),
        ]
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "photo_outcome",
    [
        "confirmed",
        "timeout-delivered",
        "timeout-text",
        "retry-expires",
        "retry-overdue",
    ],
)
async def test_recovery_edits_delivered_collages_after_releasing_the_jpeg(
    monkeypatch: pytest.MonkeyPatch,
    photo_outcome: str,
) -> None:
    events: asyncio.Queue[CameraEvent] = asyncio.Queue()
    updates: asyncio.Queue[tuple[str, int, int, str]] = asyncio.Queue()
    allow_recovery = asyncio.Event()
    acknowledge_second_photo = asyncio.Event()
    collage_ref: ReferenceType[ArchiveCollage] | None = None
    camera_name, channel = "Hall", 3
    frame_times = (_seconds(-1), _seconds(1), _seconds(6))
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0.0
    second_uploads = 0
    rate_limited = photo_outcome.startswith("retry-")

    class TrackableCollage(ArchiveCollage):
        pass

    async def collage(
        self: HikvisionArchive, *args: Any, **kwargs: Any
    ) -> ArchiveCollage:
        nonlocal collage_ref
        result = TrackableCollage(b"fictional JPEG", frame_times)
        collage_ref = ref(result)
        return result

    async def watch(self: HikvisionClient, **kwargs: Any) -> AsyncIterator[CameraEvent]:
        while True:
            yield await events.get()

    async def names(self: HikvisionClient) -> dict[int, str]:
        return {channel: camera_name}

    async def journal(
        self: HikvisionClient, start: datetime, end: datetime, *, zone: tzinfo
    ) -> ObstructionJournal:
        await allow_recovery.wait()
        return ObstructionJournal(
            tuple(
                ObstructionRecord(channel, stamp, boundary)
                for stamp, boundary in (
                    (_START, ObstructionBoundary.START),
                    (_seconds(1), ObstructionBoundary.STOP),
                )
                if start <= stamp <= end
            )
        )

    async def telegram(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        nonlocal second_uploads
        operation = url.rsplit("/", 1)[-1]
        if operation == "getMe":
            result = {"id": 99, "is_bot": True, "first_name": "Test"}
        else:
            params = request_data.parameters
            chat = int(params["chat_id"])
            message_id = params.get("message_id", chat)
            content = (
                params["media"]["caption"]
                if operation == "editMessageMedia"
                else params.get("caption", params.get("text"))
            )
            updates.put_nowait((operation, chat, message_id, content))
            if operation == "editMessageMedia" and chat == _RECIPIENTS[-1]:
                second_uploads += 1
                await acknowledge_second_photo.wait()
                if rate_limited and second_uploads > 1:
                    return 429, json.dumps(
                        {
                            "ok": False,
                            "description": "Too Many Requests",
                            "parameters": {
                                "retry_after": 1
                                if photo_outcome == "retry-overdue"
                                else 4
                            },
                        }
                    ).encode()
                if photo_outcome != "confirmed":
                    raise TimedOut
            if (
                operation == "editMessageCaption"
                and chat == _RECIPIENTS[-1]
                and photo_outcome == "timeout-text"
            ):
                return 400, json.dumps(
                    {
                        "ok": False,
                        "description": "Bad Request: there is no caption in the message to edit",
                    }
                ).encode()
            result = {
                "message_id": message_id,
                "date": 1,
                "chat": {"id": chat, "type": "private"},
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    monkeypatch.setattr("app.bot.hikvision_monitor.which", lambda _: "fictional-ffmpeg")
    monkeypatch.setattr(HikvisionArchive, "collage", collage)
    monkeypatch.setattr(HikvisionClient, "watch", watch)
    monkeypatch.setattr(HikvisionClient, "camera_names", names)
    monkeypatch.setattr(HikvisionClient, "obstruction_journal", journal)
    monkeypatch.setattr(HTTPXRequest, "do_request", telegram)
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            _RECIPIENTS,
            time_zone=ZoneInfo("UTC"),
            hikvision=HikvisionConfig(
                HikvisionRecorder("recorder.example.invalid", "operator"),
                "fictional-secret",
            ),
        )
    )
    async with app:
        await app.start()
        try:
            async with asyncio.timeout(5):
                events.put_nowait(
                    CameraEvent(channel, _START, EventKind.OBSTRUCTION, camera_name)
                )
                initial = [await updates.get() for _ in range(4)]
            assert collage_ref is not None and collage_ref() is not None
            acknowledge_second_photo.set()
            for _ in range(10):
                await asyncio.sleep(0)
            in_progress = []
            if rate_limited:
                elapsed = 294 if photo_outcome == "retry-overdue" else 296
                allow_recovery.set()
                for _ in range(10):
                    await asyncio.sleep(0)
                elapsed += 3
                async with asyncio.timeout(2):
                    in_progress = [await updates.get(), await updates.get()]
            if photo_outcome != "confirmed":
                if photo_outcome != "retry-overdue":
                    elapsed = 299
                    for _ in range(10):
                        await asyncio.sleep(0)
                assert collage_ref() is not None
                elapsed = 301
                for _ in range(10):
                    await asyncio.sleep(0)
            assert collage_ref() is None
            allow_recovery.set()
            count = len(_RECIPIENTS) + int(photo_outcome == "timeout-text")
            if rate_limited:
                elapsed = 304
                count = 1
            async with asyncio.timeout(5):
                recovered = in_progress + [await updates.get() for _ in range(count)]
        finally:
            await app.stop()

    assert {(operation, chat, message) for operation, chat, message, _ in initial} == {
        (operation, chat, chat)
        for operation in ("sendMessage", "editMessageMedia")
        for chat in _RECIPIENTS
    }
    duration = translate("hikvision.seconds").format(count=1)
    row = translate("hikvision.obstruction_recovered").format(
        time="15:50:23", duration=duration
    )
    frames = translate("hikvision.frames").format(
        times="15:50:21 · 15:50:23 · 15:50:28"
    )
    expected_updates = {("editMessageCaption", chat, chat) for chat in _RECIPIENTS}
    if photo_outcome == "timeout-text":
        expected_updates.add(("editMessageText", _RECIPIENTS[-1], _RECIPIENTS[-1]))
    if rate_limited:
        expected_updates.add(("editMessageMedia", _RECIPIENTS[-1], _RECIPIENTS[-1]))
        assert second_uploads == 2
    assert {
        (operation, chat, message) for operation, chat, message, _ in recovered
    } == expected_updates
    assert all(
        content.endswith(
            f"\n{row}" if operation == "editMessageText" else f"\n{row}\n{frames}"
        )
        for operation, _, _, content in recovered
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("buffered", [False, True])
async def test_recorder_search_reaches_recovery_after_system_sleep(
    monkeypatch: pytest.MonkeyPatch,
    buffered: bool,
) -> None:
    wall = datetime(2026, 11, 22, 15, 50, 22, tzinfo=UTC)
    start = _START.astimezone(UTC)
    stop = start + timedelta(hours=2)
    recovered = asyncio.get_running_loop().create_future()
    bounds: list[datetime] = []

    class WallClock:
        @staticmethod
        def now(tz: tzinfo | None = None) -> datetime:
            return wall.astimezone(tz)

    async def journal(
        self: HikvisionClient, from_time: datetime, end: datetime, *, zone: tzinfo
    ) -> ObstructionJournal:
        nonlocal wall
        bounds.append(end)
        if len(bounds) == 1:
            wall += timedelta(hours=2)
            if buffered:
                monitor.observe(
                    CameraEvent(_CHANNEL, _seconds(1), EventKind.OBSTRUCTION, _CAMERA)
                )
        return ObstructionJournal(
            tuple(
                ObstructionRecord(_CHANNEL, when, boundary)
                for when, boundary in (
                    (start, ObstructionBoundary.START),
                    (stop, ObstructionBoundary.STOP),
                )
                if from_time <= when <= end
            )
        )

    monkeypatch.setattr(hikvision_obstruction, "datetime", WallClock)
    monkeypatch.setattr(HikvisionClient, "obstruction_journal", journal)
    async with httpx.AsyncClient(base_url="http://recorder.example.invalid") as http:
        monitor = HikvisionObstructions(
            HikvisionClient(http), lambda _: recovered.set_result
        )
        monitor.observe(CameraEvent(_CHANNEL, _START, EventKind.OBSTRUCTION, _CAMERA))
        task = asyncio.create_task(monitor.run())
        try:
            async with asyncio.timeout(4):
                assert await recovered == ObstructionRecovery(start, stop)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert bounds[0] < stop <= bounds[1]


@pytest.mark.asyncio
async def test_recovery_search_extends_past_a_late_first_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = _START.astimezone(UTC)
    stop = start + timedelta(minutes=4)
    wall = start + timedelta(minutes=3)
    recovered = asyncio.get_running_loop().create_future()
    bounds: list[datetime] = []

    class WallClock:
        @staticmethod
        def now(tz: tzinfo | None = None) -> datetime:
            return wall.astimezone(tz)

    async def journal(
        self: HikvisionClient, from_time: datetime, end: datetime, *, zone: tzinfo
    ) -> ObstructionJournal:
        nonlocal wall
        bounds.append(from_time)
        wall = stop
        return ObstructionJournal(
            tuple(
                ObstructionRecord(_CHANNEL, when, boundary)
                for when, boundary in (
                    (start, ObstructionBoundary.START),
                    (stop, ObstructionBoundary.STOP),
                )
                if from_time <= when <= end
            )
        )

    monkeypatch.setattr(hikvision_obstruction, "datetime", WallClock)
    monkeypatch.setattr(HikvisionClient, "obstruction_journal", journal)
    async with httpx.AsyncClient(base_url="http://recorder.example.invalid") as http:
        monitor = HikvisionObstructions(
            HikvisionClient(http), lambda _: recovered.set_result
        )
        monitor.observe(
            CameraEvent(_CHANNEL, _seconds(180), EventKind.OBSTRUCTION, _CAMERA)
        )
        task = asyncio.create_task(monitor.run())
        try:
            async with asyncio.timeout(11):
                assert await recovered == ObstructionRecovery(start, stop)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert bounds[0] > start >= bounds[-1]


class _Journal:
    def __init__(self) -> None:
        self.elapsed = 0.0
        self.records: list[ObstructionRecord] = []
        self.reads: list[tuple[float, datetime, datetime]] = []
        self.alerts: list[CameraEvent] = []
        self.alert_references: list[
            ReferenceType[Callable[[ObstructionRecovery | None], None]]
        ] = []
        self.edits: list[tuple[CameraEvent, ObstructionRecovery | None]] = []
        self.fail_next = False
        self.paginate_next = False
        self.release_next_read: asyncio.Event | None = None

    def log(
        self,
        after: float,
        boundary: ObstructionBoundary,
        *,
        channel: int = _CHANNEL,
    ) -> None:
        self.records.append(ObstructionRecord(channel, _seconds(after), boundary))

    def open_alert(
        self, event: CameraEvent
    ) -> Callable[[ObstructionRecovery | None], None]:
        self.alerts.append(event)

        def recover(recovery: ObstructionRecovery | None) -> None:
            self.edits.append((event, recovery))

        self.alert_references.append(ref(recover))
        return recover

    async def advance(self, to: float) -> None:
        self.elapsed = to
        for _ in range(15):
            await asyncio.sleep(0)


@asynccontextmanager
async def _run_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[HikvisionObstructions, _Journal]]:
    recorder = _Journal()
    loop = asyncio.get_running_loop()
    real_time = loop.time

    async def journal(
        self: HikvisionClient,
        start: datetime,
        end: datetime,
        *,
        zone: tzinfo,
        previous: ObstructionJournal | None = None,
    ) -> ObstructionJournal:
        recorder.reads.append((recorder.elapsed, start, end))
        if recorder.fail_next:
            recorder.fail_next = False
            raise HikvisionError("Recorder unavailable.", status_code=503)
        rows = tuple(
            record
            for record in recorder.records
            if record.occurred_at is None or start <= record.occurred_at <= end
        )
        release = recorder.release_next_read
        if release is not None:
            recorder.release_next_read = None
            await release.wait()
        if recorder.paginate_next:
            recorder.paginate_next = False
            return ObstructionJournal(
                rows[:1],
                ObstructionJournalCursor("test", 50, start, end, zone, object()),
            )
        return ObstructionJournal(rows)

    monkeypatch.setattr(loop, "time", lambda: real_time() + recorder.elapsed)
    monkeypatch.setattr(HikvisionClient, "obstruction_journal", journal)
    async with httpx.AsyncClient(base_url="http://recorder.example.invalid") as http:
        monitor = HikvisionObstructions(HikvisionClient(http), recorder.open_alert)
        task = asyncio.create_task(monitor.run())
        try:
            yield monitor, recorder
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _active(after: float, channel: int = _CHANNEL) -> CameraEvent:
    return CameraEvent(channel, _seconds(after), EventKind.OBSTRUCTION, _CAMERA)


@pytest.mark.asyncio
async def test_repeated_hour_record_leaves_only_its_own_alert_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zone = ZoneInfo("Europe/Kyiv")
    first_at = datetime(2026, 10, 25, 3, 15, tzinfo=zone, fold=1)
    later_at = datetime(2026, 10, 25, 4, 10, tzinfo=zone)
    stop_at = later_at + timedelta(seconds=7)
    first = CameraEvent(_CHANNEL, first_at, EventKind.OBSTRUCTION, _CAMERA)
    later = CameraEvent(_CHANNEL, later_at, EventKind.OBSTRUCTION, _CAMERA)
    ambiguous_stop = decode_obstruction_record(
        fromstring(
            f"<logDescriptor><metaId>log.hikvision.com/Alarm/hideStop/{_CHANNEL}</metaId>"
            f"<localId>D{_CHANNEL}</localId><StartDateTime>2026-10-25T03:15:05Z</StartDateTime>"
            "</logDescriptor>"
        ),
        zone,
    )
    assert ambiguous_stop is not None and ambiguous_stop.occurred_at is None
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.records.extend(
            (
                ObstructionRecord(
                    _CHANNEL, first_at.astimezone(UTC), ObstructionBoundary.START
                ),
                ambiguous_stop,
            )
        )
        monitor.observe(first)
        await recorder.advance(12)
        assert not recorder.edits

        elapsed = (later_at.astimezone(UTC) - first_at.astimezone(UTC)).total_seconds()
        await recorder.advance(elapsed)
        recorder.records.extend(
            (
                ObstructionRecord(
                    _CHANNEL, later_at.astimezone(UTC), ObstructionBoundary.START
                ),
                ObstructionRecord(
                    _CHANNEL, stop_at.astimezone(UTC), ObstructionBoundary.STOP
                ),
            )
        )
        monitor.observe(later)
        await recorder.advance(elapsed + 8)

    assert recorder.alerts == [first, later]
    assert recorder.edits == [
        (later, ObstructionRecovery(later_at.astimezone(UTC), stop_at.astimezone(UTC)))
    ]


@pytest.mark.asyncio
async def test_burst_shares_one_check_and_journal_opens_distinct_episode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        monitor.observe(_active(0))
        assert recorder.alerts == [_active(0)]
        await recorder.advance(0)
        assert len(recorder.reads) == 1

        for after in (*range(1, 9), 10, 10, 10):
            monitor.observe(_active(after))
        await recorder.advance(1)
        assert len(recorder.reads) == 1

        recorder.log(0, ObstructionBoundary.START)
        recorder.log(7, ObstructionBoundary.STOP)
        recorder.log(9, ObstructionBoundary.START)
        await recorder.advance(3)
        assert recorder.alerts == [_active(0), _active(9)]
        assert recorder.edits == [
            (_active(0), ObstructionRecovery(_START, _seconds(7)))
        ]
        assert len(recorder.reads) == 2

        recorder.log(12, ObstructionBoundary.STOP)
        await recorder.advance(8)
        await recorder.advance(40)

    assert recorder.alerts == [_active(0), _active(9)]
    assert recorder.edits == [
        (_active(0), ObstructionRecovery(_START, _seconds(7))),
        (_active(9), ObstructionRecovery(_seconds(9), _seconds(12))),
    ]
    assert [at for at, _, _ in recorder.reads] == [0, 3, 8]


@pytest.mark.asyncio
@pytest.mark.parametrize("new_episode", [False, True])
async def test_tail_wakes_one_followup_without_replaying_earlier_journal(
    monkeypatch: pytest.MonkeyPatch,
    new_episode: bool,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(-70, ObstructionBoundary.START)
        recorder.log(-65, ObstructionBoundary.STOP)
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(7, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(8)
        assert recorder.alerts == [_active(0)]
        monitor.observe(_active(8))
        await recorder.advance(8)
        if new_episode:
            recorder.log(9, ObstructionBoundary.START)
            recorder.log(11, ObstructionBoundary.STOP)
        await recorder.advance(12)
        assert len(recorder.reads) == 2
        await recorder.advance(14)
        await recorder.advance(80)

    expected = [_active(0), _active(9)] if new_episode else [_active(0)]
    assert recorder.alerts == expected
    assert [at for at, _, _ in recorder.reads] == [8, 8, 14]


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", [1, 5, 6, 3600])
async def test_new_warning_after_recovery_during_journal_outage(
    monkeypatch: pytest.MonkeyPatch, gap: int
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(7, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(8)
        assert recorder.edits == [
            (_active(0), ObstructionRecovery(_seconds(0), _seconds(7)))
        ]

        signal = 7 + gap
        await recorder.advance(signal)
        recorder.fail_next = True
        reads_before = len(recorder.reads)
        monitor.observe(_active(signal))
        expected = [_active(0), _active(signal)] if gap > 5 else [_active(0)]
        assert recorder.alerts == expected
        await recorder.advance(signal)
        assert len(recorder.reads) == reads_before + 1
        assert not recorder.fail_next
        assert recorder.alerts == expected
        assert len(recorder.edits) == 1

        if gap > 5:
            recorder.log(signal - 1, ObstructionBoundary.START)
            recorder.log(signal + 2, ObstructionBoundary.STOP)
        await recorder.advance(signal + 60)

    assert recorder.alerts == expected
    if gap > 5:
        assert len(recorder.edits) == 2
        assert recorder.edits[-1] == (
            _active(signal),
            ObstructionRecovery(_seconds(signal - 1), _seconds(signal + 2)),
        )
    else:
        assert len(recorder.edits) == 1


@pytest.mark.asyncio
async def test_immediate_warning_keeps_earlier_trigger_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(7, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(8)

        await recorder.advance(11)
        monitor.observe(_active(11))
        await recorder.advance(11)
        await recorder.advance(13)
        monitor.observe(_active(13))
        assert recorder.alerts == [_active(0), _active(13)]

        recorder.log(10, ObstructionBoundary.START)
        recorder.log(12, ObstructionBoundary.STOP)
        await recorder.advance(17)
        assert recorder.alerts == [_active(0), _active(13), _active(10)]
        assert recorder.edits[-1] == (
            _active(10),
            ObstructionRecovery(_seconds(10), _seconds(12)),
        )

        recorder.records.pop()
        recorder.log(19, ObstructionBoundary.STOP)
        await recorder.advance(25)
        assert len(recorder.edits) == 2

        recorder.log(12, ObstructionBoundary.STOP)
        recorder.log(13, ObstructionBoundary.START)
        await recorder.advance(35)
        assert recorder.alerts == [_active(0), _active(13), _active(10)]
        assert recorder.edits[-1] == (
            _active(13),
            ObstructionRecovery(_seconds(13), _seconds(19)),
        )


@pytest.mark.asyncio
async def test_new_warning_remembers_stop_seen_on_nearby_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(7, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(8)

        recorder.log(8, ObstructionBoundary.START)
        recorder.log(10, ObstructionBoundary.STOP)
        await recorder.advance(11)
        monitor.observe(_active(11))
        await recorder.advance(11)
        assert recorder.alerts == [_active(0)]

        await recorder.advance(13)
        monitor.observe(_active(13))
        assert recorder.alerts == [_active(0), _active(13)]
        recorder.records.pop()
        recorder.log(19, ObstructionBoundary.STOP)
        await recorder.advance(21)
        assert len(recorder.edits) == 1

        recorder.log(10, ObstructionBoundary.STOP)
        recorder.log(12, ObstructionBoundary.START)
        await recorder.advance(30)
        assert recorder.alerts == [_active(0), _active(13)]
        assert recorder.edits[-1] == (
            _active(13),
            ObstructionRecovery(_seconds(12), _seconds(19)),
        )


@pytest.mark.asyncio
async def test_new_warning_respects_recovery_from_earlier_search_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(7, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(8)

        recorder.log(10, ObstructionBoundary.START)
        recorder.log(11.5, ObstructionBoundary.STOP)
        release = asyncio.Event()
        recorder.release_next_read = release
        await recorder.advance(11)
        monitor.observe(_active(11))
        await recorder.advance(11)
        assert recorder.release_next_read is None

        await recorder.advance(13)
        monitor.observe(_active(13))
        assert recorder.alerts == [_active(0), _active(13)]
        recorder.records.pop()
        recorder.log(19, ObstructionBoundary.STOP)
        recorder.elapsed = 20
        release.set()
        await recorder.advance(20)
        assert recorder.alerts == [_active(0), _active(13), _active(10)]
        assert len(recorder.edits) == 2
        assert recorder.edits[-1] == (
            _active(10),
            ObstructionRecovery(_seconds(10), _seconds(11.5)),
        )

        recorder.log(11.5, ObstructionBoundary.STOP)
        recorder.log(12, ObstructionBoundary.START)
        await recorder.advance(30)
        assert recorder.alerts == [_active(0), _active(13), _active(10)]
        assert recorder.edits[-1] == (
            _active(13),
            ObstructionRecovery(_seconds(12), _seconds(19)),
        )


@pytest.mark.asyncio
async def test_missing_old_stop_cannot_bind_new_warning_to_old_episode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(7, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(8)
        first_recovery = (_active(0), ObstructionRecovery(_seconds(0), _seconds(7)))

        await recorder.advance(13)
        monitor.observe(_active(13))
        assert recorder.alerts == [_active(0), _active(13)]
        recorder.records.pop()
        recorder.log(18, ObstructionBoundary.STOP)
        await recorder.advance(20)
        assert recorder.edits == [first_recovery]

        recorder.log(7, ObstructionBoundary.STOP)
        recorder.log(12, ObstructionBoundary.START)
        await recorder.advance(30)
        assert recorder.alerts == [_active(0), _active(13)]
        assert recorder.edits == [
            first_recovery,
            (_active(13), ObstructionRecovery(_seconds(12), _seconds(18))),
        ]


@pytest.mark.asyncio
async def test_late_signal_cannot_lose_confirmed_stop_for_next_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        monitor.observe(_active(0))
        await recorder.advance(0)
        await recorder.advance(190)
        monitor.observe(_active(190))
        recorder.log(7, ObstructionBoundary.STOP)
        await recorder.advance(196)
        assert recorder.edits == [
            (_active(0), ObstructionRecovery(_seconds(0), _seconds(7)))
        ]

        await recorder.advance(197)
        monitor.observe(_active(8))
        await recorder.advance(197)
        assert recorder.alerts == [_active(0)]
        assert recorder.alert_references[0]() is None

        recorder.fail_next = True
        await recorder.advance(198)
        monitor.observe(_active(198))
        assert recorder.alerts == [_active(0), _active(198)]
        await recorder.advance(198)
        assert not recorder.fail_next
        assert len(recorder.edits) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("late_repeat", [False, True])
async def test_later_live_check_keeps_the_journal_start_before_its_signal(
    monkeypatch: pytest.MonkeyPatch,
    late_repeat: bool,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(18.5, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(20)
        monitor.observe(_active(20))
        await recorder.advance(20)
        recorder.log(19, ObstructionBoundary.START)
        recorder.log(22.5, ObstructionBoundary.STOP)
        if late_repeat:
            await recorder.advance(23.5)
            monitor.observe(_active(23.5))
        await recorder.advance(30)

    assert recorder.alerts == [_active(0), _active(19)]
    assert recorder.edits[-1] == (
        _active(19),
        ObstructionRecovery(_seconds(19), _seconds(22.5)),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("started_at", "triggered_at", "temporarily_missing"),
    [(19, 20, False), (20.1, 20.8, False), (19, 20, True)],
)
async def test_earlier_start_can_be_confirmed_after_the_scheduled_followup(
    monkeypatch: pytest.MonkeyPatch,
    started_at: float,
    triggered_at: float,
    temporarily_missing: bool,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(17, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(triggered_at)
        recorder.log(started_at, ObstructionBoundary.START)
        monitor.observe(_active(triggered_at))
        await recorder.advance(triggered_at)
        if temporarily_missing:
            recorder.records.pop()
        await recorder.advance(26)
        assert recorder.alerts == [_active(0)]
        if temporarily_missing:
            recorder.log(started_at, ObstructionBoundary.START)
        recorder.log(35, ObstructionBoundary.STOP)
        await recorder.advance(40)

    assert recorder.alerts == [_active(0), _active(started_at)]
    assert recorder.edits[-1] == (
        _active(started_at),
        ObstructionRecovery(_seconds(started_at), _seconds(35)),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("remove_stop_at", [None, 20, 23])
async def test_stop_before_trigger_ends_the_check_without_an_old_alert(
    monkeypatch: pytest.MonkeyPatch,
    remove_stop_at: float | None,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(15, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(20)
        recorder.log(16, ObstructionBoundary.START)
        if remove_stop_at == 20:
            recorder.log(18, ObstructionBoundary.STOP)
        monitor.observe(_active(20))
        await recorder.advance(20)
        if remove_stop_at != 20:
            recorder.log(18, ObstructionBoundary.STOP)
        if remove_stop_at is not None:
            await recorder.advance(remove_stop_at)
            recorder.records.pop()
            recorder.log(24, ObstructionBoundary.STOP)
        await recorder.advance(26)
        reads_after_stop = len(recorder.reads)
        await recorder.advance(80)

    assert recorder.alerts == [_active(0)]
    assert reads_after_stop == (4 if remove_stop_at == 23 else 3)
    assert len(recorder.reads) == reads_after_stop


@pytest.mark.asyncio
@pytest.mark.parametrize("old_start_already_reported", [False, True])
async def test_incomplete_journal_does_not_widen_discovery_for_later_reads(
    monkeypatch: pytest.MonkeyPatch,
    old_start_already_reported: bool,
) -> None:
    first = 14 if old_start_already_reported else 0
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(first, ObstructionBoundary.START)
        recorder.log(16 if old_start_already_reported else 15, ObstructionBoundary.STOP)
        monitor.observe(_active(first))
        await recorder.advance(20 - first)
        if old_start_already_reported:
            recorder.records.pop()
        else:
            recorder.log(16, ObstructionBoundary.START)
        monitor.observe(_active(20))
        await recorder.advance(20 - first)
        assert recorder.alerts == [_active(first)]
        recorder.log(16 if old_start_already_reported else 17, ObstructionBoundary.STOP)
        recorder.log(18, ObstructionBoundary.START)
        recorder.log(19, ObstructionBoundary.STOP)
        recorder.log(20, ObstructionBoundary.START)
        recorder.log(22, ObstructionBoundary.STOP)
        await recorder.advance(27 - first)

    assert recorder.alerts == [_active(first), _active(20)]
    assert recorder.edits[-1] == (
        _active(20),
        ObstructionRecovery(_seconds(20), _seconds(22)),
    )


@pytest.mark.asyncio
async def test_releases_finished_alerts_outside_the_journal_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(3, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(20)
        old_alert = recorder.alert_references[0]
        assert old_alert() is not None

        await recorder.advance(300)
        recorder.log(300, ObstructionBoundary.START)
        monitor.observe(_active(300))
        await recorder.advance(300)
        assert old_alert() is None

        current_alert = recorder.alert_references[1]
        await recorder.advance(500)
        assert current_alert() is not None
        recorder.log(510, ObstructionBoundary.STOP)
        await recorder.advance(540)
        assert recorder.edits[-1] == (
            _active(300),
            ObstructionRecovery(_seconds(300), _seconds(510)),
        )

        await recorder.advance(600)
        recorder.log(600, ObstructionBoundary.START)
        monitor.observe(_active(600))
        await recorder.advance(600)
        assert current_alert() is not None


@pytest.mark.asyncio
async def test_distinct_journal_start_gets_alert_without_previous_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(9, ObstructionBoundary.START)
        recorder.log(12, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(15)
        await recorder.advance(30)

    assert recorder.alerts == [_active(0), _active(9)]
    assert recorder.edits == [
        (_active(9), ObstructionRecovery(_seconds(9), _seconds(12)))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("original_stop_visible", [False, True])
async def test_later_unmatched_stop_does_not_change_confirmed_recovery(
    monkeypatch: pytest.MonkeyPatch,
    original_stop_visible: bool,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(7, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(8)
        first_recovery = (_active(0), ObstructionRecovery(_seconds(0), _seconds(7)))
        assert recorder.edits == [first_recovery]

        if not original_stop_visible:
            recorder.records.pop()
        recorder.log(11, ObstructionBoundary.STOP)
        await recorder.advance(12)
        monitor.observe(_active(12))
        await recorder.advance(12)
        await recorder.advance(19)

    assert recorder.alerts == [_active(0)]
    assert recorder.edits == [first_recovery]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_signal", [0, 0.1], ids=["whole-second", "fractional"])
async def test_notifies_second_start_in_same_second_when_order_is_known(
    monkeypatch: pytest.MonkeyPatch,
    first_signal: float,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0.1, ObstructionBoundary.START)
        recorder.log(0.8, ObstructionBoundary.START)
        monitor.observe(_active(first_signal))
        await recorder.advance(3)
        recorder.log(4, ObstructionBoundary.STOP)
        await recorder.advance(7)

    if first_signal:
        assert recorder.alerts == [_active(first_signal), _active(0.8)]
        assert recorder.edits == [
            (_active(0.8), ObstructionRecovery(_seconds(0.8), _seconds(4)))
        ]
    else:
        assert recorder.alerts == [_active(first_signal)]
        assert not recorder.edits


@pytest.mark.asyncio
async def test_missing_conflicting_stop_does_not_restore_disputed_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(15, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(20)
        first = (_active(0), ObstructionRecovery(_seconds(0), _seconds(15)))
        assert recorder.edits == [first]

        await recorder.advance(21)
        recorder.log(7, ObstructionBoundary.STOP)
        monitor.observe(_active(21))
        await recorder.advance(21)
        withdrawn = (_active(0), None)
        assert recorder.edits == [first, withdrawn]

        recorder.records.pop()
        await recorder.advance(27)
        assert recorder.edits == [first, withdrawn]

        recorder.log(7, ObstructionBoundary.STOP)
        recorder.records.pop(1)
        await recorder.advance(35)

    assert recorder.edits == [
        first,
        withdrawn,
        (_active(0), ObstructionRecovery(_seconds(0), _seconds(7))),
    ]


@pytest.mark.asyncio
async def test_missing_old_stop_does_not_rebind_first_warning_to_old_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(7, ObstructionBoundary.STOP)
        await recorder.advance(10)
        monitor.observe(_active(10))
        await recorder.advance(10)

        recorder.records.pop()
        recorder.log(12, ObstructionBoundary.STOP)
        await recorder.advance(16)
        assert not recorder.edits

        recorder.log(7, ObstructionBoundary.STOP)
        recorder.log(10, ObstructionBoundary.START)
        await recorder.advance(25)

    assert recorder.alerts == [_active(10)]
    assert recorder.edits == [
        (_active(10), ObstructionRecovery(_seconds(10), _seconds(12))),
    ]


@pytest.mark.asyncio
async def test_known_whole_second_start_keeps_its_recovery_among_fractional_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(0.5, ObstructionBoundary.STOP)
        recorder.log(0.8, ObstructionBoundary.START)
        monitor.observe(_active(0.1))
        await recorder.advance(3)
        assert recorder.edits == [
            (_active(0.1), ObstructionRecovery(_seconds(0), _seconds(0.5))),
        ]

    assert recorder.alerts == [_active(0.1), _active(0.8)]


@pytest.mark.asyncio
async def test_previously_matched_start_resolves_later_same_second_episode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        monitor.observe(_active(0))
        await recorder.advance(0)
        recorder.log(0.3, ObstructionBoundary.STOP)
        recorder.log(0.6, ObstructionBoundary.START)
        recorder.log(2, ObstructionBoundary.STOP)
        await recorder.advance(3)

    assert recorder.alerts == [_active(0), _active(0.6)]
    assert recorder.edits == [
        (_active(0), ObstructionRecovery(_seconds(0), _seconds(0.3))),
        (_active(0.6), ObstructionRecovery(_seconds(0.6), _seconds(2))),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_reported", [False, True])
async def test_fractional_signal_matches_the_episode_still_open_at_that_time(
    monkeypatch: pytest.MonkeyPatch,
    previous_reported: bool,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(0.3, ObstructionBoundary.STOP)
        if previous_reported:
            monitor.observe(_active(0))
            await recorder.advance(8)
        recorder.log(0.6, ObstructionBoundary.START)
        recorder.log(1.4, ObstructionBoundary.STOP)
        monitor.observe(_active(0.7))
        await recorder.advance(20)

    second = _active(0.6) if previous_reported else _active(0.7)
    assert recorder.alerts == ([_active(0)] if previous_reported else []) + [second]
    assert recorder.edits[-1] == (
        second,
        ObstructionRecovery(_seconds(0.6), _seconds(1.4)),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_reported", [False, True])
async def test_whole_second_signal_keeps_earlier_match_when_a_later_start_appears(
    monkeypatch: pytest.MonkeyPatch,
    previous_reported: bool,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        if previous_reported:
            recorder.log(0, ObstructionBoundary.START)
            recorder.log(6, ObstructionBoundary.STOP)
            monitor.observe(_active(0))
            await recorder.advance(8)
        await recorder.advance(10)
        recorder.log(9.8, ObstructionBoundary.START)
        monitor.observe(_active(10))
        await recorder.advance(10)
        recorder.log(10.3, ObstructionBoundary.STOP)
        recorder.log(10.6, ObstructionBoundary.START)
        recorder.log(12, ObstructionBoundary.STOP)
        await recorder.advance(17)

    earlier = _active(9.8) if previous_reported else _active(10)
    assert recorder.alerts == ([_active(0)] if previous_reported else []) + [
        earlier,
        _active(10.6),
    ]
    assert recorder.edits[-2:] == [
        (earlier, ObstructionRecovery(_seconds(9.8), _seconds(10.3))),
        (_active(10.6), ObstructionRecovery(_seconds(10.6), _seconds(12))),
    ]


@pytest.mark.asyncio
async def test_missing_initial_start_cannot_extend_the_first_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(-10, ObstructionBoundary.START)
        recorder.log(0, ObstructionBoundary.START)
        monitor.observe(_active(0))
        await recorder.advance(0)

        recorder.records.pop()
        recorder.log(5, ObstructionBoundary.STOP)
        await recorder.advance(6)
        assert not recorder.edits

        recorder.log(0, ObstructionBoundary.START)
        await recorder.advance(40)

    assert recorder.alerts == [_active(0)]
    assert recorder.edits == [
        (_active(0), ObstructionRecovery(_seconds(0), _seconds(5)))
    ]


@pytest.mark.asyncio
async def test_missing_awaited_start_does_not_withdraw_an_earlier_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(6, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(8)
        first_recovery = (_active(0), ObstructionRecovery(_seconds(0), _seconds(6)))
        assert recorder.edits == [first_recovery]

        await recorder.advance(10)
        recorder.log(9, ObstructionBoundary.START)
        monitor.observe(_active(10))
        await recorder.advance(10)
        recorder.records.pop()
        recorder.log(11, ObstructionBoundary.STOP)
        await recorder.advance(17)
        assert recorder.alerts == [_active(0)]
        assert recorder.edits == [first_recovery]

        recorder.log(9, ObstructionBoundary.START)
        await recorder.advance(40)

    assert recorder.alerts == [_active(0), _active(9)]
    assert recorder.edits == [
        first_recovery,
        (_active(9), ObstructionRecovery(_seconds(9), _seconds(11))),
    ]


@pytest.mark.asyncio
async def test_missing_known_start_cannot_close_an_earlier_obstruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        monitor.observe(_active(0))
        await recorder.advance(0)
        recorder.log(2, ObstructionBoundary.START)
        await recorder.advance(3)
        assert recorder.alerts == [_active(0), _active(2)]

        recorder.records.pop()
        recorder.log(7, ObstructionBoundary.STOP)
        await recorder.advance(10)
        assert not recorder.edits

        recorder.log(2, ObstructionBoundary.START)
        await recorder.advance(30)

    assert recorder.edits == [
        (_active(2), ObstructionRecovery(_seconds(2), _seconds(7)))
    ]


@pytest.mark.asyncio
async def test_journal_failure_and_pages_keep_camera_alerts_independent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(3, ObstructionBoundary.STOP)
        recorder.log(0, ObstructionBoundary.START, channel=4)
        recorder.log(5, ObstructionBoundary.STOP, channel=4)
        recorder.fail_next = True
        recorder.paginate_next = True
        monitor.observe(_active(0))
        monitor.observe(_active(0, channel=4))
        await recorder.advance(7)
        assert recorder.alerts == [_active(0), _active(0, channel=4)]
        assert recorder.edits == [
            (_active(0, channel=4), ObstructionRecovery(_START, _seconds(5)))
        ]
        await recorder.advance(10)

    assert recorder.edits == [
        (_active(0, channel=4), ObstructionRecovery(_START, _seconds(5))),
        (_active(0), ObstructionRecovery(_START, _seconds(3))),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_stop", "start_arrives_last"), [(15, False), (180, False), (180, True)]
)
async def test_journal_correction_updates_the_original_alert(
    monkeypatch: pytest.MonkeyPatch,
    first_stop: int,
    start_arrives_last: bool,
) -> None:
    next_start = first_stop - 5
    corrected_stop = next_start - 3
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(first_stop, ObstructionBoundary.STOP)
        monitor.observe(_active(0))
        await recorder.advance(first_stop + 1)
        if start_arrives_last:
            recorder.log(corrected_stop, ObstructionBoundary.STOP)
        else:
            recorder.log(next_start, ObstructionBoundary.START)
        monitor.observe(_active(first_stop + 1))
        await recorder.advance(first_stop + 1)
        if start_arrives_last:
            recorder.log(next_start, ObstructionBoundary.START)
        else:
            recorder.log(corrected_stop, ObstructionBoundary.STOP)
        await recorder.advance(first_stop + 7)

    assert recorder.alerts == [_active(0), _active(next_start)]
    assert recorder.edits[:2] == [
        (_active(0), ObstructionRecovery(_START, _seconds(first_stop))),
        (_active(0), None),
    ]
    final_recoveries = [
        (
            _active(next_start),
            ObstructionRecovery(_seconds(next_start), _seconds(first_stop)),
        ),
        (_active(0), ObstructionRecovery(_START, _seconds(corrected_stop))),
    ]
    assert recorder.edits[2:] == (
        final_recoveries[::-1] if start_arrives_last else final_recoveries
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("wake_again", [False, True])
async def test_corrected_journal_reuses_the_first_warning_for_its_episode(
    monkeypatch: pytest.MonkeyPatch,
    wake_again: bool,
) -> None:
    async with _run_journal(monkeypatch) as (monitor, recorder):
        recorder.log(0, ObstructionBoundary.START)
        recorder.log(12, ObstructionBoundary.STOP)
        monitor.observe(_active(10))
        await recorder.advance(0)
        await recorder.advance(3)
        assert recorder.edits == [
            (_active(10), ObstructionRecovery(_START, _seconds(12)))
        ]
        if wake_again:
            await recorder.advance(6)
        recorder.log(7, ObstructionBoundary.STOP)
        recorder.log(10, ObstructionBoundary.START)
        if wake_again:
            monitor.observe(_active(16))
            await recorder.advance(6)
        await recorder.advance(12)
        reads_after_recovery = len(recorder.reads)
        await recorder.advance(60)

    assert recorder.alerts == [_active(10)]
    assert recorder.edits == [
        (_active(10), ObstructionRecovery(_START, _seconds(12))),
        (_active(10), ObstructionRecovery(_seconds(10), _seconds(12))),
    ]
    assert len(recorder.reads) == reads_after_recovery
