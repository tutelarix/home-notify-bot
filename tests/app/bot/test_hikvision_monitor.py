import asyncio
import json
from collections import Counter
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from telegram.error import TimedOut
from telegram.request import HTTPXRequest

from app.bot.application import build_application
from app.bot.deye_monitor import InverterMonitor
from app.core.config import Config, DeyeConfig, HikvisionConfig, HikvisionRecorder
from app.hikvision.hikvision_archive import (
    ArchiveCollage,
    ArchiveFailure,
    ArchiveTimings,
    HikvisionArchive,
)
from app.hikvision.hikvision_client import HikvisionClient, HikvisionError
from app.hikvision.hikvision_models import CameraEvent, EventKind
from app.i18n.messages import translate
from app.inverter.deye_client import DeyeClient
from app.inverter.deye_models import Reading, decode_reading
from app.schedules.yasno import Address, Snapshot, YasnoClient
from app.schedules.yasno_models import DaySchedule, ScheduleStatus

_START = datetime(2026, 11, 22, 17, 50, 22, tzinfo=UTC)
_RECIPIENTS = (123, 456)
_HALL = "Hall"
_SECOND_CAMERA = "Main hall lift"
_ARCHIVE_UNAVAILABLE = ArchiveFailure("search", "recordings do not cover target times")


@pytest.fixture(autouse=True)
def offline_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every application test independent of FFmpeg and a recorder."""
    monkeypatch.setattr("app.bot.hikvision_monitor.which", lambda _: "fake-ffmpeg")
    monkeypatch.setattr(
        HikvisionArchive, "collage", AsyncMock(return_value=_ARCHIVE_UNAVAILABLE)
    )


def _event(channel: int, after: int, kind: EventKind) -> CameraEvent:
    return CameraEvent(channel, _START + timedelta(seconds=after), kind)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_edit_times_out", [False, True])
async def test_camera_windows_and_recipient_edits_through_application(
    monkeypatch: pytest.MonkeyPatch,
    first_edit_times_out: bool,
) -> None:
    events: asyncio.Queue[CameraEvent] = asyncio.Queue()
    calls: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
    allow_first = asyncio.Event()
    allow_names = asyncio.Event()
    stopped = asyncio.Event()
    sends: Counter[int] = Counter()

    async def watch(
        self: HikvisionClient, **kwargs: Any
    ) -> AsyncGenerator[CameraEvent]:
        try:
            while True:
                yield await events.get()
        finally:
            stopped.set()

    async def camera_names(self: HikvisionClient) -> dict[int, str]:
        await allow_names.wait()
        return {3: _HALL, 2: _SECOND_CAMERA}

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        operation = url.rsplit("/", 1)[-1]
        if operation == "getMe":
            result = {"id": 999, "is_bot": True, "first_name": "Test"}
        else:
            params = dict(request_data.parameters)
            chat_id = int(params["chat_id"])
            row = params["text"]
            await calls.put((operation, params))
            if operation == "sendMessage":
                sends[chat_id] += 1
                message_id = sends[chat_id]
                if chat_id == _RECIPIENTS[0] and message_id == 1:
                    await allow_first.wait()
            else:
                assert operation == "editMessageText"
                message_id = params["message_id"]
                if first_edit_times_out and row.endswith(
                    translate("hikvision.line_crossing").format(time="17:50:24")
                ):
                    raise TimedOut
            result = {
                "message_id": message_id,
                "date": 1,
                "chat": {"id": chat_id, "type": "private"},
                "text": row,
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(HikvisionClient, "watch", watch)
    monkeypatch.setattr(HikvisionClient, "camera_names", camera_names)
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    config = Config(
        "123456:FICTIONAL_TOKEN",
        _RECIPIENTS,
        time_zone=ZoneInfo("UTC"),
        hikvision=HikvisionConfig(
            HikvisionRecorder("recorder.example.invalid", "operator"),
            "fictional-secret",
        ),
    )
    app = build_application(config)
    async with app:
        await app.start()
        try:
            async with asyncio.timeout(2):
                events.put_nowait(CameraEvent(3, _START, EventKind.INTRUSION, _HALL))
                initial = [await calls.get() for _ in _RECIPIENTS]
                allow_names.set()
                events.put_nowait(_event(3, 2, EventKind.LINE_CROSSING))
                edit = await calls.get()
                events.put_nowait(_event(2, 2, EventKind.LINE_CROSSING))
                other = [await calls.get() for _ in _RECIPIENTS]
                events.put_nowait(_event(3, 10, EventKind.LINE_CROSSING))
                next_window = [await calls.get() for _ in _RECIPIENTS]
                events.put_nowait(_event(3, 9, EventKind.INTRUSION))
                second_edit = await calls.get()
                events.put_nowait(_event(3, 11, EventKind.INTRUSION))
                later_edits = [await calls.get() for _ in _RECIPIENTS]
                allow_first.set()
                final = await calls.get()
        finally:
            await app.stop()

    heading = translate("hikvision.heading").format(camera=_HALL)
    other_heading = translate("hikvision.heading").format(camera=_SECOND_CAMERA)
    intrusion = translate("hikvision.intrusion").format(time="17:50:22")
    crossing = translate("hikvision.line_crossing").format(time="17:50:24")
    third = translate("hikvision.intrusion").format(time="17:50:31")
    fourth = translate("hikvision.line_crossing").format(time="17:50:32")
    fifth = translate("hikvision.intrusion").format(time="17:50:33")
    assert {op for op, _ in initial + other + next_window} == {"sendMessage"}
    assert all(params["text"] == f"{heading}\n{intrusion}" for _, params in initial)
    assert all(params["text"] == f"{other_heading}\n{crossing}" for _, params in other)
    assert all(params["text"] == f"{heading}\n{fourth}" for _, params in next_window)
    assert all(
        op == "editMessageText"
        and params["message_id"] == 3
        and params["text"] == f"{heading}\n{fourth}\n{fifth}"
        for op, params in later_edits
    )
    assert edit[1]["text"] == f"{heading}\n{intrusion}\n{crossing}"
    assert (
        second_edit[1]["text"]
        == final[1]["text"]
        == f"{heading}\n{intrusion}\n{crossing}\n{third}"
    )
    assert all(
        op == "editMessageText" and params["message_id"] == 1
        for op, params in (edit, second_edit, final)
    )
    assert [int(params["chat_id"]) for _, params in (edit, second_edit, final)] == [
        456,
        456,
        123,
    ]
    assert sends == {123: 3, 456: 3}
    assert calls.empty()
    assert stopped.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ffmpeg", "scenario"),
    [
        (None, "found"),
        ("fake-ffmpeg", "hall_and_d2"),
        ("fake-ffmpeg", "missed"),
        (None, "expired"),
    ],
)
async def test_late_unnamed_channel_updates_each_original_message(
    monkeypatch: pytest.MonkeyPatch, ffmpeg: str | None, scenario: str
) -> None:
    events: asyncio.Queue[CameraEvent] = asyncio.Queue()
    calls: asyncio.Queue[tuple[str, int, str]] = asyncio.Queue()
    startup_lookup = asyncio.Event()
    cooldown_elapsed = asyncio.Event()
    refresh_started: asyncio.Queue[None] = asyncio.Queue()
    refresh_results: asyncio.Queue[dict[int, str]] = asyncio.Queue()
    next_message_id = 0
    observed = 0.0
    with_hall = scenario == "hall_and_d2"
    channel = 2 if with_hall else 4

    async def watch(
        self: HikvisionClient, **kwargs: Any
    ) -> AsyncGenerator[CameraEvent]:
        while True:
            yield await events.get()

    async def camera_names() -> dict[int, str]:
        if not startup_lookup.is_set():
            startup_lookup.set()
            return {3: _HALL}
        refresh_started.put_nowait(None)
        return await refresh_results.get()

    names = AsyncMock(side_effect=camera_names)

    async def prepare_collage(
        opened_at: datetime, *, track_id: int
    ) -> ArchiveCollage | ArchiveFailure:
        if (opened_at, track_id) not in {
            (_START, 301),
            (_START + timedelta(seconds=12), 201),
        }:
            return _ARCHIVE_UNAVAILABLE
        return ArchiveCollage(
            b"\xff\xd8fictional-jpeg\xff\xd9",
            tuple(opened_at + timedelta(seconds=offset) for offset in (-1, 1, 6)),
        )

    collage = AsyncMock(side_effect=prepare_collage)
    sleep = asyncio.sleep

    async def delay(seconds: float) -> None:
        if seconds == 10:
            await cooldown_elapsed.wait()
        else:
            await sleep(seconds)

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        nonlocal next_message_id
        operation = url.rsplit("/", 1)[-1]
        if operation == "getMe":
            result = {"id": 999, "is_bot": True, "first_name": "Test"}
        else:
            params = request_data.parameters
            if operation == "sendMessage":
                next_message_id += 1
                message_id = next_message_id
            else:
                message_id = params["message_id"]
            match operation:
                case "sendMessage" | "editMessageText":
                    content = params["text"]
                case "editMessageMedia":
                    content = params["media"]["caption"]
                case "editMessageCaption":
                    content = params["caption"]
                case _:
                    pytest.fail(f"Unexpected Telegram call: {operation}")
            calls.put_nowait((operation, message_id, content))
            result = {
                "message_id": message_id,
                "date": 1,
                "chat": {"id": params["chat_id"], "type": "private"},
                "text": content,
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(asyncio, "sleep", delay)
    monkeypatch.setattr("app.bot.hikvision_monitor.monotonic", lambda: observed)
    monkeypatch.setattr("app.bot.hikvision_monitor.which", lambda _: ffmpeg)
    monkeypatch.setattr(HikvisionClient, "watch", watch)
    monkeypatch.setattr(HikvisionClient, "camera_names", names)
    monkeypatch.setattr(HikvisionArchive, "collage", collage)
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            time_zone=ZoneInfo("UTC"),
            hikvision=HikvisionConfig(
                HikvisionRecorder("recorder.example.invalid", "operator"),
                "fictional-secret",
            ),
        )
    )
    fallback = translate("hikvision.heading").format(camera=f"D{channel}")
    named = translate("hikvision.heading").format(camera=_SECOND_CAMERA)
    intrusion = translate("hikvision.intrusion").format(time="17:50:34")
    crossing = translate("hikvision.line_crossing").format(time="17:50:35")
    next_window = translate("hikvision.intrusion").format(time="17:50:45")
    later = translate("hikvision.intrusion").format(time="17:50:55")
    hall_heading = translate("hikvision.heading").format(camera=_HALL)
    hall_opening = translate("hikvision.intrusion").format(time="17:50:22")
    hall_crossing = translate("hikvision.line_crossing").format(time="17:50:24")
    frames = translate("hikvision.frames").format(
        times="17:50:21 · 17:50:23 · 17:50:28"
    )
    unnamed_frames = translate("hikvision.frames").format(
        times="17:50:33 · 17:50:35 · 17:50:40"
    )
    first_edit = "editMessageCaption" if with_hall else "editMessageText"
    first_suffix = f"\n{unnamed_frames}" if with_hall else ""

    async with app:
        await app.start()
        try:
            async with asyncio.timeout(2):
                await startup_lookup.wait()
                events.put_nowait(_event(channel, 12, EventKind.INTRUSION))
                assert await calls.get() == (
                    "sendMessage",
                    1,
                    f"{fallback}\n{intrusion}",
                )
                assert names.await_count == 1
                if with_hall:
                    assert await calls.get() == (
                        "editMessageMedia",
                        1,
                        f"{fallback}\n{intrusion}{first_suffix}",
                    )

                cooldown_elapsed.set()
                await refresh_started.get()
                if scenario == "expired":
                    observed = 301.0
                    refresh_results.put_nowait({channel: _SECOND_CAMERA})
                    await sleep(0)
                    assert calls.empty()
                    events.put_nowait(_event(1, 13, EventKind.LINE_CROSSING))
                    assert await calls.get() == (
                        "sendMessage",
                        2,
                        f"{translate('hikvision.heading').format(camera='D1')}\n{crossing}",
                    )
                    await refresh_started.get()
                    refresh_results.put_nowait(
                        {channel: _SECOND_CAMERA, 1: _SECOND_CAMERA}
                    )
                    assert await calls.get() == (
                        "editMessageText",
                        2,
                        f"{named}\n{crossing}",
                    )
                    assert calls.empty()
                    return
                events.put_nowait(_event(channel, 13, EventKind.LINE_CROSSING))
                assert await calls.get() == (
                    first_edit,
                    1,
                    f"{fallback}\n{intrusion}\n{crossing}{first_suffix}",
                )
                events.put_nowait(_event(channel, 23, EventKind.INTRUSION))
                assert await calls.get() == (
                    "sendMessage",
                    2,
                    f"{fallback}\n{next_window}",
                )
                assert names.await_count == 2
                if with_hall:
                    events.put_nowait(_event(3, 0, EventKind.INTRUSION))
                    assert await calls.get() == (
                        "sendMessage",
                        3,
                        f"{hall_heading}\n{hall_opening}",
                    )
                    assert await calls.get() == (
                        "editMessageMedia",
                        3,
                        f"{hall_heading}\n{hall_opening}\n{frames}",
                    )

                second_window_rows = next_window
                if scenario == "missed":
                    refresh_results.put_nowait({})
                    await refresh_started.get()
                    refresh_results.put_nowait({})
                    await sleep(0)
                    assert refresh_started.empty()
                    assert names.await_count == 3

                    events.put_nowait(_event(channel, 24, EventKind.LINE_CROSSING))
                    second_crossing = translate("hikvision.line_crossing").format(
                        time="17:50:46"
                    )
                    second_window_rows = f"{next_window}\n{second_crossing}"
                    assert await calls.get() == (
                        "editMessageText",
                        2,
                        f"{fallback}\n{second_window_rows}",
                    )
                    await refresh_started.get()

                refresh_results.put_nowait({3: _HALL, channel: _SECOND_CAMERA})
                assert {await calls.get(), await calls.get()} == {
                    (first_edit, 1, f"{named}\n{intrusion}\n{crossing}{first_suffix}"),
                    ("editMessageText", 2, f"{named}\n{second_window_rows}"),
                }
                events.put_nowait(_event(channel, 33, EventKind.INTRUSION))
                assert await calls.get() == (
                    "sendMessage",
                    4 if with_hall else 3,
                    f"{named}\n{later}",
                )
                if with_hall:
                    events.put_nowait(_event(3, 2, EventKind.LINE_CROSSING))
                    assert await calls.get() == (
                        "editMessageCaption",
                        3,
                        f"{hall_heading}\n{hall_opening}\n{hall_crossing}\n{frames}",
                    )
                    collage.assert_any_await(_START, track_id=301)
                    collage.assert_any_await(
                        _START + timedelta(seconds=12), track_id=201
                    )
        finally:
            await app.stop()

    assert names.await_count == (4 if scenario == "missed" else 2)
    assert calls.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("after", "lookup_in_flight", "first_channel", "later_old_event"),
    [
        (2, False, 3, False),
        (12, False, 3, False),
        (2, True, 3, False),
        (8, False, 2, False),
        (5, False, 2, False),
        (0, False, 3, False),
        (6, False, 3, False),
        (3, False, 3, False),
        (4, False, 3, False),
        (4, False, 3, True),
    ],
)
async def test_reconnect_refreshes_camera_name_without_relabeling_old_alert(
    monkeypatch: pytest.MonkeyPatch,
    after: int,
    lookup_in_flight: bool,
    first_channel: int,
    later_old_event: bool,
) -> None:
    events: asyncio.Queue[CameraEvent | HikvisionError] = asyncio.Queue()
    calls: asyncio.Queue[tuple[str, int, str]] = asyncio.Queue()
    lookup_started = asyncio.Event()
    release_old_lookup = asyncio.Event()
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()
    cooldown_started = asyncio.Event()
    release_cooldown = asyncio.Event()
    sent = 0
    initial_name = _SECOND_CAMERA if after in {0, 3, 4} else _HALL
    resumed_name = _SECOND_CAMERA.upper() if after == 3 else _SECOND_CAMERA

    async def watch(
        self: HikvisionClient, **kwargs: Any
    ) -> AsyncGenerator[CameraEvent]:
        while True:
            item = await events.get()
            if isinstance(item, HikvisionError):
                kwargs["on_failure"](item)
            else:
                yield item

    async def camera_names() -> dict[int, str]:
        if not lookup_started.is_set():
            lookup_started.set()
            if lookup_in_flight:
                await release_old_lookup.wait()
            return {3: initial_name}
        refresh_started.set()
        await release_refresh.wait()
        return {2: "Door", 3: resumed_name}

    sleep = asyncio.sleep

    async def delay(seconds: float) -> None:
        if seconds == 10 and lookup_in_flight and not refresh_started.is_set():
            cooldown_started.set()
            await release_cooldown.wait()
        else:
            await sleep(0 if seconds == 10 else seconds)

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        nonlocal sent
        operation = url.rsplit("/", 1)[-1]
        if operation == "getMe":
            result = {"id": 999, "is_bot": True, "first_name": "Test"}
        else:
            data = request_data.parameters
            if operation == "sendMessage":
                sent += 1
                message_id = sent
            else:
                message_id = data["message_id"]
            match operation:
                case "editMessageMedia":
                    content = data["media"]["caption"]
                case "editMessageCaption":
                    content = data["caption"]
                case _:
                    content = data["text"]
            calls.put_nowait((operation, message_id, content))
            result = {
                "message_id": message_id,
                "date": 1,
                "chat": {"id": data["chat_id"], "type": "private"},
                "text": content,
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    names = AsyncMock(side_effect=camera_names)

    async def prepare_collage(
        opened_at: datetime, *, track_id: int
    ) -> ArchiveCollage | ArchiveFailure:
        if track_id != 301 or not (
            (after not in {0, 3, 4, 6} and opened_at == _START)
            or (after == 12 and opened_at == new_hall_opening)
        ):
            return _ARCHIVE_UNAVAILABLE
        return ArchiveCollage(
            b"\xff\xd8fictional-jpeg\xff\xd9",
            tuple(opened_at + timedelta(seconds=offset) for offset in (-1, 1, 6)),
        )

    collage = AsyncMock(side_effect=prepare_collage)
    monkeypatch.setattr(asyncio, "sleep", delay)
    monkeypatch.setattr(HikvisionClient, "watch", watch)
    monkeypatch.setattr(HikvisionClient, "camera_names", names)
    monkeypatch.setattr(HikvisionArchive, "collage", collage)
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            time_zone=ZoneInfo("UTC"),
            hikvision=HikvisionConfig(
                HikvisionRecorder("recorder.example.invalid", "operator"), "secret"
            ),
        )
    )
    hall = translate("hikvision.heading").format(camera=_HALL)
    initial_heading = translate("hikvision.heading").format(camera=initial_name)
    unnamed = translate("hikvision.heading").format(camera=f"D{first_channel}")
    changed = translate("hikvision.heading").format(camera=resumed_name)
    door = translate("hikvision.heading").format(camera="Door")
    first = translate("hikvision.intrusion").format(time="17:50:22")
    frame_times = translate("hikvision.frames").format(
        times="17:50:21 · 17:50:23 · 17:50:28"
    )
    cross_time = (_START + timedelta(seconds=after)).strftime("%H:%M:%S")
    cross = translate("hikvision.line_crossing").format(time=cross_time)
    resume_offset = after if first_channel == 3 else after + 3
    resume_time = (_START + timedelta(seconds=resume_offset)).strftime("%H:%M:%S")
    resume_event = translate("hikvision.line_crossing").format(time=resume_time)
    next_time = (_START + timedelta(seconds=after + 10)).strftime("%H:%M:%S")
    next_event = translate("hikvision.intrusion").format(time=next_time)
    old_cross = translate("hikvision.line_crossing").format(time="17:50:23")
    last_before_disconnect = translate("hikvision.intrusion").format(time="17:50:25")
    new_hall_opening = _START + timedelta(seconds=after + 11)

    async with app:
        await app.start()
        try:
            async with asyncio.timeout(2):
                await lookup_started.wait()
                events.put_nowait(
                    CameraEvent(
                        3,
                        _START,
                        EventKind.INTRUSION,
                        _HALL if lookup_in_flight else None,
                    )
                )
                assert await calls.get() == (
                    "sendMessage",
                    1,
                    f"{initial_heading}\n{first}",
                )
                if after not in {0, 3, 4, 6}:
                    assert await calls.get() == (
                        "editMessageMedia",
                        1,
                        f"{hall}\n{first}\n{frame_times}",
                    )
                if after == 5:
                    events.put_nowait(
                        CameraEvent(
                            3, _START + timedelta(seconds=3), EventKind.INTRUSION, _HALL
                        )
                    )
                    assert await calls.get() == (
                        "editMessageCaption",
                        1,
                        f"{hall}\n{first}\n{last_before_disconnect}\n{frame_times}",
                    )
                if later_old_event:
                    events.put_nowait(_event(3, 6, EventKind.INTRUSION))
                    row = translate("hikvision.intrusion").format(time="17:50:28")
                    assert await calls.get() == (
                        "editMessageText",
                        1,
                        f"{initial_heading}\n{first}\n{row}",
                    )

                events.put_nowait(HikvisionError("Recorder event stream closed."))
                if after == 3:
                    events.put_nowait(
                        CameraEvent(
                            3,
                            _START + timedelta(seconds=3),
                            EventKind.LINE_CROSSING,
                            resumed_name,
                        )
                    )
                else:
                    events.put_nowait(
                        _event(first_channel, resume_offset, EventKind.LINE_CROSSING)
                    )
                assert await calls.get() == (
                    "sendMessage",
                    2,
                    f"{changed if after == 3 else unnamed}\n{resume_event}",
                )
                release_old_lookup.set()
                if lookup_in_flight:
                    await cooldown_started.wait()
                    assert not refresh_started.is_set()
                    release_cooldown.set()
                await refresh_started.wait()
                assert calls.empty()
                if after in {2, 5}:
                    events.put_nowait(
                        CameraEvent(
                            3,
                            _START + timedelta(seconds=1),
                            EventKind.LINE_CROSSING,
                            _HALL,
                        )
                    )
                    assert await calls.get() == (
                        "editMessageCaption",
                        1,
                        "\n".join(
                            (
                                hall,
                                first,
                                old_cross,
                                last_before_disconnect,
                                frame_times,
                            )
                            if after == 5
                            else (hall, first, old_cross, frame_times)
                        ),
                    )
                    assert calls.empty()
                if after == 4:
                    events.put_nowait(
                        CameraEvent(
                            3,
                            _START + timedelta(seconds=5),
                            EventKind.INTRUSION,
                            resumed_name,
                        )
                    )
                    row = translate("hikvision.intrusion").format(time="17:50:27")
                    assert await calls.get() == (
                        "editMessageText",
                        2,
                        f"{changed}\n{cross}\n{row}",
                    )
                release_refresh.set()
                if after not in {3, 4}:
                    assert await calls.get() == (
                        "editMessageText",
                        2,
                        f"{changed if first_channel == 3 else door}\n{resume_event}",
                    )
                if after == 0:
                    events.put_nowait(_event(3, 3, EventKind.INTRUSION))
                    row = translate("hikvision.intrusion").format(time="17:50:25")
                    assert await calls.get() == (
                        "editMessageText",
                        2,
                        f"{changed}\n{cross}\n{row}",
                    )
                if after == 6:
                    events.put_nowait(
                        CameraEvent(
                            3,
                            _START + timedelta(seconds=4),
                            EventKind.INTRUSION,
                            _SECOND_CAMERA,
                        )
                    )
                    row = translate("hikvision.intrusion").format(time="17:50:26")
                    assert await calls.get() == ("sendMessage", 3, f"{changed}\n{row}")
                if first_channel == 2:
                    if after == 8:
                        events.put_nowait(
                            CameraEvent(
                                3,
                                _START + timedelta(seconds=1),
                                EventKind.LINE_CROSSING,
                                _HALL,
                            )
                        )
                        assert await calls.get() == (
                            "editMessageCaption",
                            1,
                            f"{hall}\n{first}\n{old_cross}\n{frame_times}",
                        )
                    events.put_nowait(_event(3, after, EventKind.LINE_CROSSING))
                    assert await calls.get() == (
                        "sendMessage",
                        3,
                        f"{changed}\n{cross}",
                    )
                if lookup_in_flight:
                    events.put_nowait(_event(3, 4, EventKind.LINE_CROSSING))
                    lift_cross = translate("hikvision.line_crossing").format(
                        time="17:50:26"
                    )
                    assert await calls.get() == (
                        "editMessageText",
                        2,
                        f"{changed}\n{cross}\n{lift_cross}",
                    )
                    events.put_nowait(
                        CameraEvent(
                            3, _START + timedelta(seconds=3), EventKind.INTRUSION, _HALL
                        )
                    )
                    hall_event = translate("hikvision.intrusion").format(
                        time="17:50:25"
                    )
                    assert await calls.get() == (
                        "editMessageCaption",
                        1,
                        f"{hall}\n{first}\n{old_cross}\n{hall_event}\n{frame_times}",
                    )

                if after == 2 and not lookup_in_flight:
                    events.put_nowait(
                        CameraEvent(
                            3, _START + timedelta(seconds=3), EventKind.INTRUSION, _HALL
                        )
                    )
                    hall_event = translate("hikvision.intrusion").format(
                        time="17:50:25"
                    )
                    updated_hall = f"{hall}\n{first}\n{old_cross}\n{hall_event}"
                    assert await calls.get() == (
                        "editMessageCaption",
                        1,
                        f"{updated_hall}\n{frame_times}",
                    )
                    events.put_nowait(_event(3, 4, EventKind.LINE_CROSSING))
                    unnamed_cross = translate("hikvision.line_crossing").format(
                        time="17:50:26"
                    )
                    assert await calls.get() == (
                        "editMessageText",
                        2,
                        f"{changed}\n{cross}\n{unnamed_cross}",
                    )
                else:
                    events.put_nowait(_event(3, after + 10, EventKind.INTRUSION))
                    assert await calls.get() == (
                        "sendMessage",
                        3 if first_channel == 3 and after != 6 else 4,
                        f"{changed}\n{next_event}",
                    )
                if after == 12:
                    events.put_nowait(
                        CameraEvent(3, new_hall_opening, EventKind.INTRUSION, _HALL)
                    )
                    new_hall_event = translate("hikvision.intrusion").format(
                        time=new_hall_opening.strftime("%H:%M:%S")
                    )
                    assert await calls.get() == (
                        "sendMessage",
                        4,
                        f"{hall}\n{new_hall_event}",
                    )
                    operation, message_id, caption = await calls.get()
                    assert (operation, message_id) == ("editMessageMedia", 4)
                    assert caption.startswith(f"{hall}\n{new_hall_event}\n")
        finally:
            await app.stop()

    assert calls.empty()
    assert names.await_count == 2
    collage.assert_any_await(_START, track_id=301)
    if after == 12:
        collage.assert_any_await(new_hall_opening, track_id=301)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reconnect", "name_source", "no_previous_window"),
    [
        (False, "renamed", False),
        (True, "renamed", False),
        (False, "lookup", False),
        (False, "event", False),
        (True, "event", False),
        (True, "refreshed", False),
        (True, "refreshed_only", False),
        (True, "renamed_before_reconnect", False),
        (False, "renamed", True),
        (True, "renamed", True),
    ],
)
async def test_late_unnamed_event_uses_camera_window_before_name_change(
    monkeypatch: pytest.MonkeyPatch,
    reconnect: bool,
    name_source: str,
    no_previous_window: bool,
) -> None:
    events: asyncio.Queue[CameraEvent | HikvisionError] = asyncio.Queue()
    calls: asyncio.Queue[tuple[str, int, str]] = asyncio.Queue()
    names_ready = asyncio.Event()
    names_refreshed = asyncio.Event()
    sent = 0

    async def watch(
        self: HikvisionClient, **kwargs: Any
    ) -> AsyncGenerator[CameraEvent]:
        while True:
            event = await events.get()
            if isinstance(event, HikvisionError):
                kwargs["on_failure"](event)
            else:
                yield event

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        nonlocal sent
        operation = url.rsplit("/", 1)[-1]
        if operation == "getMe":
            result = {"id": 999, "is_bot": True, "first_name": "Test"}
        else:
            data = request_data.parameters
            if operation == "sendMessage":
                sent += 1
                message_id = sent
            else:
                message_id = data["message_id"]
            calls.put_nowait((operation, message_id, data["text"]))
            result = {
                "message_id": message_id,
                "date": 1,
                "chat": {"id": data["chat_id"], "type": "private"},
                "text": data["text"],
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(HikvisionClient, "watch", watch)

    async def camera_names() -> dict[int, str]:
        if name_source in {"refreshed", "refreshed_only"} and names_ready.is_set():
            names_refreshed.set()
            return {1: "Garage"}
        names_ready.set()
        return {1: "Door"} if name_source == "lookup" else {}

    sleep = asyncio.sleep

    async def delay(seconds: float) -> None:
        await sleep(0 if seconds == 10 else seconds)

    if name_source in {"refreshed", "refreshed_only"}:
        monkeypatch.setattr(asyncio, "sleep", delay)
    monkeypatch.setattr(
        HikvisionClient, "camera_names", AsyncMock(side_effect=camera_names)
    )
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            (123,),
            time_zone=ZoneInfo("UTC"),
            hikvision=HikvisionConfig(
                HikvisionRecorder("recorder.example.invalid", "operator"), "secret"
            ),
        )
    )
    door = translate("hikvision.heading").format(camera="Door")
    garage = translate("hikvision.heading").format(camera="Garage")
    first = translate("hikvision.intrusion").format(time="17:50:22")
    second = translate("hikvision.intrusion").format(time="17:50:27")
    late = translate("hikvision.line_crossing").format(time="17:50:24")
    fresh = translate("hikvision.line_crossing").format(time="17:50:29")

    async with app:
        await app.start()
        try:
            async with asyncio.timeout(2):
                if name_source in {"lookup", "event"}:
                    await names_ready.wait()
                    if reconnect:
                        events.put_nowait(
                            HikvisionError("Recorder event stream closed.")
                        )
                    initial = (
                        door
                        if name_source == "lookup"
                        else translate("hikvision.heading").format(camera="D1")
                    )
                    events.put_nowait(_event(1, 0, EventKind.INTRUSION))
                    assert await calls.get() == (
                        "sendMessage",
                        1,
                        f"{initial}\n{first}",
                    )
                    events.put_nowait(
                        CameraEvent(
                            1,
                            _START + timedelta(seconds=12),
                            EventKind.INTRUSION,
                            "Door",
                        )
                    )
                    confirmation = translate("hikvision.intrusion").format(
                        time="17:50:34"
                    )
                    expected = {
                        (
                            "sendMessage",
                            2,
                            f"{door}\n{confirmation}",
                        )
                    }
                    if name_source == "event":
                        expected.add(("editMessageText", 1, f"{door}\n{first}"))
                    assert {await calls.get() for _ in expected} == expected
                    if name_source == "event":
                        events.put_nowait(
                            CameraEvent(
                                1,
                                _START + timedelta(seconds=2),
                                EventKind.LINE_CROSSING,
                                "Door",
                            )
                        )
                        assert await calls.get() == (
                            "editMessageText",
                            1,
                            f"{door}\n{first}\n{late}",
                        )
                    events.put_nowait(_event(1, 11, EventKind.LINE_CROSSING))
                    preceding = translate("hikvision.line_crossing").format(
                        time="17:50:33"
                    )
                    assert await calls.get() == (
                        "sendMessage",
                        3,
                        f"{door}\n{preceding}",
                    )
                    return
                events.put_nowait(CameraEvent(1, _START, EventKind.INTRUSION, "Door"))
                assert await calls.get() == ("sendMessage", 1, f"{door}\n{first}")
                if name_source in {"refreshed", "refreshed_only"}:
                    old_rows = f"{first}\n{late}"
                    if name_source == "refreshed_only":
                        events.put_nowait(_event(1, 4, EventKind.INTRUSION))
                        older = translate("hikvision.intrusion").format(time="17:50:26")
                        assert await calls.get() == (
                            "editMessageText",
                            1,
                            f"{door}\n{first}\n{older}",
                        )
                        old_rows = f"{old_rows}\n{older}"
                    events.put_nowait(HikvisionError("Recorder event stream closed."))
                    events.put_nowait(_event(2, 12, EventKind.INTRUSION))
                    other = translate("hikvision.heading").format(camera="D2")
                    opening = translate("hikvision.intrusion").format(time="17:50:34")
                    assert await calls.get() == (
                        "sendMessage",
                        2,
                        f"{other}\n{opening}",
                    )
                    await names_refreshed.wait()
                    events.put_nowait(
                        CameraEvent(
                            1,
                            _START + timedelta(seconds=12),
                            EventKind.INTRUSION,
                            "Garage" if name_source == "refreshed" else None,
                        )
                    )
                    assert await calls.get() == (
                        "sendMessage",
                        3,
                        f"{garage}\n{opening}",
                    )
                    events.put_nowait(_event(1, 2, EventKind.LINE_CROSSING))
                    assert await calls.get() == (
                        "editMessageText",
                        1,
                        f"{door}\n{old_rows}",
                    )
                    return
                if reconnect and name_source == "renamed" and not no_previous_window:
                    events.put_nowait(HikvisionError("Recorder event stream closed."))
                if no_previous_window:
                    events.put_nowait(
                        CameraEvent(
                            1,
                            _START + timedelta(seconds=15),
                            EventKind.INTRUSION,
                            "Garage",
                        )
                    )
                    new_name = translate("hikvision.intrusion").format(time="17:50:37")
                    assert await calls.get() == (
                        "sendMessage",
                        2,
                        f"{garage}\n{new_name}",
                    )
                    events.put_nowait(_event(1, 11, EventKind.LINE_CROSSING))
                    earlier = translate("hikvision.line_crossing").format(
                        time="17:50:33"
                    )
                    fallback = translate("hikvision.heading").format(camera="D1")
                    assert await calls.get() == (
                        "sendMessage",
                        3,
                        f"{fallback}\n{earlier}",
                    )
                    events.put_nowait(
                        CameraEvent(
                            1,
                            _START + timedelta(seconds=12),
                            EventKind.INTRUSION,
                            "Door",
                        )
                    )
                    confirmed = translate("hikvision.intrusion").format(time="17:50:34")
                    assert await calls.get() == (
                        "editMessageText",
                        3,
                        f"{door}\n{earlier}\n{confirmed}",
                    )
                    events.put_nowait(_event(1, 16, EventKind.LINE_CROSSING))
                    current = translate("hikvision.line_crossing").format(
                        time="17:50:38"
                    )
                    assert await calls.get() == (
                        "editMessageText",
                        2,
                        f"{garage}\n{new_name}\n{current}",
                    )
                    if reconnect:
                        events.put_nowait(
                            HikvisionError("Recorder event stream closed.")
                        )
                        events.put_nowait(
                            CameraEvent(
                                1,
                                _START + timedelta(seconds=30),
                                EventKind.INTRUSION,
                                "Garage",
                            )
                        )
                        resumed = translate("hikvision.intrusion").format(
                            time="17:50:52"
                        )
                        assert await calls.get() == (
                            "sendMessage",
                            4,
                            f"{garage}\n{resumed}",
                        )
                        events.put_nowait(_event(1, 29, EventKind.LINE_CROSSING))
                        buffered = translate("hikvision.line_crossing").format(
                            time="17:50:51"
                        )
                        assert await calls.get() == (
                            "sendMessage",
                            5,
                            f"{garage}\n{buffered}",
                        )
                    return
                events.put_nowait(
                    CameraEvent(
                        1, _START + timedelta(seconds=5), EventKind.INTRUSION, "Garage"
                    )
                )
                assert await calls.get() == ("sendMessage", 2, f"{garage}\n{second}")
                if name_source == "renamed_before_reconnect":
                    events.put_nowait(HikvisionError("Recorder event stream closed."))
                    events.put_nowait(
                        CameraEvent(
                            1,
                            _START + timedelta(seconds=16),
                            EventKind.INTRUSION,
                            "Garage",
                        )
                    )
                    resumed = translate("hikvision.intrusion").format(time="17:50:38")
                    assert await calls.get() == (
                        "sendMessage",
                        3,
                        f"{garage}\n{resumed}",
                    )
                events.put_nowait(_event(1, 2, EventKind.LINE_CROSSING))
                assert await calls.get() == (
                    "editMessageText",
                    1,
                    f"{door}\n{first}\n{late}",
                )
                events.put_nowait(_event(1, 7, EventKind.LINE_CROSSING))
                assert await calls.get() == (
                    "editMessageText",
                    2,
                    f"{garage}\n{second}\n{fresh}",
                )
        finally:
            await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    ["recovers", "exhausted", "terminal", "oversized", "shutdown", "cleanup failed"],
)
async def test_archive_retries_once_after_a_new_window_opens(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
) -> None:
    events: asyncio.Queue[CameraEvent] = asyncio.Queue()
    calls: asyncio.Queue[tuple[str, int, int]] = asyncio.Queue()
    attempts: Counter[datetime] = Counter()
    sends: Counter[int] = Counter()
    waiting = asyncio.Event()
    resume = asyncio.Event()
    second_attempt = asyncio.Event()
    cleanup_failed = asyncio.Event()
    later = _START + timedelta(seconds=14)
    retry_expected = outcome not in {"terminal", "oversized", "cleanup failed"}
    observed = 0.0
    first_failure = (
        ArchiveFailure(
            "search",
            "recordings do not cover target times",
            timings=ArchiveTimings(archive_wait_seconds=4.0),
        )
        if outcome == "recovers"
        else _ARCHIVE_UNAVAILABLE
    )
    caplog.set_level("INFO", logger="home_notify_bot")

    async def watch(
        self: HikvisionClient, **kwargs: Any
    ) -> AsyncGenerator[CameraEvent]:
        while True:
            yield await events.get()

    async def collage(
        self: HikvisionArchive,
        opened_at: datetime,
        *,
        track_id: int,
        previous_failure: ArchiveFailure | None = None,
    ) -> ArchiveCollage | ArchiveFailure:
        nonlocal observed
        attempts[opened_at] += 1
        if attempts[opened_at] == 1:
            assert previous_failure is None
        if opened_at == _START:
            if outcome == "terminal":
                return ArchiveFailure(
                    "prepare", "Ambiguous recorder time", retryable=False
                )
            if outcome == "oversized":
                return ArchiveFailure(
                    "download", "recording exceeds 96 MiB", retryable=False
                )
            if attempts[opened_at] == 1:
                if outcome == "cleanup failed":
                    try:
                        await asyncio.Future[None]()
                    except asyncio.CancelledError:
                        # Simulate an archive cleanup error masking cancellation.
                        cleanup_failed.set()
                        return ArchiveFailure("decode", "local I/O error")
                if outcome == "recovers":
                    observed += 4
                return first_failure
            assert previous_failure is first_failure
            second_attempt.set()
            if outcome == "exhausted":
                return _ARCHIVE_UNAVAILABLE
            observed += 9
        return ArchiveCollage(
            b"\xff\xd8fictional-jpeg\xff\xd9",
            tuple(opened_at + timedelta(seconds=offset) for offset in (-1, 1, 6)),
            timings=(
                ArchiveTimings(
                    queue_seconds=1.0,
                    archive_wait_seconds=2.0,
                    download_seconds=1.0,
                    ffmpeg_seconds=5.0,
                )
                if opened_at == _START
                else ArchiveTimings()
            ),
        )

    sleep = asyncio.sleep

    async def delay(seconds: float) -> None:
        nonlocal observed
        if seconds == 30:
            assert not waiting.is_set()
            waiting.set()
            if outcome != "cleanup failed":
                await resume.wait()
                if outcome == "recovers":
                    observed += 30
        else:
            await sleep(seconds)

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        nonlocal observed
        operation = url.rsplit("/", 1)[-1]
        if operation == "getMe":
            result = {"id": 999, "is_bot": True, "first_name": "Test"}
        else:
            params = request_data.parameters
            chat_id = int(params["chat_id"])
            if operation == "sendMessage":
                sends[chat_id] += 1
                message_id = sends[chat_id]
            else:
                message_id = params["message_id"]
                if (
                    outcome == "recovers"
                    and operation == "editMessageMedia"
                    and message_id == 1
                ):
                    observed += 2
            calls.put_nowait((operation, chat_id, message_id))
            result = {
                "message_id": message_id,
                "date": 1,
                "chat": {"id": chat_id, "type": "private"},
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(asyncio, "sleep", delay)
    monkeypatch.setattr("app.bot.hikvision_monitor.monotonic", lambda: observed)
    monkeypatch.setattr(HikvisionClient, "watch", watch)
    monkeypatch.setattr(
        HikvisionClient, "camera_names", AsyncMock(return_value={3: _HALL})
    )
    monkeypatch.setattr(HikvisionArchive, "collage", collage)
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    app = build_application(
        Config(
            "123456:FICTIONAL_TOKEN",
            _RECIPIENTS,
            hikvision=HikvisionConfig(
                HikvisionRecorder("recorder.example.invalid", "operator"),
                "fictional-secret",
            ),
        )
    )

    async with app:
        await app.start()
        try:
            async with asyncio.timeout(2):
                events.put_nowait(CameraEvent(3, _START, EventKind.INTRUSION, _HALL))
                assert {await calls.get() for _ in _RECIPIENTS} == {
                    ("sendMessage", chat_id, 1) for chat_id in _RECIPIENTS
                }
                if retry_expected:
                    await waiting.wait()
                events.put_nowait(_event(3, 2, EventKind.LINE_CROSSING))
                assert {await calls.get() for _ in _RECIPIENTS} == {
                    ("editMessageText", chat_id, 1) for chat_id in _RECIPIENTS
                }
                events.put_nowait(CameraEvent(3, later, EventKind.INTRUSION, _HALL))
                assert {await calls.get() for _ in range(4)} == {
                    (operation, chat_id, 2)
                    for operation in ("sendMessage", "editMessageMedia")
                    for chat_id in _RECIPIENTS
                }
                if outcome in {"recovers", "exhausted"}:
                    resume.set()
                    await second_attempt.wait()
                if outcome == "recovers":
                    assert {await calls.get() for _ in _RECIPIENTS} == {
                        ("editMessageMedia", chat_id, 1) for chat_id in _RECIPIENTS
                    }
        finally:
            await app.stop()

    resume.set()
    await sleep(0)
    assert attempts == {
        _START: 2 if outcome in {"recovers", "exhausted"} else 1,
        later: 1,
    }
    assert waiting.is_set() == retry_expected
    assert cleanup_failed.is_set() == (outcome == "cleanup failed")
    assert calls.empty()
    warnings = [
        message for message in caplog.messages if "collage unavailable" in message
    ]
    expected_warnings = {
        "exhausted": [
            (
                "Hikvision collage unavailable (channel=D3, event=2026-11-22T17:50:22+00:00, "
                "stage=search, reason=recordings do not cover target times, attempts=2)."
            )
        ],
        "terminal": [
            (
                "Hikvision collage unavailable (channel=D3, event=2026-11-22T17:50:22+00:00, "
                "stage=prepare, reason=Ambiguous recorder time, attempts=1)."
            )
        ],
        "oversized": [
            (
                "Hikvision collage unavailable (channel=D3, event=2026-11-22T17:50:22+00:00, "
                "stage=download, reason=recording exceeds 96 MiB, attempts=1)."
            )
        ],
    }
    assert warnings == expected_warnings.get(outcome, [])
    slow_collages = [
        message
        for message in caplog.messages
        if message.startswith("Hikvision collage attached after delay")
    ]
    assert slow_collages == (
        [
            (
                "Hikvision collage attached after delay "
                "(channel=D3, event=2026-11-22T17:50:22+00:00, total_seconds=45.000, "
                "before_archive_seconds=0.000, archive_seconds=43.000, queue_seconds=1.000, "
                "archive_wait_seconds=6.000, download_seconds=1.000, ffmpeg_seconds=5.000, "
                "retry_wait_seconds=30.000, archive_attempts=2, delivery_wait_seconds=0.000, "
                "telegram_seconds=2.000)."
            )
        ]
        if outcome == "recovers"
        else []
    )


@pytest.mark.asyncio
async def test_yasno_deye_and_three_cameras_deliver_concurrently(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    events: asyncio.Queue[CameraEvent] = asyncio.Queue()
    initial_calls: asyncio.Queue[tuple[int, str]] = asyncio.Queue()
    retry_started = asyncio.Event()
    release_retry = asyncio.Event()
    allow_sources = asyncio.Event()
    next_deye_sample = asyncio.Semaphore(0)
    deye_sampled: asyncio.Queue[None] = asyncio.Queue()
    elapsed = 0.0
    available = True
    attempts: Counter[tuple[int, str]] = Counter()
    cameras = {1: "Door", 2: _SECOND_CAMERA, 3: _HALL}
    camera_heads = {
        translate("hikvision.heading").format(camera=name) for name in cameras.values()
    }
    hall_heading = translate("hikvision.heading").format(camera=_HALL)
    fake_now = datetime(2026, 11, 22, 12, tzinfo=UTC)

    async def watch(
        self: HikvisionClient, **kwargs: Any
    ) -> AsyncGenerator[CameraEvent]:
        while True:
            yield await events.get()

    async def fetch(
        self: YasnoClient, address: Address, *, now: datetime, source_zone: ZoneInfo
    ) -> Snapshot:
        await allow_sources.wait()
        day = now.astimezone(source_zone).date()
        return Snapshot(
            "4.2",
            now,
            now,
            DaySchedule(day, ScheduleStatus.EMERGENCY, ()),
            DaySchedule(day + timedelta(days=1), ScheduleStatus.WAITING, ()),
            (),
        )

    async def read(self: DeyeClient) -> Reading:
        registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190), 0)
        registers[79], registers[194] = (5000, 1) if available else (0, 0)
        return decode_reading(
            registers, observed_at=fake_now + timedelta(seconds=elapsed)
        )

    async def sleep(seconds: float) -> None:
        deye_sampled.put_nowait(None)
        await next_deye_sample.acquire()

    class ControlledInverter(InverterMonitor):
        def __init__(self, config: DeyeConfig, **kwargs: Any) -> None:
            super().__init__(
                config,
                clock=lambda: fake_now + timedelta(seconds=elapsed),
                monotonic=lambda: elapsed,
                sleep=sleep,
                **kwargs,
            )

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        operation = url.rsplit("/", 1)[-1]
        if operation == "getMe":
            result = {"id": 999, "is_bot": True, "first_name": "Test"}
        else:
            assert operation == "sendMessage"
            params = request_data.parameters
            chat_id = int(params["chat_id"])
            text = params["text"]
            heading = text.partition("\n")[0]
            key = chat_id, heading
            attempts[key] += 1
            if attempts[key] == 1:
                initial_calls.put_nowait(key)
            if key == (_RECIPIENTS[0], hall_heading):
                if attempts[key] == 1:
                    return (
                        429,
                        b'{"ok":false,"error_code":429,"description":"Too Many Requests","parameters":{"retry_after":1}}',
                    )
                retry_started.set()
                await release_retry.wait()
            result = {
                "message_id": len(attempts),
                "date": 1,
                "chat": {"id": chat_id, "type": "private"},
                "text": text,
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(HikvisionClient, "watch", watch)
    monkeypatch.setattr(
        HikvisionClient, "camera_names", AsyncMock(return_value=cameras)
    )
    monkeypatch.setattr(YasnoClient, "fetch", fetch)
    monkeypatch.setattr(DeyeClient, "read", read)
    monkeypatch.setattr("app.bot.application.InverterMonitor", ControlledInverter)
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    config = Config(
        "123456:FICTIONAL_TOKEN",
        _RECIPIENTS,
        "Fictional Street",
        "7",
        tmp_path / "history.sqlite",
        deye=DeyeConfig("inverter.example.invalid"),
        time_zone=ZoneInfo("UTC"),
        hikvision=HikvisionConfig(
            HikvisionRecorder("recorder.example.invalid", "operator"),
            "fictional-secret",
        ),
    )
    app = build_application(config)
    async with app:
        await app.start()
        try:
            async with asyncio.timeout(5):
                for index in range(3):
                    await deye_sampled.get()
                    if index == 1:
                        available = False
                    if index < 2:
                        elapsed += 30
                        next_deye_sample.release()
                allow_sources.set()
                elapsed += 30
                next_deye_sample.release()
                for channel, name in cameras.items():
                    events.put_nowait(
                        CameraEvent(channel, _START, EventKind.INTRUSION, name)
                    )
                initial = [await initial_calls.get() for _ in range(10)]
                await retry_started.wait()
                release_retry.set()
        finally:
            await app.stop()

    assert len(set(initial)) == 10
    for recipient in _RECIPIENTS:
        headings = {heading for chat_id, heading in initial if chat_id == recipient}
        assert camera_heads <= headings
        assert len(headings - camera_heads) == 2
    assert attempts[_RECIPIENTS[0], hall_heading] == 2
    assert all(
        count == 1
        for key, count in attempts.items()
        if key != (_RECIPIENTS[0], hall_heading)
    )


@pytest.mark.asyncio
async def test_camera_name_returning_during_shutdown_cannot_start_an_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initial = asyncio.Event()
    names_allowed = asyncio.Event()
    names_returned = asyncio.Event()
    closing = asyncio.Event()
    close_allowed = asyncio.Event()
    calls: list[str] = []

    async def camera_names(self: HikvisionClient) -> dict[int, str]:
        await names_allowed.wait()
        names_returned.set()
        return {3: _HALL}

    async def watch(
        self: HikvisionClient, **kwargs: Any
    ) -> AsyncGenerator[CameraEvent]:
        try:
            yield _event(3, 0, EventKind.INTRUSION)
            await asyncio.Event().wait()
        finally:
            closing.set()
            await close_allowed.wait()

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        operation = url.rsplit("/", 1)[-1]
        if operation == "getMe":
            result = {"id": 999, "is_bot": True, "first_name": "Test"}
        else:
            calls.append(operation)
            params = request_data.parameters
            result = {
                "message_id": 1,
                "date": 1,
                "chat": {"id": params["chat_id"], "type": "private"},
                "text": params["text"],
            }
            initial.set()
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(HikvisionClient, "watch", watch)
    monkeypatch.setattr(HikvisionClient, "camera_names", camera_names)
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    config = Config(
        "123456:FICTIONAL_TOKEN",
        (123,),
        hikvision=HikvisionConfig(
            HikvisionRecorder("recorder.example.invalid", "operator"),
            "fictional-secret",
        ),
    )
    app = build_application(config)
    async with app:
        await app.start()
        stopping = None
        try:
            async with asyncio.timeout(2):
                await initial.wait()
                stopping = asyncio.create_task(app.stop())
                await closing.wait()
                names_allowed.set()
                await names_returned.wait()
                await asyncio.sleep(0)
        finally:
            close_allowed.set()
            if stopping is not None:
                await stopping
            else:
                await app.stop()
    assert calls == ["sendMessage"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "when",
    [
        "before_follow_up",
        "after_next_window",
        "unavailable",
        "recipient_rejection",
        "uncertain_media",
        "uncertain_text",
        "rate_limited",
        "media_retry_after_backoff",
        "late_name",
        "name_in_new_window",
        "name_changes",
        "name_changes_during_archive",
        "name_changes_after_archive",
        "late_name_in_older_window",
        "late_name_after_collage",
        "historical_name_keeps_current_name",
        "expired_historical_name_keeps_current_name",
        "first_name_on_late_event",
        "partial_names",
        "frame_timeout_after_delayed_send",
    ],
)
async def test_archive_photo_updates_only_its_own_message_through_application(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, when: str
) -> None:
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    events: asyncio.Queue[CameraEvent] = asyncio.Queue()
    calls: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
    allow_frame = asyncio.Event()
    allow_first_send = asyncio.Event()
    retry_names = asyncio.Event()
    downloads: list[tuple[datetime, int]] = []
    sends: Counter[int] = Counter()
    media_attempts = 0
    text_attempts = 0
    observed = 0.0
    names_read = asyncio.Event()

    async def watch(
        self: HikvisionClient, **kwargs: Any
    ) -> AsyncGenerator[CameraEvent]:
        while True:
            yield await events.get()

    async def collage(
        self: HikvisionArchive, opened_at: datetime, *, track_id: int
    ) -> ArchiveCollage | ArchiveFailure:
        downloads.append((opened_at, track_id))
        if opened_at == _START:
            await allow_frame.wait()
            if when != "unavailable":
                return ArchiveCollage(
                    b"\xff\xd8fictional-jpeg\xff\xd9",
                    tuple(
                        opened_at + timedelta(seconds=offset) for offset in (-1, 1, 6)
                    ),
                )
        return _ARCHIVE_UNAVAILABLE

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        nonlocal media_attempts, observed, text_attempts
        operation = url.rsplit("/", 1)[-1]
        if operation == "getMe":
            result = {"id": 999, "is_bot": True, "first_name": "Test"}
        else:
            params = dict(request_data.parameters)
            chat_id = int(params["chat_id"])
            if operation == "sendMessage":
                sends[chat_id] += 1
                message_id = sends[chat_id]
            else:
                message_id = params["message_id"]
            calls.put_nowait((operation, params))
            if (
                when == "frame_timeout_after_delayed_send"
                and operation == "sendMessage"
                and chat_id == _RECIPIENTS[0]
                and message_id == 1
            ):
                await allow_first_send.wait()
            if chat_id == _RECIPIENTS[0] and operation == "editMessageMedia":
                media_attempts += 1
                if when == "frame_timeout_after_delayed_send":
                    raise TimedOut
                if when == "uncertain_media":
                    if media_attempts == 1:
                        observed += 6
                        raise TimedOut
                    if media_attempts == 3:
                        observed += 6
                if when == "rate_limited" and media_attempts == 1:
                    return (
                        429,
                        b'{"ok":false,"error_code":429,"description":"Too Many Requests","parameters":{"retry_after":31}}',
                    )
                if when == "media_retry_after_backoff":
                    observed += 1
                    if media_attempts == 1:
                        return (
                            429,
                            b'{"ok":false,"error_code":429,"description":"Too Many Requests","parameters":{"retry_after":8}}',
                        )
                if when in {"recipient_rejection", "uncertain_text"} or (
                    when == "uncertain_media" and media_attempts == 2
                ):
                    return (
                        400,
                        b'{"ok":false,"error_code":400,"description":"Bad Request: fictional photo rejection"}',
                    )
            if chat_id == _RECIPIENTS[0] and operation == "editMessageText":
                text_attempts += 1
                if when == "uncertain_media":
                    observed += 9
                if when == "uncertain_text" and text_attempts == 1:
                    raise TimedOut
            result = {
                "message_id": message_id,
                "date": 1,
                "chat": {"id": chat_id, "type": "private"},
                "text": params.get("text"),
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    async def receive(
        operation: str, message_id: int | None = None
    ) -> list[dict[str, Any]]:
        received = [await calls.get() for _ in _RECIPIENTS]
        assert {op for op, _ in received} == {operation}
        params = [data for _, data in received]
        assert {data["chat_id"] for data in params} == set(_RECIPIENTS)
        if message_id is not None:
            assert {data["message_id"] for data in params} == {message_id}
        return params

    monkeypatch.setattr(HikvisionClient, "watch", watch)
    if when in {"uncertain_media", "media_retry_after_backoff"}:
        caplog.set_level("INFO", logger="home_notify_bot")
        monkeypatch.setattr("app.bot.hikvision_monitor.monotonic", lambda: observed)
    if when == "media_retry_after_backoff":
        sleep = asyncio.sleep

        async def retry_delay(seconds: float) -> None:
            nonlocal observed
            if seconds == 8:
                observed += seconds
                await sleep(0)
            else:
                await sleep(seconds)

        monkeypatch.setattr(asyncio, "sleep", retry_delay)
    if when == "partial_names":
        sleep = asyncio.sleep

        async def wait_for_retry(seconds: float) -> None:
            if seconds == 10:
                await retry_names.wait()
            else:
                await sleep(seconds)

        monkeypatch.setattr(asyncio, "sleep", wait_for_retry)
        names = AsyncMock(
            side_effect=[{2: _SECOND_CAMERA}, {3: _HALL, 2: _SECOND_CAMERA}]
        )
    elif when == "late_name":
        names = AsyncMock(side_effect=HikvisionError("Camera names unavailable."))
    elif when == "name_in_new_window":
        names = AsyncMock(return_value={2: _SECOND_CAMERA})
        monkeypatch.setattr("app.bot.hikvision_monitor.monotonic", lambda: observed)
    elif when == "first_name_on_late_event":
        names = AsyncMock(return_value={})
    elif when in {
        "name_changes",
        "late_name_in_older_window",
        "late_name_after_collage",
        "historical_name_keeps_current_name",
        "expired_historical_name_keeps_current_name",
    }:

        async def listed_names() -> dict[int, str]:
            names_read.set()
            return {3: _SECOND_CAMERA}

        names = AsyncMock(side_effect=listed_names)
        if when == "expired_historical_name_keeps_current_name":
            monkeypatch.setattr("app.bot.hikvision_monitor.monotonic", lambda: observed)
    else:
        names = AsyncMock(return_value={3: _HALL, 2: _SECOND_CAMERA})
    monkeypatch.setattr(HikvisionClient, "camera_names", names)
    monkeypatch.setattr(HikvisionArchive, "collage", collage)
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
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
    heading = translate("hikvision.heading").format(camera=_HALL)
    other_heading = translate("hikvision.heading").format(camera=_SECOND_CAMERA)
    intrusion = translate("hikvision.intrusion").format(time="17:50:22")
    crossing = translate("hikvision.line_crossing").format(time="17:50:24")
    stamp = translate("hikvision.frames").format(times="17:50:21 · 17:50:23 · 17:50:28")
    async with app:
        await app.start()
        try:
            async with asyncio.timeout(2):
                needs_name = when in {
                    "late_name",
                    "name_in_new_window",
                    "first_name_on_late_event",
                    "partial_names",
                }
                from_list = when in {
                    "late_name_in_older_window",
                    "late_name_after_collage",
                    "historical_name_keeps_current_name",
                    "expired_historical_name_keeps_current_name",
                }
                if from_list:
                    await names_read.wait()
                if when == "name_in_new_window":
                    events.put_nowait(_event(3, -10, EventKind.INTRUSION))
                    await receive("sendMessage")
                    observed = 301.0
                first_name = (
                    _SECOND_CAMERA
                    if when
                    in {
                        "name_changes",
                        "late_name_in_older_window",
                        "late_name_after_collage",
                        "historical_name_keeps_current_name",
                        "expired_historical_name_keeps_current_name",
                    }
                    else _HALL
                )
                events.put_nowait(
                    CameraEvent(
                        3,
                        _START,
                        EventKind.INTRUSION,
                        None if needs_name or from_list else first_name,
                    )
                )
                initial = await receive("sendMessage")
                initial_heading = (
                    translate("hikvision.heading").format(camera="D3")
                    if needs_name
                    else translate("hikvision.heading").format(camera=first_name)
                )
                assert {message["text"] for message in initial} == {
                    f"{initial_heading}\n{intrusion}"
                }
                if when == "first_name_on_late_event":
                    events.put_nowait(_event(3, 10, EventKind.INTRUSION))
                    await receive("sendMessage")
                    events.put_nowait(
                        CameraEvent(
                            3,
                            _START + timedelta(seconds=2),
                            EventKind.LINE_CROSSING,
                            _SECOND_CAMERA,
                        )
                    )
                    name_updates = [
                        await calls.get() for _ in range(2 * len(_RECIPIENTS))
                    ]
                    assert {
                        (operation, data["chat_id"], data["message_id"])
                        for operation, data in name_updates
                    } == {
                        ("editMessageText", chat_id, message_id)
                        for chat_id in _RECIPIENTS
                        for message_id in (1, 2)
                    }
                    assert all(
                        data["text"].startswith(other_heading)
                        for _, data in name_updates
                    )
                    events.put_nowait(_event(3, 20, EventKind.INTRUSION))
                    assert all(
                        data["text"].startswith(other_heading)
                        for data in await receive("sendMessage")
                    )
                    return
                if when in {
                    "historical_name_keeps_current_name",
                    "expired_historical_name_keeps_current_name",
                }:
                    events.put_nowait(_event(3, 10, EventKind.INTRUSION))
                    await receive("sendMessage")
                    expired = when == "expired_historical_name_keeps_current_name"
                    if expired:
                        observed = 301.0
                    events.put_nowait(
                        CameraEvent(
                            3,
                            _START + timedelta(seconds=2),
                            EventKind.LINE_CROSSING,
                            "First floor",
                        )
                    )
                    renamed = await (
                        receive("sendMessage")
                        if expired
                        else receive("editMessageText", 1)
                    )
                    historical_heading = translate("hikvision.heading").format(
                        camera="First floor"
                    )
                    assert {message["text"] for message in renamed} == {
                        f"{historical_heading}\n{crossing}"
                        if expired
                        else f"{historical_heading}\n{intrusion}\n{crossing}"
                    }
                    events.put_nowait(_event(3, 20, EventKind.INTRUSION))
                    newer = await receive("sendMessage")
                    assert all(
                        message["text"].startswith(other_heading) for message in newer
                    )
                    return
                if when in {
                    "name_changes",
                    "late_name_in_older_window",
                    "late_name_after_collage",
                }:
                    after_collage = when == "late_name_after_collage"
                    if after_collage:
                        allow_frame.set()
                        photos = await receive("editMessageMedia", 1)
                        assert {data["media"]["caption"] for data in photos} == {
                            f"{initial_heading}\n{intrusion}\n{stamp}"
                        }
                    later = _START + timedelta(seconds=10)
                    events.put_nowait(CameraEvent(3, later, EventKind.INTRUSION, _HALL))
                    newer = await receive("sendMessage")
                    assert all(message["text"].startswith(heading) for message in newer)
                    await asyncio.sleep(0)
                    assert downloads == [(_START, 301), (later, 301)]
                    if when != "name_changes":
                        historical_name = "First floor"
                        events.put_nowait(
                            CameraEvent(
                                3,
                                _START + timedelta(seconds=2),
                                EventKind.LINE_CROSSING,
                                historical_name,
                            )
                        )
                        operation, field = (
                            ("editMessageCaption", "caption")
                            if after_collage
                            else ("editMessageText", "text")
                        )
                        renamed = await receive(operation, 1)
                        historical_heading = translate("hikvision.heading").format(
                            camera=historical_name
                        )
                        expected = f"{historical_heading}\n{intrusion}\n{crossing}"
                        if after_collage:
                            expected += f"\n{stamp}"
                        assert {message[field] for message in renamed} == {expected}
                        assert calls.empty()
                    return
                if when == "name_changes_during_archive":
                    events.put_nowait(
                        CameraEvent(
                            3,
                            _START + timedelta(seconds=2),
                            EventKind.LINE_CROSSING,
                            _SECOND_CAMERA,
                        )
                    )
                    separate = await receive("sendMessage")
                    assert {message["text"] for message in separate} == {
                        f"{other_heading}\n{crossing}"
                    }
                    follow_time = _START + timedelta(seconds=3)
                    events.put_nowait(
                        CameraEvent(3, follow_time, EventKind.LINE_CROSSING, _HALL)
                    )
                    hall_updates = await receive("editMessageText", 1)
                    followup = translate("hikvision.line_crossing").format(
                        time="17:50:25"
                    )
                    assert {data["text"] for data in hall_updates} == {
                        f"{heading}\n{intrusion}\n{followup}"
                    }
                    allow_frame.set()
                    collages = await receive("editMessageMedia", 1)
                    assert {data["media"]["caption"] for data in collages} == {
                        f"{heading}\n{intrusion}\n{followup}\n{stamp}"
                    }
                    assert calls.empty()
                    return
                if when == "name_changes_after_archive":
                    allow_frame.set()
                    await receive("editMessageMedia", 1)
                    events.put_nowait(
                        CameraEvent(
                            3,
                            _START + timedelta(seconds=2),
                            EventKind.LINE_CROSSING,
                            _SECOND_CAMERA,
                        )
                    )
                    separate = await receive("sendMessage")
                    assert {message["text"] for message in separate} == {
                        f"{other_heading}\n{crossing}"
                    }
                    assert calls.empty()
                    return
                if when == "name_in_new_window":
                    for seconds in range(10, 90, 10):
                        events.put_nowait(_event(3, seconds, EventKind.INTRUSION))
                        await receive("sendMessage")
                    events.put_nowait(_event(3, 9, EventKind.LINE_CROSSING))
                    late_updates = await receive("editMessageText", 2)
                    late_crossing = translate("hikvision.line_crossing").format(
                        time="17:50:31"
                    )
                    assert {message["text"] for message in late_updates} == {
                        f"{initial_heading}\n{intrusion}\n{late_crossing}"
                    }
                    later = _START + timedelta(seconds=90)
                    allow_frame.set()
                    events.put_nowait(CameraEvent(3, later, EventKind.INTRUSION, _HALL))
                    edited: set[int] = set()
                    while edited != set(_RECIPIENTS):
                        operation, data = await calls.get()
                        if operation.startswith("edit"):
                            assert data["message_id"] != 1  # The oldest alert expired.
                        if operation == "editMessageMedia":
                            assert data["message_id"] == 2
                            assert (
                                data["media"]["caption"]
                                == f"{heading}\n{intrusion}\n{late_crossing}\n{stamp}"
                            )
                            edited.add(data["chat_id"])
                    assert downloads == [
                        (_START + timedelta(seconds=seconds), 301)
                        for seconds in range(-10, 100, 10)
                    ]
                    return
                if when == "partial_names":
                    retry_names.set()
                    renamed = await receive("editMessageText", 1)
                    assert {message["text"] for message in renamed} == {
                        f"{heading}\n{intrusion}"
                    }
                    assert names.await_count == 2

                if when == "frame_timeout_after_delayed_send":
                    events.put_nowait(_event(3, 2, EventKind.LINE_CROSSING))
                    allow_frame.set()
                    # The other chat has its message ID and attaches the complete caption.
                    while True:
                        operation, data = await calls.get()
                        assert (data["chat_id"], data["message_id"]) == (
                            _RECIPIENTS[1],
                            1,
                        )
                        if operation == "editMessageMedia":
                            assert (
                                data["media"]["caption"]
                                == f"{heading}\n{intrusion}\n{crossing}\n{stamp}"
                            )
                            break
                        assert operation == "editMessageText"
                    allow_first_send.set()
                    operation, data = await calls.get()
                    assert (operation, data["chat_id"], data["message_id"]) == (
                        "editMessageMedia",
                        _RECIPIENTS[0],
                        1,
                    )
                    operation, data = await calls.get()
                    assert (operation, data["chat_id"], data["message_id"]) == (
                        "editMessageText",
                        _RECIPIENTS[0],
                        1,
                    )
                    assert data["text"] == f"{heading}\n{intrusion}\n{crossing}"
                    assert sends == {123: 1, 456: 1}
                    assert any(
                        "Hikvision photo edit (channel=D3, event=2026-11-22T17:50:22+00:00)"
                        in message
                        and "outcome=unconfirmed, reason=request timeout" in message
                        for message in caplog.messages
                    )
                    return

                if when == "media_retry_after_backoff":
                    observed = 20
                    allow_frame.set()
                    requests = [await calls.get() for _ in range(3)]
                    assert all(
                        operation == "editMessageMedia" and data["message_id"] == 1
                        for operation, data in requests
                    )
                    assert Counter(data["chat_id"] for _, data in requests) == {
                        _RECIPIENTS[0]: 2,
                        _RECIPIENTS[1]: 1,
                    }
                    slow = [
                        message
                        for message in caplog.messages
                        if message.startswith("Hikvision collage attached after delay")
                    ]
                    assert len(slow) == 1
                    assert (
                        "delivery_wait_seconds=8.000, telegram_seconds=2.000" in slow[0]
                    )
                    return

                if when in {
                    "before_follow_up",
                    "recipient_rejection",
                    "uncertain_media",
                    "rate_limited",
                }:
                    allow_frame.set()
                    photo = await receive("editMessageMedia", 1)
                    assert {message["media"]["caption"] for message in photo} == {
                        f"{heading}\n{intrusion}\n{stamp}"
                    }

                events.put_nowait(
                    CameraEvent(
                        3, _START + timedelta(seconds=2), EventKind.LINE_CROSSING, _HALL
                    )
                )
                if when == "before_follow_up":
                    edits = await receive("editMessageCaption", 1)
                    assert {message["caption"] for message in edits} == {
                        f"{heading}\n{intrusion}\n{crossing}\n{stamp}"
                    }
                elif when == "recipient_rejection":
                    edits_by_chat = {}
                    for _ in _RECIPIENTS:
                        operation, data = await calls.get()
                        assert data["message_id"] == 1
                        edits_by_chat[data["chat_id"]] = (
                            operation,
                            data.get("text") or data.get("caption"),
                        )
                    assert edits_by_chat == {
                        _RECIPIENTS[0]: (
                            "editMessageText",
                            f"{heading}\n{intrusion}\n{crossing}",
                        ),
                        _RECIPIENTS[1]: (
                            "editMessageCaption",
                            f"{heading}\n{intrusion}\n{crossing}\n{stamp}",
                        ),
                    }
                elif when in {"uncertain_media", "rate_limited"}:
                    retry_edits = {}
                    for _ in range(3 if when == "uncertain_media" else 2):
                        operation, data = await calls.get()
                        assert data["message_id"] == 1
                        retry_edits[data["chat_id"], operation] = data
                    assert (
                        retry_edits[_RECIPIENTS[1], "editMessageCaption"]["caption"]
                        == f"{heading}\n{intrusion}\n{crossing}\n{stamp}"
                    )
                    assert (
                        retry_edits[_RECIPIENTS[0], "editMessageMedia"]["media"][
                            "caption"
                        ]
                        == f"{heading}\n{intrusion}\n{crossing}\n{stamp}"
                    )
                    if when == "uncertain_media":
                        assert (
                            retry_edits[_RECIPIENTS[0], "editMessageText"]["text"]
                            == f"{heading}\n{intrusion}\n{crossing}"
                        )
                        observed += 9
                        events.put_nowait(_event(3, 4, EventKind.LINE_CROSSING))
                        assert {
                            (operation, data["chat_id"], data["message_id"])
                            for operation, data in (
                                await calls.get(),
                                await calls.get(),
                            )
                        } == {
                            ("editMessageMedia", _RECIPIENTS[0], 1),
                            ("editMessageCaption", _RECIPIENTS[1], 1),
                        }
                        slow_records = [
                            record
                            for record in caplog.records
                            if record.message.startswith(
                                "Hikvision collage attached after delay"
                            )
                        ]
                        assert len(slow_records) == 1
                        assert slow_records[0].levelname == "INFO"
                        assert "total_seconds=30.000" in slow_records[0].message
                        assert (
                            "delivery_wait_seconds=18.000, telegram_seconds=12.000"
                            in slow_records[0].message
                        )
                else:
                    edits = await receive("editMessageText", 1)
                    assert {message["text"] for message in edits} == {
                        f"{heading}\n{intrusion}\n{crossing}"
                    }

                events.put_nowait(
                    CameraEvent(
                        2,
                        _START + timedelta(seconds=3),
                        EventKind.INTRUSION,
                        _SECOND_CAMERA,
                    )
                )
                other = await receive("sendMessage")
                assert all(
                    message["text"].startswith(other_heading) for message in other
                )
                events.put_nowait(_event(3, 10, EventKind.LINE_CROSSING))
                newer = await receive("sendMessage")
                assert all(message["text"].startswith(heading) for message in newer)
                if when in {
                    "after_next_window",
                    "late_name",
                    "partial_names",
                    "uncertain_text",
                }:
                    allow_frame.set()
                    if when == "uncertain_text":
                        released = [await calls.get() for _ in range(3)]
                        photo = [
                            data
                            for operation, data in released
                            if operation == "editMessageMedia"
                        ]
                        assert {data["chat_id"] for data in photo} == set(_RECIPIENTS)
                        text_recovery = [
                            data
                            for operation, data in released
                            if operation == "editMessageText"
                        ]
                        assert [
                            (data["chat_id"], data["message_id"], data["text"])
                            for data in text_recovery
                        ] == [
                            (_RECIPIENTS[0], 1, f"{heading}\n{intrusion}\n{crossing}")
                        ]
                    else:
                        photo = await receive("editMessageMedia", 1)
                    assert {message["message_id"] for message in photo} == {1}
                    assert {message["media"]["caption"] for message in photo} == {
                        f"{heading}\n{intrusion}\n{crossing}\n{stamp}"
                    }
                elif when == "unavailable":
                    allow_frame.set()

                assert downloads == [
                    (_START, 301),
                    (_START + timedelta(seconds=3), 201),
                    (_START + timedelta(seconds=10), 301),
                ]
                assert calls.empty()
        finally:
            await app.stop()
    assert sends == {123: 3, 456: 3}
