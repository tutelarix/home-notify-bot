"""
Verify the protected viewer and ngrok lifecycle without an external network.
"""

import asyncio
import csv
import json
import multiprocessing
import os
import sqlite3
from collections.abc import AsyncGenerator, Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any, Self
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import httpx
import pytest
from _fixtures import bot_app as _bot_app  # noqa: F401 - register pytest fixture
from aiohttp import web
from telegram.ext import Application
from telegram.request import HTTPXRequest
from test_handlers import make_update

from app.bot.hikvision_recording import HikvisionRecordings, RecordingStatus
from app.bot.hikvision_viewer import HikvisionViewer
from app.core.config import (
    HIKVISION_RECORDING_LINKS_FILENAME,
    CloudflareTurnConfig,
    Config,
    HikvisionConfig,
    HikvisionRecorder,
)
from app.hikvision.hikvision_archive import (
    ArchiveCollage,
    ArchiveFailure,
    ArchiveVideo,
    ConfirmRecording,
    HikvisionArchive,
    RecordingTimings,
    recording_end_at,
)
from app.hikvision.hikvision_client import (
    CameraSource,
    HikvisionClient,
    HikvisionError,
    RecorderTransport,
)
from app.hikvision.hikvision_live import LiveCamera, LiveStatus
from app.hikvision.hikvision_models import (
    CameraEvent,
    EventKind,
    ObstructionBoundary,
    ObstructionJournal,
    ObstructionRecord,
)
from app.hikvision.hikvision_turn import CloudflareTurn, TurnCredentials
from app.hikvision.hikvision_webrtc import HikvisionWebRTC, WebRTCSession
from app.i18n.messages import translate

_VIEWERS = (
    "hnb.fixture.first.a9317c08@gmail.com",
    "hnb.fixture.second.a9317c08@gmail.com",
)
_ORIGIN = "https://viewer.example.invalid"
_RECORDING_CONFIG = HikvisionRecorder("recorder.example.invalid", "fictional-operator")
_RECORDER_PASSWORD = "fictional-recorder-password"
_TURN_CONFIG = CloudflareTurnConfig("fictional-turn-id", "fictional-turn-secret")
_LIVE_LINK_LIFETIME_SECONDS = 24 * 60 * 60
_FFMPEG = "fictional-ffmpeg"
_SLEEP = asyncio.sleep
_TIMEOUT = asyncio.timeout
_BOT_CONFIG = Config(
    "123456:FICTIONAL_TOKEN",
    (123, 456),
    hikvision=HikvisionConfig(_RECORDING_CONFIG, _RECORDER_PASSWORD, _VIEWERS),
)
_LIVE_BOT_CONFIG = replace(
    _BOT_CONFIG,
    hikvision=HikvisionConfig(
        _RECORDING_CONFIG, _RECORDER_PASSWORD, _VIEWERS, turn=_TURN_CONFIG
    ),
)
_BotApp = tuple[Application[Any, Any, Any, Any, Any, Any], list[dict[str, Any]], object]


def _recording_config(
    directory: Path, *, turn: CloudflareTurnConfig | None = None
) -> Config:
    return replace(
        _BOT_CONFIG,
        hikvision=HikvisionConfig(
            _RECORDING_CONFIG, _RECORDER_PASSWORD, _VIEWERS, directory, turn=turn
        ),
    )


class _Process:
    def __init__(self) -> None:
        self.stdout = asyncio.StreamReader()
        self.returncode: int | None = None

    def exit(self, code: int = 0) -> None:
        self.returncode = code
        self.stdout.feed_eof()

    def kill(self) -> None:
        self.exit(-1)

    async def communicate(self) -> tuple[bytes, None]:
        return await self.stdout.read(), None

    async def wait(self) -> int:
        assert self.returncode is not None
        return self.returncode


class _Agent:
    def __init__(self, tmp_path: Path) -> None:
        self.executable = str(tmp_path / "Native agent" / "ngrok.exe")
        self.config = tmp_path / "Private, agent config" / "ngrok.yml"
        self.started = asyncio.Event()
        self.policy_path: Path
        self.policy: dict[str, Any]
        self.local_origin: str
        self.agent: _Process
        self.agent_dir: Path
        self.ready = True
        self.rejected = False
        self.report_error = False
        self.config_valid = True
        self.launch_failures = 0

    async def spawn(self, executable: str, *args: str, **kwargs: Any) -> _Process:
        assert executable == self.executable
        assert "TELEGRAM_BOT_TOKEN" not in kwargs["env"]
        assert "HIKVISION_PASSWORD" not in kwargs["env"]
        assert "HIKVISION_VIEWER_EMAILS" not in kwargs["env"]
        process = _Process()
        if args == ("config", "check"):
            process.stdout.feed_data(
                f"Valid configuration file at {self.config}\n".encode()
            )
            process.exit(0 if self.config_valid else 1)
        else:
            assert args[0] == "http"
            if self.launch_failures:
                self.launch_failures -= 1
                raise PermissionError("Temporary fixture launch failure.")
            assert "--inspect=false" in args
            config_arg = args[args.index("--config") + 1]
            assert next(csv.reader([config_arg])) == [str(self.config)]
            self.policy_path = Path(args[args.index("--traffic-policy-file") + 1])
            self.policy = json.loads(self.policy_path.read_text(encoding="utf-8"))
            self.agent_dir = self.policy_path.parent
            assert (
                json.loads((self.agent_dir / "agent.json").read_text())["agent"][
                    "web_addr"
                ]
                == "false"
            )
            self.local_origin = args[1]
            assert self.local_origin.startswith("http://127.0.0.1:")
            self.agent = process
            if self.ready:
                self.announce_ready()
            if self.report_error:
                self.emit("startup refused", err=f"ERR_NGROK_334 for {_VIEWERS[0]}.")
            if self.rejected:
                self.agent.exit(1)
            self.started.set()
        return process

    def announce_ready(self) -> None:
        self.emit("started tunnel", url=_ORIGIN)

    def emit(self, message: str, **details: str) -> None:
        self.agent.stdout.feed_data(
            json.dumps({"msg": message, **details}).encode() + b"\n"
        )

    def forwarded_headers(self, identity: str) -> dict[str, str]:
        rules = self.policy["on_http_request"]
        added = rules[2]["actions"][0]["config"]["headers"]
        return {
            name: identity if value.startswith("${") else value
            for name, value in added.items()
        }


@pytest.fixture
def agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ffmpeg_version: list[str]
) -> _Agent:
    instance = _Agent(tmp_path)
    monkeypatch.setattr(
        "shutil.which", lambda name: instance.executable if name == "ngrok" else _FFMPEG
    )
    ffmpeg_spawn = asyncio.create_subprocess_exec

    async def spawn(executable: str, *args: str, **kwargs: Any) -> Any:
        if executable == instance.executable:
            return await instance.spawn(executable, *args, **kwargs)
        return await ffmpeg_spawn(executable, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fictional-secret")
    monkeypatch.setenv("HIKVISION_PASSWORD", _RECORDER_PASSWORD)
    monkeypatch.setenv("HIKVISION_VIEWER_EMAILS", ",".join(_VIEWERS))
    return instance


@pytest.fixture(autouse=True)
def ffmpeg_version(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    version = ["9.0.2-0+test", " V....D libx264              H.264\n"]
    real_spawn = asyncio.create_subprocess_exec

    async def spawn(executable: str, *args: str, **kwargs: Any) -> Any:
        if executable != _FFMPEG:
            return await real_spawn(executable, *args, **kwargs)
        assert "TELEGRAM_BOT_TOKEN" not in kwargs["env"]
        process = _Process()
        if args[-1] == "-version":
            output = f"ffmpeg version {version[0]} Copyright\n"
        else:
            assert args[-1] == "-encoders"
            output = version[1]
        process.stdout.feed_data(output.encode())
        process.exit()
        return process

    monkeypatch.setattr("app.hikvision.hikvision_archive.which", lambda _: _FFMPEG)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return version


async def _wait_for_origin(viewer: HikvisionViewer) -> None:
    async with asyncio.timeout(3):
        while viewer.public_url is None:
            await _SLEEP(0.005)
    assert viewer.public_url == _ORIGIN


@pytest.fixture(autouse=True)
def archive_collage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        HikvisionArchive,
        "collage",
        AsyncMock(
            return_value=ArchiveFailure(
                "search", "fixture footage unavailable", retryable=False
            )
        ),
    )


@pytest.fixture
def camera_events(monkeypatch: pytest.MonkeyPatch) -> asyncio.Queue[CameraEvent]:
    events: asyncio.Queue[CameraEvent] = asyncio.Queue()

    async def watch(
        self: HikvisionClient, **kwargs: Any
    ) -> AsyncGenerator[CameraEvent]:
        while True:
            yield await events.get()

    async def names(self: HikvisionClient) -> dict[int, str]:
        return {2: "Entry"}

    monkeypatch.setattr(HikvisionClient, "watch", watch)
    monkeypatch.setattr(HikvisionClient, "camera_names", names)
    return events


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_recording_config], indirect=True)
@pytest.mark.parametrize(
    "version, has_encoder, has_button",
    [
        ("4.4.2-ubuntu", True, False),
        ("9.0.1", True, False),
        ("9.0.2", False, False),
        ("n9.0.2-982-g836df4e858", True, False),
        ("9.0.2+git20261130", True, False),
        ("9.0.2-nightly", True, False),
        ("9.0.2+git.20261130", True, False),
        ("9.1-dev20261130", True, False),
        ("9.1-beta1", True, False),
        ("9.1-rc", True, False),
        ("9.0.2-rc.1", True, False),
        ("9.1-rc1", True, False),
        ("n9.0.2-0+vendor1", True, True),
        ("n9.0.2-release", True, True),
    ],
)
async def test_recording_button_requires_supported_ffmpeg_at_startup(
    bot_app: _BotApp,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ffmpeg_version: list[str],
    version: str,
    has_encoder: bool,
    has_button: bool,
) -> None:
    app, calls, _ = bot_app
    ffmpeg_version[0] = version
    if not has_encoder:
        ffmpeg_version[1] = " V....D libx264rgb           H.264 RGB\n"
    monkeypatch.setattr(HikvisionClient, "camera_sources", _recording_test_sources)
    await app.start()
    try:
        await _wait_for_origin(app.bot_data["hikvision_viewer"])
        camera_events.put_nowait(
            CameraEvent(
                2,
                datetime.now(UTC) + timedelta(seconds=1),
                EventKind.INTRUSION,
                "Entry",
            )
        )
        async with asyncio.timeout(3):
            while len(calls) < 2:
                await _SLEEP(0.005)
        assert all(("reply_markup" in call) == has_button for call in calls)
        if has_button:
            for call in calls:
                (row,) = call["reply_markup"]["inline_keyboard"]
                (button,) = row
                assert button["text"] == translate("hikvision.viewer.recording")
                assert button["url"].startswith(_ORIGIN + "/event/")
            async with httpx.AsyncClient(
                base_url=agent.local_origin, trust_env=False
            ) as client:
                live = await client.get(
                    "/live/fictional-token",
                    headers=agent.forwarded_headers(_VIEWERS[0]),
                )
                assert live.status_code == 404
        assert ("FFmpeg 9.0.2 or newer" in caplog.text) is not has_button
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bot_app", "bridge", "partial_clip"),
    [
        pytest.param(
            _recording_config, "fixture-go2rtc", False, id="no-turn-credentials"
        ),
        pytest.param(
            partial(_recording_config, turn=_TURN_CONFIG), None, True, id="no-go2rtc"
        ),
    ],
    indirect=["bot_app"],
)
async def test_alert_keeps_collage_and_playable_recording_without_webrtc(
    bot_app: _BotApp,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
    bridge: str | None,
    partial_clip: bool,
) -> None:
    app, calls, _ = bot_app
    archive_ready = asyncio.Event()
    video_ready = asyncio.Event()
    telegram_request = HTTPXRequest.do_request
    jpeg, mp4 = b"fixture-jpeg", b"fixture-mp4"

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        return {3: CameraSource("fixture-camera", 1, "Hall")}

    async def collage(
        self: HikvisionArchive, occurred_at: datetime, **kwargs: Any
    ) -> ArchiveCollage:
        await archive_ready.wait()
        return ArchiveCollage(jpeg, (occurred_at,))

    async def recording(
        self: HikvisionArchive, occurred_at: datetime, **kwargs: Any
    ) -> ArchiveVideo:
        await video_ready.wait()
        return ArchiveVideo(
            mp4, partial=partial_clip, timings=RecordingTimings(mp4_seconds=11.8)
        )

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        if not url.endswith("/editMessageMedia"):
            return await telegram_request(self, url, method, request_data, **kwargs)
        params = request_data.parameters
        calls.append(params)
        result = {
            "message_id": params["message_id"],
            "date": 1,
            "chat": {"id": int(params["chat_id"]), "type": "private"},
        }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    async def wait_calls(count: int) -> None:
        async with asyncio.timeout(3):
            while len(calls) < count:
                await _SLEEP(0.005)
        assert len(calls) == count

    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr("app.hikvision.hikvision_webrtc.which", lambda _: bridge)
    monkeypatch.setattr("app.bot.hikvision_monitor.which", lambda _: _FFMPEG)
    monkeypatch.setattr(HikvisionArchive, "collage", collage)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    monkeypatch.setattr(
        "app.bot.hikvision_recording.recording_end_at", lambda _: datetime.now(UTC)
    )
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    await app.start()
    try:
        await _wait_for_origin(app.bot_data["hikvision_viewer"])
        opening = datetime.now(UTC) + timedelta(seconds=1)
        camera_events.put_nowait(CameraEvent(3, opening, EventKind.INTRUSION, "Hall"))
        await wait_calls(2)
        assert {call["chat_id"] for call in calls} == {123, 456}
        (row,) = calls[0]["reply_markup"]["inline_keyboard"]
        (button,) = row
        assert button["text"] == translate("hikvision.viewer.recording")
        assert button["url"].startswith(_ORIGIN + "/event/")
        archive_ready.set()
        await wait_calls(4)
        assert all(
            call["reply_markup"]["inline_keyboard"] == [[button]] for call in calls
        )
        assert {call["chat_id"]: call["message_id"] for call in calls[2:]} == {
            call["chat_id"]: index for index, call in enumerate(calls[:2], 1)
        }
        assert all(call["media"]["type"] == "photo" for call in calls[2:])
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            page_path = button["url"].removeprefix(_ORIGIN)
            headers = agent.forwarded_headers(_VIEWERS[0])
            pending = await client.get(page_path, headers=headers)
            assert pending.status_code == 202
            assert "url=?preparing=1" in pending.text
            video_ready.set()
            async with asyncio.timeout(3):
                while (
                    result := await client.get(
                        page_path + "?preparing=1", headers=headers
                    )
                ).status_code == 202:
                    await _SLEEP(0.005)
            assert result.status_code == 200
            partial_note = translate("hikvision.viewer.recording_partial")
            assert (partial_note in result.text) is partial_clip
            assert result.text.index("</video>") < result.text.index(
                translate("hikvision.viewer.recording_time_mp4").format(seconds="11,8")
            )
            for key in ("total", "frames", "queue", "archive"):
                label = translate(f"hikvision.viewer.recording_time_{key}").split(
                    "{seconds}"
                )[0]
                assert label in result.text
            cached_note = translate("hikvision.viewer.recording_cached")
            assert cached_note not in result.text
            for viewer in _VIEWERS:
                headers = agent.forwarded_headers(viewer)
                cached = await client.get(page_path, headers=headers)
                assert cached.status_code == 200
                assert cached_note in cached.text
                mp4_path = page_path + "/video.mp4"
                version = sha256(mp4).hexdigest()
                assert mp4_path + f"?v={version}" in cached.text
                response = await client.get(
                    mp4_path,
                    params={"v": version},
                    headers={**headers, "Range": "bytes=0-1"},
                )
                assert response.status_code == 206
                assert response.content == mp4[:2]
                stale = await client.get(
                    mp4_path,
                    params={"v": sha256(b"previous-mp4").hexdigest()},
                    headers={**headers, "Range": "bytes=0-1"},
                )
                assert stale.status_code == 412
                assert stale.content == b""
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_recording_config], indirect=True)
async def test_recording_link_for_journal_discovered_obstruction_keeps_recorder_offset(
    bot_app: _BotApp,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, calls, _ = bot_app
    recorder_zone = ZoneInfo("Europe/Kyiv")
    opening: datetime
    discovered_at: datetime
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0.0
    mp4 = b"fixture-mp4"

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        return {2: CameraSource("fixture-camera", 1, "Entry")}

    async def journal(
        self: HikvisionClient, start: datetime, end: datetime, *, zone: tzinfo
    ) -> ObstructionJournal:
        assert zone == recorder_zone
        return ObstructionJournal(
            tuple(
                ObstructionRecord(2, stamp.astimezone(UTC), boundary)
                for stamp, boundary in (
                    (opening, ObstructionBoundary.START),
                    (opening + timedelta(seconds=4), ObstructionBoundary.STOP),
                    (discovered_at, ObstructionBoundary.START),
                    (discovered_at + timedelta(seconds=4), ObstructionBoundary.STOP),
                )
                if start <= stamp <= end
            )
        )

    async def recording(
        self: HikvisionArchive, opened_at: datetime, **kwargs: Any
    ) -> ArchiveVideo | ArchiveFailure:
        assert opened_at == discovered_at
        if opened_at.utcoffset() != discovered_at.utcoffset():
            return ArchiveFailure(
                "prepare", "event offset disagrees with archive clock", retryable=False
            )
        return ArchiveVideo(mp4)

    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionClient, "obstruction_journal", journal)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    monkeypatch.setattr(
        "app.bot.hikvision_recording.recording_end_at", lambda _: datetime.now(UTC)
    )
    await app.start()
    try:
        await _wait_for_origin(app.bot_data["hikvision_viewer"])
        opening = datetime.now(recorder_zone).replace(microsecond=0) + timedelta(
            seconds=1
        )
        discovered_at = opening + timedelta(seconds=9)
        monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
        camera_events.put_nowait(
            CameraEvent(2, opening, EventKind.OBSTRUCTION, "Entry")
        )
        async with asyncio.timeout(3):
            while len(calls) < 2:
                await _SLEEP(0.005)
        elapsed = 16
        warning = translate("hikvision.obstruction").format(
            time=discovered_at.astimezone(_BOT_CONFIG.time_zone).strftime("%H:%M:%S")
        )
        async with asyncio.timeout(3):
            while True:
                notice = next(
                    (
                        call
                        for call in calls
                        if "message_id" not in call and warning in call["text"]
                    ),
                    None,
                )
                if notice is not None:
                    break
                await _SLEEP(0.005)
        (buttons,) = notice["reply_markup"]["inline_keyboard"]
        (button,) = buttons
        assert button["text"] == translate("hikvision.viewer.recording")
        path = button["url"].removeprefix(_ORIGIN) + "/video.mp4"
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            headers = agent.forwarded_headers(_VIEWERS[0])
            async with asyncio.timeout(3):
                while (
                    response := await client.get(path, headers=headers)
                ).status_code == 202:
                    await _SLEEP(0.005)
        assert response.status_code == 200
        assert response.content == mp4
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bot_app", [partial(_recording_config, turn=_TURN_CONFIG)], indirect=True
)
@pytest.mark.parametrize("recover_before_photo", [False, True])
@pytest.mark.parametrize(
    ("channel", "name", "track"), [(3, "Hall", 301), (12, "Lift", 1201)]
)
async def test_obstruction_recovery_and_collage_preserve_both_viewer_links(
    bot_app: _BotApp,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
    recover_before_photo: bool,
    channel: int,
    name: str,
    track: int,
) -> None:
    app, calls, _ = bot_app
    opening: datetime
    started_at: datetime
    stopped_at: datetime
    frame_times: tuple[datetime, ...]
    show_photo = asyncio.Event()
    telegram = HTTPXRequest.do_request
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0.0

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        return {channel: CameraSource("fixture-camera", 1, name)}

    async def collage(
        self: HikvisionArchive, occurred_at: datetime, *, track_id: int
    ) -> ArchiveCollage:
        assert (occurred_at, track_id) == (opening, track)
        await show_photo.wait()
        return ArchiveCollage(b"fixture-jpeg", frame_times)

    async def journal(
        self: HikvisionClient, start: datetime, end: datetime, *, zone: tzinfo
    ) -> ObstructionJournal:
        return ObstructionJournal(
            tuple(
                ObstructionRecord(channel, stamp, boundary)
                for stamp, boundary in (
                    (started_at, ObstructionBoundary.START),
                    (stopped_at, ObstructionBoundary.STOP),
                )
                if start <= stamp <= end
            )
        )

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        operation = url.rsplit("/", 1)[-1]
        if operation not in {"editMessageMedia", "editMessageCaption"}:
            return await telegram(self, url, method, request_data, **kwargs)
        params = request_data.parameters
        calls.append({**params, "operation": operation})
        result = {
            "message_id": params["message_id"],
            "date": 1,
            "chat": {"id": int(params["chat_id"]), "type": "private"},
        }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    async def wait_for_calls(count: int) -> None:
        async with asyncio.timeout(3):
            while len(calls) < count:
                await _SLEEP(0.005)
        assert len(calls) == count

    def local_time(stamp: datetime) -> str:
        return stamp.astimezone(_BOT_CONFIG.time_zone).strftime("%H:%M:%S")

    monkeypatch.setattr(asyncio, "sleep", _SLEEP)
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionClient, "obstruction_journal", journal)
    monkeypatch.setattr(HikvisionArchive, "collage", collage)
    monkeypatch.setattr("app.bot.hikvision_monitor.which", lambda _: _FFMPEG)
    monkeypatch.setattr(
        "app.hikvision.hikvision_webrtc.which", lambda _: "fictional-go2rtc"
    )
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    await app.start()
    try:
        viewer = app.bot_data["hikvision_viewer"]
        await _wait_for_origin(viewer)
        opening = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=1)
        started_at = opening - timedelta(seconds=3)
        stopped_at = opening + timedelta(seconds=12)
        frame_times = tuple(
            opening + timedelta(seconds=offset) for offset in (-1, 1, 6)
        )
        event = CameraEvent(channel, opening, EventKind.OBSTRUCTION, name)
        heading = translate("hikvision.heading").format(camera=event.channel_name)
        warning = translate("hikvision.obstruction").format(time=local_time(opening))
        recovery = translate("hikvision.obstruction_recovered").format(
            time=local_time(stopped_at),
            duration=translate("hikvision.seconds").format(count=15),
        )
        frames = translate("hikvision.frames").format(
            times=" · ".join(local_time(stamp) for stamp in frame_times)
        )
        opening_text = f"{heading}\n{warning}"
        confirmed_warning = translate("hikvision.obstruction").format(
            time=local_time(started_at)
        )
        confirmed_text = f"{heading}\n{confirmed_warning}\n{recovery}"
        async with asyncio.timeout(3):
            assert await viewer.wait_for_live(event) is not None
        monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
        camera_events.put_nowait(event)
        await wait_for_calls(2)
        original_ids = {call["chat_id"]: index for index, call in enumerate(calls, 1)}
        assert set(original_ids) == {123, 456}
        (buttons,) = calls[0]["reply_markup"]["inline_keyboard"]
        assert [button["text"] for button in buttons] == [
            translate("hikvision.viewer.recording"),
            translate("hikvision.viewer.live"),
        ]
        assert buttons[0]["url"].startswith(_ORIGIN + "/event/")
        assert buttons[1]["url"].startswith(_ORIGIN + "/live/")
        assert all(call["text"] == opening_text for call in calls)

        if recover_before_photo:
            elapsed = 14
            await wait_for_calls(4)
            assert all(call["text"] == confirmed_text for call in calls[2:4])
            show_photo.set()
        else:
            show_photo.set()
            await wait_for_calls(4)
            assert all(
                call["media"]["caption"] == f"{opening_text}\n{frames}"
                for call in calls[2:4]
            )
            elapsed = 14
        await wait_for_calls(6)

        assert all(
            call["reply_markup"]["inline_keyboard"] == [buttons] for call in calls
        )
        for edits in (calls[2:4], calls[4:6]):
            assert {
                call["chat_id"]: call["message_id"] for call in edits
            } == original_ids
        final_caption = f"{confirmed_text}\n{frames}"
        for call in calls[4:]:
            if recover_before_photo:
                assert call["operation"] == "editMessageMedia"
                assert call["media"]["caption"] == final_caption
            else:
                assert call["operation"] == "editMessageCaption"
                assert call["caption"] == final_caption
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_LIVE_BOT_CONFIG], indirect=True)
@pytest.mark.parametrize("update", ["second-event", "same-label"])
async def test_alert_can_add_live_button_after_the_catalog_is_ready(
    bot_app: _BotApp,
    camera_events: asyncio.Queue[CameraEvent],
    agent: _Agent,
    monkeypatch: pytest.MonkeyPatch,
    update: str,
) -> None:
    app, calls, _ = bot_app
    catalog_ready = False
    release_names = asyncio.Event()

    async def names(self: HikvisionClient) -> dict[int, str]:
        await release_names.wait()
        return {2: "D2"}

    async def start(self: HikvisionWebRTC) -> None:
        pass

    def camera_for(self: HikvisionWebRTC, event: CameraEvent) -> LiveCamera | None:
        if catalog_ready:
            return LiveCamera(
                event.channel_id, CameraSource("fixture-camera", 1, "Entry")
            )
        return None

    async def wait_for_camera(
        self: HikvisionWebRTC, event: CameraEvent
    ) -> LiveCamera | None:
        return camera_for(self, event)

    monkeypatch.setattr(HikvisionWebRTC, "start", start)
    monkeypatch.setattr(HikvisionWebRTC, "camera_for", camera_for)
    monkeypatch.setattr(HikvisionWebRTC, "wait_for_camera", wait_for_camera)
    if update == "same-label":
        monkeypatch.setattr(HikvisionClient, "camera_names", names)
    await app.start()
    try:
        await _wait_for_origin(app.bot_data["hikvision_viewer"])
        opening = datetime.now(UTC)
        name = None if update == "same-label" else "Entry"
        camera_events.put_nowait(CameraEvent(2, opening, EventKind.INTRUSION, name))
        async with asyncio.timeout(3):
            while len(calls) < 2:
                await _SLEEP(0.005)
        assert all("reply_markup" not in call for call in calls)
        catalog_ready = True
        if update == "same-label":
            release_names.set()
        else:
            camera_events.put_nowait(
                CameraEvent(
                    2, opening + timedelta(seconds=1), EventKind.LINE_CROSSING, name
                )
            )
        async with asyncio.timeout(3):
            while len(calls) < 4:
                await _SLEEP(0.005)
        buttons = [call["reply_markup"]["inline_keyboard"][0] for call in calls[2:4]]
        assert buttons[0] == buttons[1]
        assert buttons[0][0]["text"] == translate("hikvision.viewer.live")
        assert buttons[0][0]["url"].startswith(_ORIGIN + "/live/")
        assert all("message_id" in call for call in calls[2:4])
        if update == "same-label":
            assert {call["text"] for call in calls} == {calls[0]["text"]}
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_LIVE_BOT_CONFIG], indirect=True)
async def test_obstruction_repeat_updates_newer_alert_when_older_opened_later(
    bot_app: _BotApp,
    camera_events: asyncio.Queue[CameraEvent],
    agent: _Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, calls, _ = bot_app
    catalog_ready = False
    near_signal_read = asyncio.Event()
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0
    opening = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=1)

    def at(seconds: int) -> datetime:
        return opening + timedelta(seconds=seconds)

    def active(seconds: int) -> CameraEvent:
        return CameraEvent(2, at(seconds), EventKind.OBSTRUCTION, "Entry")

    rows = [
        ObstructionRecord(2, at(0), ObstructionBoundary.START),
        ObstructionRecord(2, at(7), ObstructionBoundary.STOP),
    ]

    async def journal(
        self: HikvisionClient, start: datetime, end: datetime, *, zone: tzinfo
    ) -> ObstructionJournal:
        if end >= at(11):
            near_signal_read.set()
        return ObstructionJournal(
            tuple(
                row
                for row in rows
                if row.occurred_at and start <= row.occurred_at <= end
            )
        )

    async def start(self: HikvisionWebRTC) -> None:
        pass

    def camera_for(self: HikvisionWebRTC, event: CameraEvent) -> LiveCamera | None:
        if catalog_ready:
            return LiveCamera(2, CameraSource("fixture-camera", 1, "Entry"))
        return None

    async def wait_for_camera(
        self: HikvisionWebRTC, event: CameraEvent
    ) -> LiveCamera | None:
        return camera_for(self, event)

    async def wait_calls(count: int) -> None:
        async with asyncio.timeout(3):
            while len(calls) < count:
                await _SLEEP(0.005)
        assert len(calls) == count

    monkeypatch.setattr(asyncio, "sleep", _SLEEP)
    monkeypatch.setattr(HikvisionClient, "obstruction_journal", journal)
    monkeypatch.setattr(HikvisionWebRTC, "start", start)
    monkeypatch.setattr(HikvisionWebRTC, "camera_for", camera_for)
    monkeypatch.setattr(HikvisionWebRTC, "wait_for_camera", wait_for_camera)
    await app.start()
    try:
        await _wait_for_origin(app.bot_data["hikvision_viewer"])
        monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
        camera_events.put_nowait(active(0))
        await wait_calls(2)
        elapsed = 8
        await wait_calls(4)

        elapsed = 11
        camera_events.put_nowait(active(11))
        async with asyncio.timeout(3):
            await near_signal_read.wait()
        elapsed = 13
        camera_events.put_nowait(active(13))
        await wait_calls(6)
        current_ids = {
            call["chat_id"]: index for index, call in enumerate(calls[4:6], 5)
        }

        rows.extend(
            (
                ObstructionRecord(2, at(10), ObstructionBoundary.START),
                ObstructionRecord(2, at(12), ObstructionBoundary.STOP),
            )
        )
        elapsed = 17
        await wait_calls(10)
        assert all("reply_markup" not in call for call in calls)

        catalog_ready = True
        camera_events.put_nowait(active(17))
        await wait_calls(12)
        assert {
            call["chat_id"]: call["message_id"] for call in calls[10:]
        } == current_ids
        for call in calls[10:]:
            [[button]] = call["reply_markup"]["inline_keyboard"]
            assert button["text"] == translate("hikvision.viewer.live")
            assert button["url"].startswith(_ORIGIN + "/live/")
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_LIVE_BOT_CONFIG], indirect=True)
@pytest.mark.parametrize(
    ("event_name", "source_name", "interrupted", "has_live"),
    (
        (None, None, False, True),
        ("Entry", None, False, False),
        ("Entry", "Entry", True, True),
        ("Entry", "Replacement", True, False),
        (None, "Replacement", True, False),
    ),
    ids=(
        "serial-only",
        "named-event-serial-only-catalog",
        "same-camera-reconnect",
        "renamed-reconnect",
        "unnamed-reconnect",
    ),
)
async def test_catalog_completion_uses_only_confirmed_camera_for_opening_event(
    bot_app: _BotApp,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
    event_name: str | None,
    source_name: str | None,
    interrupted: bool,
    has_live: bool,
) -> None:
    app, calls, _ = bot_app
    release_catalog = asyncio.Event()
    catalog_queried = asyncio.Event()
    lookup_finished = asyncio.Event()
    fail_stream: asyncio.Future[Callable[[HikvisionError], None]] = (
        asyncio.get_running_loop().create_future()
    )
    wait_for_camera = HikvisionWebRTC.wait_for_camera

    async def watch(
        self: HikvisionClient,
        *,
        on_failure: Callable[[HikvisionError], None],
        include_obstructions: bool = False,
    ) -> AsyncGenerator[CameraEvent]:
        fail_stream.set_result(on_failure)
        while True:
            yield await camera_events.get()

    async def names(self: HikvisionClient) -> dict[int, str]:
        return {}

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        await release_catalog.wait()
        return {2: CameraSource("fictional-camera-serial", 1, source_name)}

    async def lookup(self: HikvisionWebRTC, event: CameraEvent) -> LiveCamera | None:
        catalog_queried.set()
        try:
            return await wait_for_camera(self, event)
        finally:
            lookup_finished.set()

    monkeypatch.setattr(HikvisionClient, "watch", watch)
    monkeypatch.setattr(HikvisionClient, "camera_names", names)
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionWebRTC, "wait_for_camera", lookup)
    monkeypatch.setattr(
        "app.hikvision.hikvision_webrtc.which", lambda _: "fixture-go2rtc"
    )
    await app.start()
    try:
        await _wait_for_origin(app.bot_data["hikvision_viewer"])
        camera_events.put_nowait(
            CameraEvent(2, datetime.now(UTC), EventKind.INTRUSION, event_name)
        )
        async with asyncio.timeout(3):
            await catalog_queried.wait()
            while len(calls) < 2:
                await _SLEEP(0.005)
        assert len(calls) == 2 and all("reply_markup" not in call for call in calls)
        if interrupted:
            (await fail_stream)(HikvisionError("Fictional interrupted stream."))
        release_catalog.set()
        await asyncio.wait_for(lookup_finished.wait(), timeout=3)
        if not has_live:
            await _SLEEP(0)
            assert len(calls) == 2
            return
        async with asyncio.timeout(3):
            while len(calls) < 4:
                await _SLEEP(0.005)
        assert len(calls) == 4
        (row,) = calls[2]["reply_markup"]["inline_keyboard"]
        (button,) = row
        assert button["text"] == translate("hikvision.viewer.live")
        assert button["url"].startswith(_ORIGIN + "/live/")
        assert {call["chat_id"]: call["message_id"] for call in calls[2:]} == {
            call["chat_id"]: index for index, call in enumerate(calls[:2], 1)
        }
        assert all(
            call["reply_markup"]["inline_keyboard"] == [[button]] for call in calls[2:]
        )
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bot_app", [partial(_recording_config, turn=_TURN_CONFIG)], indirect=True
)
@pytest.mark.parametrize(
    "catalog_result",
    [
        "confirmed",
        "confirmed-on-named-event",
        "confirmed-while-pending",
        "confirmed-from-cache",
        "confirmed-obstruction",
        "failed",
        "failed-while-pending",
        "different-camera",
        "different-camera-late-name",
    ],
)
async def test_catalog_retry_updates_existing_alert_and_preserves_archive(
    bot_app: _BotApp,
    camera_events: asyncio.Queue[CameraEvent],
    agent: _Agent,
    monkeypatch: pytest.MonkeyPatch,
    catalog_result: str,
) -> None:
    app, calls, _ = bot_app
    first_lookup = asyncio.Event()
    fail_catalog = asyncio.Event()
    first_finished = asyncio.Event()
    retry_started = asyncio.Event()
    release_retry = asyncio.Event()
    retry_finished = asyncio.Event()
    release_collage = asyncio.Event()
    recording_checked = asyncio.Event()
    release_name = asyncio.Event()
    confirmed_from_cache = catalog_result == "confirmed-from-cache"
    obstruction = catalog_result == "confirmed-obstruction"
    second_while_pending = confirmed_from_cache or catalog_result.endswith(
        "-while-pending"
    )
    catalog_result = catalog_result.removesuffix("-while-pending").removesuffix(
        "-from-cache"
    )
    name_from_event = catalog_result == "confirmed-on-named-event"
    late_catalog_name = catalog_result == "different-camera-late-name"
    event_name = None if name_from_event or late_catalog_name else "Hall"
    catalog_reads = 0
    sources_for_event = {3: CameraSource("fixture-camera", 1, "Hall")}
    wait_for_camera = HikvisionWebRTC.wait_for_camera
    telegram_request = HTTPXRequest.do_request

    async def names(self: HikvisionClient) -> dict[int, str]:
        if event_name is None:
            await release_name.wait()
            return {3: "Hall"}
        return {}

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        nonlocal catalog_reads
        catalog_reads += 1
        match catalog_reads:
            case 1:  # Initial recording metadata.
                return sources_for_event
            case 2:  # The startup live catalog does not know this camera yet.
                return {}
            case 3:  # The opening event's live lookup fails on an already ready route.
                first_lookup.set()
                await fail_catalog.wait()
                raise HikvisionError("Fictional catalog failure.", status_code=503)
            case 4:  # Recording link confirmation for the opening event.
                recording_checked.set()
                return sources_for_event
            case 5:  # Live catalog requested by the second event.
                retry_started.set()
                await release_retry.wait()
                if catalog_result == "failed":
                    raise HikvisionError("Fictional catalog failure.", status_code=503)
                if catalog_result.startswith("different-camera"):
                    return {3: CameraSource("fixture-other", 1, "Replacement")}
                return sources_for_event
            case _:
                raise AssertionError("Unexpected catalog request.")

    async def lookup(self: HikvisionWebRTC, event: CameraEvent) -> LiveCamera | None:
        first = not first_finished.is_set()
        result = await wait_for_camera(self, event)
        if first:
            first_finished.set()
            if confirmed_from_cache:
                assert result is None and self.camera_for(event) is None
                assert await wait_for_camera(self, event) is not None
                retry_finished.set()
        else:
            retry_finished.set()
        return result

    async def collage(
        self: HikvisionArchive, occurred_at: datetime, **kwargs: Any
    ) -> ArchiveCollage:
        await release_collage.wait()
        return ArchiveCollage(b"fixture-jpeg", (occurred_at,))

    async def journal(
        self: HikvisionClient, start: datetime, end: datetime, *, zone: tzinfo
    ) -> ObstructionJournal:
        return ObstructionJournal(
            tuple(
                ObstructionRecord(3, stamp, boundary)
                for stamp, boundary in (
                    (opening, ObstructionBoundary.START),
                    (stopped_at, ObstructionBoundary.STOP),
                )
                if start <= stamp <= end
            )
        )

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        if not url.endswith("/editMessageMedia"):
            return await telegram_request(self, url, method, request_data, **kwargs)
        params = request_data.parameters
        calls.append(params)
        result = {
            "message_id": params["message_id"],
            "date": 1,
            "chat": {"id": int(params["chat_id"]), "type": "private"},
        }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    async def wait_calls(count: int) -> None:
        async with asyncio.timeout(3):
            while len(calls) < count:
                await _SLEEP(0.005)
        assert len(calls) == count

    def buttons(call: dict[str, Any]) -> list[dict[str, str]]:
        row: list[dict[str, str]]
        (row,) = call["reply_markup"]["inline_keyboard"]
        return row

    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionClient, "camera_names", names)
    monkeypatch.setattr(HikvisionWebRTC, "wait_for_camera", lookup)
    monkeypatch.setattr(
        "app.hikvision.hikvision_webrtc.which", lambda _: "fixture-go2rtc"
    )
    monkeypatch.setattr("app.bot.hikvision_monitor.which", lambda _: _FFMPEG)
    monkeypatch.setattr(HikvisionArchive, "collage", collage)
    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    if obstruction:
        monkeypatch.setattr(asyncio, "sleep", _SLEEP)
        monkeypatch.setattr(HikvisionClient, "obstruction_journal", journal)
    await app.start()
    try:
        await _wait_for_origin(app.bot_data["hikvision_viewer"])
        opening = datetime.now(UTC) + timedelta(seconds=1)
        stopped_at = opening + timedelta(seconds=1)
        loop = asyncio.get_running_loop()
        real_time = loop.time
        elapsed = 0.0
        if obstruction:
            monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
        camera_events.put_nowait(
            CameraEvent(
                3,
                opening,
                EventKind.OBSTRUCTION if obstruction else EventKind.INTRUSION,
                event_name,
            )
        )
        await asyncio.wait_for(first_lookup.wait(), timeout=3)
        await wait_calls(2)
        original_ids = {call["chat_id"]: index for index, call in enumerate(calls, 1)}
        assert set(original_ids) == {123, 456}
        assert all("message_id" not in call for call in calls)
        (recording_button,) = buttons(calls[0])
        assert recording_button["text"] == translate("hikvision.viewer.recording")
        assert recording_button["url"].startswith(_ORIGIN + "/event/")
        await asyncio.wait_for(recording_checked.wait(), timeout=3)
        if not second_while_pending:
            fail_catalog.set()
            await asyncio.wait_for(first_finished.wait(), timeout=3)

        second = opening + timedelta(seconds=2)
        camera_events.put_nowait(
            CameraEvent(
                3,
                second,
                EventKind.OBSTRUCTION if obstruction else EventKind.LINE_CROSSING,
                "Hall" if name_from_event else event_name,
            )
        )
        if obstruction:
            elapsed = 3
        await wait_calls(4)
        if second_while_pending:
            assert not retry_started.is_set()
            fail_catalog.set()
        await asyncio.wait_for(retry_started.wait(), timeout=3)
        assert all(buttons(call) == [recording_button] for call in calls)
        assert all(len(call["text"].splitlines()) == 3 for call in calls[2:4])
        delivered = 4
        if late_catalog_name:
            release_name.set()
            delivered += 2
            await wait_calls(delivered)
            heading = translate("hikvision.heading").format(camera="Hall")
            assert all(call["text"].startswith(heading) for call in calls[-2:])

        release_retry.set()
        await asyncio.wait_for(retry_finished.wait(), timeout=3)
        if catalog_result in (
            "confirmed",
            "confirmed-on-named-event",
            "confirmed-obstruction",
        ):
            await wait_calls(6)
            assert {call["chat_id"]: call["text"] for call in calls[4:6]} == {
                call["chat_id"]: call["text"] for call in calls[2:4]
            }
            _, live_button = buttons(calls[4])
            assert live_button["text"] == translate("hikvision.viewer.live")
            assert live_button["url"].startswith(_ORIGIN + "/live/")
            expected_buttons = [recording_button, live_button]
            assert all(buttons(call) == expected_buttons for call in calls[4:6])
            if obstruction:
                recovery = translate("hikvision.obstruction_recovered").format(
                    time=stopped_at.astimezone(_BOT_CONFIG.time_zone).strftime(
                        "%H:%M:%S"
                    ),
                    duration=translate("hikvision.seconds").format(count=1),
                )
                assert all(call["text"].endswith(recovery) for call in calls[4:6])
        else:
            expected_buttons = [recording_button]
            third = opening + timedelta(seconds=4)
            camera_events.put_nowait(CameraEvent(3, third, EventKind.INTRUSION, "Hall"))
            await wait_calls(delivered + 2)
            assert all(buttons(call) == expected_buttons for call in calls[-2:])
            assert catalog_reads == 5
        release_collage.set()
        await wait_calls(delivered + 4)
        assert all(
            call["media"]["type"] == "photo" and buttons(call) == expected_buttons
            for call in calls[-2:]
        )
        assert all(
            call["message_id"] == original_ids[call["chat_id"]] for call in calls[2:]
        )
        assert catalog_reads == 5
    finally:
        fail_catalog.set()
        release_retry.set()
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_LIVE_BOT_CONFIG], indirect=True)
@pytest.mark.parametrize(
    "route_state",
    [
        "catalog-late",
        "route-late",
        "route-reconnect",
        "route-after-incomplete-catalog",
        "route-before-incomplete-catalog",
        "route-after-catalog-failure",
        "route-before-catalog-failure",
        "route-before-two-catalog-failures",
        "late-name-after-failed-retry",
        "new-alert-after-failed-route-retry",
    ],
)
async def test_catalog_completion_adds_live_button_to_the_named_alert(
    bot_app: _BotApp,
    camera_events: asyncio.Queue[CameraEvent],
    agent: _Agent,
    monkeypatch: pytest.MonkeyPatch,
    route_state: str,
) -> None:
    app, calls, _ = bot_app
    release_names = asyncio.Event()
    catalog_started = asyncio.Event()
    release_catalog = asyncio.Event()
    catalog_released = asyncio.Event()
    lookup_started = asyncio.Event()
    lookup_finished = asyncio.Event()
    catalog_reads = 0
    agent.ready = route_state == "catalog-late"
    new_alert_on_reconnect = route_state == "new-alert-after-failed-route-retry"
    retry_fails = new_alert_on_reconnect or route_state in {
        "late-name-after-failed-retry",
        "route-before-two-catalog-failures",
    }
    route_while_pending = route_state in {
        "route-before-incomplete-catalog",
        "route-before-catalog-failure",
        "route-before-two-catalog-failures",
    }
    catalog_fails = retry_fails or route_state in {
        "route-after-catalog-failure",
        "route-before-catalog-failure",
    }
    catalog_incomplete = route_state in {
        "route-after-incomplete-catalog",
        "route-before-incomplete-catalog",
    }
    needs_refresh = catalog_fails or catalog_incomplete
    wait_for_camera = HikvisionWebRTC.wait_for_camera

    async def names(self: HikvisionClient) -> dict[int, str]:
        await release_names.wait()
        return {2: "Entry"}

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        nonlocal catalog_reads
        catalog_reads += 1
        catalog_started.set()
        if needs_refresh and catalog_reads == 1:
            if route_while_pending:
                await release_catalog.wait()
            catalog_released.set()
            if catalog_fails:
                raise HikvisionError(
                    "Fixture initial catalog failure.", status_code=503
                )
            return {3: CameraSource("fixture-other-camera", 1, "Garden")}
        await release_catalog.wait()
        if retry_fails and catalog_reads == 2:
            raise HikvisionError("Fixture shared retry failure.", status_code=503)
        catalog_released.set()
        return {2: CameraSource("fixture-camera", 1, "Entry")}

    async def lookup(self: HikvisionWebRTC, event: CameraEvent) -> LiveCamera | None:
        lookup_started.set()
        try:
            return await wait_for_camera(self, event)
        finally:
            lookup_finished.set()

    async def wait_calls(count: int) -> None:
        async with asyncio.timeout(3):
            while len(calls) < count:
                await _SLEEP(0.005)
        assert len(calls) == count

    monkeypatch.setattr(HikvisionClient, "camera_names", names)
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionWebRTC, "wait_for_camera", lookup)
    monkeypatch.setattr(
        "app.hikvision.hikvision_webrtc.which", lambda _: "fixture-go2rtc"
    )
    await app.start()
    try:
        viewer = app.bot_data["hikvision_viewer"]
        await asyncio.wait_for(agent.started.wait(), timeout=3)
        if agent.ready:
            await _wait_for_origin(viewer)
        else:
            assert viewer.public_url is None
        await asyncio.wait_for(catalog_started.wait(), timeout=3)
        if needs_refresh and not route_while_pending:
            await asyncio.wait_for(catalog_released.wait(), timeout=3)
            assert catalog_reads == 1
        opening = datetime.now(UTC)
        camera_events.put_nowait(CameraEvent(2, opening, EventKind.INTRUSION))
        await wait_calls(2)
        original_ids = {call["chat_id"]: index for index, call in enumerate(calls, 1)}
        assert set(original_ids) == {123, 456}
        assert all("message_id" not in call for call in calls)
        heading = translate("hikvision.heading")
        assert all(
            call["text"].startswith(heading.format(camera="D2")) for call in calls
        )

        if retry_fails:
            agent.announce_ready()
            if route_while_pending:
                await asyncio.wait_for(lookup_started.wait(), timeout=3)
                assert catalog_reads == 1
            release_catalog.set()
            await asyncio.wait_for(lookup_finished.wait(), timeout=3)
            release_names.set()
            await wait_calls(4)
            assert {
                call["chat_id"]: call["message_id"] for call in calls[2:]
            } == original_ids
            assert all("reply_markup" not in call for call in calls)
            assert catalog_reads == 2
            previous_agent = agent.agent
            agent.emit("session closed")
            async with asyncio.timeout(3):
                while agent.agent is previous_agent:
                    await _SLEEP(0.005)
            if new_alert_on_reconnect:
                camera_events.put_nowait(
                    CameraEvent(
                        2, opening + timedelta(seconds=11), EventKind.LINE_CROSSING
                    )
                )
                await wait_calls(6)
                assert all("message_id" not in call for call in calls[4:6])
                assert all("reply_markup" not in call for call in calls[4:6])
                assert catalog_reads == 2
            agent.announce_ready()
            await _wait_for_origin(viewer)
            if new_alert_on_reconnect:
                await wait_calls(8)
                assert {call["chat_id"]: call["message_id"] for call in calls[6:]} == {
                    call["chat_id"]: index for index, call in enumerate(calls[4:6], 5)
                }
                assert all(
                    call["reply_markup"]["inline_keyboard"][0][0]["text"]
                    == translate("hikvision.viewer.live")
                    for call in calls[6:]
                )
                assert catalog_reads == 3
                return
            await _SLEEP(0)
            assert catalog_reads == 2
            return

        release_names.set()
        await wait_calls(4)
        named = {call["chat_id"]: call["text"] for call in calls[2:4]}
        assert all(
            text.startswith(heading.format(camera="Entry")) for text in named.values()
        )
        assert all("reply_markup" not in call for call in calls)

        if route_while_pending:
            agent.announce_ready()
            await _wait_for_origin(viewer)
            await asyncio.wait_for(lookup_started.wait(), timeout=3)
            assert catalog_reads == 1
        release_catalog.set()
        await asyncio.wait_for(catalog_released.wait(), timeout=3)
        if not agent.ready and not route_while_pending:
            assert len(calls) == 4 and viewer.public_url is None
            if route_state == "route-reconnect":
                previous_agent = agent.agent
                agent.announce_ready()
                agent.emit("session closed")
                async with asyncio.timeout(3):
                    while agent.agent is previous_agent:
                        await _SLEEP(0.005)
                assert len(calls) == 4 and viewer.public_url is None
            agent.announce_ready()
            await _wait_for_origin(viewer)
        await wait_calls(6)
        assert {call["chat_id"]: call["text"] for call in calls[4:6]} == named
        (row,) = calls[4]["reply_markup"]["inline_keyboard"]
        (button,) = row
        assert button["text"] == translate("hikvision.viewer.live")
        assert button["url"].startswith(_ORIGIN + "/live/")

        if not needs_refresh:
            camera_events.put_nowait(
                CameraEvent(
                    2, opening + timedelta(seconds=1), EventKind.LINE_CROSSING, "Entry"
                )
            )
            await wait_calls(8)
        for offset in range(2, len(calls), 2):
            edits = calls[offset : offset + 2]
            assert {
                call["chat_id"]: call["message_id"] for call in edits
            } == original_ids
        assert all(
            call["reply_markup"]["inline_keyboard"] == [[button]] for call in calls[4:]
        )
        assert all(
            call["text"].startswith(named[call["chat_id"]] + "\n") for call in calls[6:]
        )
        assert catalog_reads == (2 if needs_refresh else 1)
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_BOT_CONFIG], indirect=True)
async def test_viewer_checks_every_request_and_removes_agent_and_policy(
    bot_app: _BotApp,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    caplog: pytest.LogCaptureFixture,
) -> None:
    agent.ready = False
    app, _, _ = bot_app
    await app.start()
    try:
        viewer = app.bot_data["hikvision_viewer"]
        assert isinstance(viewer, HikvisionViewer)
        await asyncio.wait_for(agent.started.wait(), timeout=3)
        rules = agent.policy["on_http_request"]
        assert rules[0]["actions"][1] == {
            "type": "oauth",
            "config": {"provider": "google"},
        }
        assert rules[1] == {
            "expressions": [
                f"!(actions.ngrok.oauth.identity.email in {json.dumps(_VIEWERS)})"
            ],
            "actions": [{"type": "deny", "config": {"status_code": 403}}],
        }
        assert rules[0]["actions"][0] == {
            "type": "remove-headers",
            "config": {"headers": list(agent.forwarded_headers(_VIEWERS[0]))},
        }
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            first, second = (agent.forwarded_headers(email) for email in _VIEWERS)
            assert (await client.get("/", headers=first)).status_code == 403
            agent.announce_ready()
            await _wait_for_origin(viewer)
            # The third account arrives first. Authentication requires both the
            # gateway-generated request proof and a current, exact identity.
            outsider = agent.forwarded_headers("unlisted@example.invalid")
            assert (await client.get("/", headers=outsider)).status_code == 403
            for path in (
                "/",
                "/event.mp4",
                "/live/fictional-token",
                "/live/fictional-token/player.js",
            ):
                assert (await client.get(path)).status_code == 403
            assert (
                await client.get(
                    "/",
                    headers={
                        **outsider,
                        "x-home-notify-viewer-email": _VIEWERS[0] + ".other",
                    },
                )
            ).status_code == 403
            assert (
                await client.get(
                    "/", headers={"x-home-notify-viewer-email": _VIEWERS[0]}
                )
            ).status_code == 403
            assert (
                await client.get(
                    "/",
                    headers=[
                        *first.items(),
                        ("x-home-notify-viewer-email", _VIEWERS[1]),
                    ],
                )
            ).status_code == 403
            for headers in (first, second, first):
                page = await client.get("/", headers=headers)
                assert page.status_code == 200
                assert page.headers["Cache-Control"] == "no-store"
                assert translate("hikvision.viewer.access_confirmed") in page.text
                assert all(value not in page.text for value in headers.values())
            assert (await client.get("/event.mp4", headers=first)).status_code == 404
    finally:
        await app.stop()
    assert viewer.public_url is None
    assert agent.agent.returncode == -1
    assert not agent.agent_dir.exists()
    assert all(email not in caplog.text for email in _VIEWERS)
    assert _ORIGIN not in caplog.text
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(agent.local_origin)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bot_app", [partial(_recording_config, turn=_TURN_CONFIG)], indirect=True
)
@pytest.mark.parametrize("release_before_stop", [False, True])
async def test_viewer_stop_cancels_turn_issuance_before_http_shutdown(
    bot_app: _BotApp,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
    release_before_stop: bool,
) -> None:
    app, _, _ = bot_app
    viewer = app.bot_data["hikvision_viewer"]
    first = TurnCredentials("fixture-first", "fixture-credential")
    second = TurnCredentials("fixture-second", "fixture-credential")
    second_issue_started = asyncio.Event()
    release_second_issue = asyncio.Event()
    issue_cancelled = asyncio.Event()
    revoked: list[tuple[TurnCredentials, bool]] = []
    bridges: list[tuple[bool, _Process]] = []
    issued_count = 0
    recordings_stopping = False
    stop_recordings = HikvisionRecordings.stop

    async def stop(service: HikvisionRecordings) -> None:
        nonlocal recordings_stopping
        recordings_stopping = True
        await stop_recordings(service)

    async def issue(turn: CloudflareTurn, ttl: int) -> TurnCredentials:
        nonlocal issued_count
        issued_count += 1
        if issued_count == 1:
            return first
        second_issue_started.set()
        try:
            await release_second_issue.wait()
        except asyncio.CancelledError:
            issue_cancelled.set()
            raise
        return second

    async def revoke(turn: CloudflareTurn, credentials: TurnCredentials) -> None:
        revoked.append((credentials, recordings_stopping))

    native_spawn = asyncio.create_subprocess_exec

    async def spawn(executable: str, *args: str, **kwargs: Any) -> Any:
        if Path(executable).name != "fictional-go2rtc":
            return await native_spawn(executable, *args, **kwargs)
        process = _Process()
        bridges.append(("HNB_RTC_TURN_USERNAME" in kwargs["env"], process))
        return process

    async def connect(host: str, port: int) -> tuple[None, asyncio.StreamWriter]:
        return None, Mock(spec=asyncio.StreamWriter)

    cleanup = web.AppRunner.cleanup

    async def finish_http(runner: web.AppRunner) -> None:
        release_second_issue.set()
        await cleanup(runner)

    monkeypatch.setattr(asyncio, "sleep", _SLEEP)
    monkeypatch.setattr(HikvisionClient, "camera_sources", _recording_test_sources)
    monkeypatch.setattr(
        "app.hikvision.hikvision_webrtc.which", lambda _: "fictional-go2rtc"
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    monkeypatch.setattr(CloudflareTurn, "issue", issue)
    monkeypatch.setattr(CloudflareTurn, "revoke", revoke)
    monkeypatch.setattr(HikvisionRecordings, "stop", stop)
    monkeypatch.setattr(web.AppRunner, "cleanup", finish_http)

    await app.start()
    try:
        await _wait_for_origin(viewer)
        event = CameraEvent(2, datetime.now(UTC), EventKind.INTRUSION, "Entry")
        url = await viewer.wait_for_live(event)
        assert url is not None
        path = url.removeprefix(_ORIGIN) + "/session"
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            playback = {"X-Home-Notify-Playback": "1"}
            headers = {**agent.forwarded_headers(_VIEWERS[0]), **playback}
            assert (await client.post(path, headers=headers)).status_code == 200
            headers = {**agent.forwarded_headers(_VIEWERS[1]), **playback}
            async with asyncio.TaskGroup() as requests:
                pending = requests.create_task(client.post(path, headers=headers))
                await asyncio.wait_for(second_issue_started.wait(), timeout=3)
                if release_before_stop:
                    release_second_issue.set()
                async with asyncio.timeout(3):
                    await app.stop()
        assert [is_peer for is_peer, _ in bridges] == [False, True]
        assert issue_cancelled.is_set()
        assert all(process.returncode == -1 for _, process in bridges)
        assert revoked == [(first, True)]
        assert pending.result().status_code == 503
    finally:
        release_second_issue.set()
        if app.running:
            await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_LIVE_BOT_CONFIG], indirect=True)
async def test_cameras_command_lists_fresh_protected_links_before_any_alert(
    bot_app: _BotApp,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.hikvision.hikvision_live import LiveCameraSelection

    app, calls, _ = bot_app
    agent.ready = False
    status_reads = 0
    statuses = {2: "true", 3: "true", 4: "false"}
    opened: list[LiveCameraSelection] = []
    bridge_launches: list[str] = []
    original_spawn = asyncio.create_subprocess_exec
    real_open = HikvisionWebRTC.open

    async def spawn(executable: str, *args: str, **kwargs: Any) -> Any:
        if Path(executable).name == "fixture-go2rtc":
            bridge_launches.append(executable)
            raise AssertionError("A disconnected camera must not start a bridge.")
        return await original_spawn(executable, *args, **kwargs)

    async def recorder(
        self: RecorderTransport, request: httpx.Request
    ) -> httpx.Response:
        nonlocal status_reads
        if request.url.path.endswith("/status"):
            status_reads += 1
            rows = "".join(
                f"<InputProxyChannelStatus><id>{number}</id><online>{online}</online>"
                "</InputProxyChannelStatus>"
                for number, online in statuses.items()
            )
            return httpx.Response(
                200,
                text=f"<InputProxyChannelStatusList>{rows}</InputProxyChannelStatusList>",
            )
        assert request.url.path == "/ISAPI/ContentMgmt/InputProxy/channels"
        return httpx.Response(
            200,
            text=(
                "<InputProxyChannelList>"
                "<InputProxyChannel><id>2</id><name>Майстерня</name></InputProxyChannel>"
                "<InputProxyChannel><id>3</id><name>Сад</name></InputProxyChannel>"
                "<InputProxyChannel><id>4</id><name>Ґанок</name></InputProxyChannel>"
                "</InputProxyChannelList>"
            ),
        )

    async def open_selection(
        self: HikvisionWebRTC,
        camera: LiveCameraSelection,
        scope: tuple[str, str],
        expires: tuple[float, float],
    ) -> WebRTCSession:
        opened.append(camera)
        return WebRTCSession(
            "fictional-peer", TurnCredentials("ephemeral", "fixture-secret")
        )

    async def wait_for_replies(count: int) -> None:
        async with asyncio.timeout(2):
            while len(calls) < count:
                await _SLEEP(0.005)

    monkeypatch.setattr(RecorderTransport, "handle_async_request", recorder)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(
        "app.hikvision.hikvision_webrtc.which", lambda _: "fixture-go2rtc"
    )
    monkeypatch.setattr(HikvisionWebRTC, "open", open_selection)
    await app.start()
    try:
        await app.process_update(make_update(app, "/cameras", 456))
        await asyncio.wait_for(agent.started.wait(), timeout=2)
        await app.process_update(make_update(app, "/start", 123))
        assert [(int(call["chat_id"]), call["text"]) for call in calls] == [
            (
                123,
                translate("commands.start")
                + "\n"
                + translate("commands.start.cameras"),
            )
        ]
        assert status_reads == 0 and camera_events.empty()
        agent.announce_ready()
        await wait_for_replies(2)
        listing = calls[-1]
        assert int(listing["chat_id"]) == 456
        assert listing["text"] == translate("hikvision.cameras.title")
        assert listing["parse_mode"] == "HTML" and listing["protect_content"] is True
        first, second = listing["reply_markup"]["inline_keyboard"]
        button = translate("hikvision.cameras.button")
        assert [first[0]["text"], second[0]["text"]] == [
            button.format(camera="Майстерня"),
            button.format(camera="Сад"),
        ]
        assert all(len(row) == 1 for row in (first, second))
        assert first[0]["url"].startswith(_ORIGIN + "/live/")
        assert second[0]["url"].startswith(_ORIGIN + "/live/")
        assert not opened and status_reads == 1

        path = second[0]["url"].removeprefix(_ORIGIN)
        headers = {
            **agent.forwarded_headers(_VIEWERS[0]),
            "X-Home-Notify-Playback": "1",
        }
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            assert (
                await client.post(path + "/session", headers=headers)
            ).status_code == 200
        assert opened == [LiveCameraSelection(3, "Сад")]

        statuses.update({2: "false", 3: "unknown", 4: "true"})
        await app.process_update(make_update(app, "/cameras", 123))
        await wait_for_replies(3)
        assert int(calls[-1]["chat_id"]) == 123
        (only_online,) = calls[-1]["reply_markup"]["inline_keyboard"]
        assert [item["text"] for item in only_online] == [button.format(camera="Ґанок")]
        assert status_reads == 2

        statuses[3] = "false"
        with monkeypatch.context() as playback:
            playback.setattr(HikvisionWebRTC, "open", real_open)
            async with httpx.AsyncClient(
                base_url=agent.local_origin, trust_env=False
            ) as client:
                assert (
                    await client.post(path + "/session", headers=headers)
                ).status_code == 503
        assert status_reads == 3 and not bridge_launches

        await app.process_update(make_update(app, "/cameras", 123, "group"))
        assert len(calls) == 3
        await app.process_update(make_update(app, "/cameras", 789))
        denied = calls[3:]
        assert {int(call["chat_id"]) for call in denied} == {123, 456}
        assert all(
            call["text"] == translate("access.rejected").format(user_id=789)
            for call in denied
        )
        assert all("reply_markup" not in call for call in denied)
        assert status_reads == 3
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_LIVE_BOT_CONFIG], indirect=True)
@pytest.mark.parametrize(
    ("online", "text_key"),
    [
        ("false", "hikvision.cameras.empty"),
        ("unknown", "hikvision.cameras.list_unavailable"),
        (None, "hikvision.cameras.list_unavailable"),
    ],
    ids=["offline", "unknown", "recorder-error"],
)
async def test_cameras_command_distinguishes_offline_from_failed_listing(
    bot_app: _BotApp,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
    online: str | None,
    text_key: str,
) -> None:
    app, calls, _ = bot_app

    async def recorder(
        self: RecorderTransport, request: httpx.Request
    ) -> httpx.Response:
        if request.url.path.endswith("/status"):
            if online is None:
                return httpx.Response(503)
            return httpx.Response(
                200,
                text=(
                    "<InputProxyChannelStatusList><InputProxyChannelStatus>"
                    f"<id>2</id><online>{online}</online></InputProxyChannelStatus>"
                    "</InputProxyChannelStatusList>"
                ),
            )
        assert request.url.path == "/ISAPI/ContentMgmt/InputProxy/channels"
        return httpx.Response(
            200,
            text=(
                "<InputProxyChannelList><InputProxyChannel><id>2</id>"
                "<name>Майстерня</name></InputProxyChannel></InputProxyChannelList>"
            ),
        )

    monkeypatch.setattr(RecorderTransport, "handle_async_request", recorder)
    monkeypatch.setattr(
        "app.hikvision.hikvision_webrtc.which", lambda _: "fixture-go2rtc"
    )
    await app.start()
    try:
        await app.process_update(make_update(app, "/cameras"))
        async with asyncio.timeout(2):
            while not calls:
                await _SLEEP(0.005)
        (reply,) = calls
        assert int(reply["chat_id"]) == 123 and reply["text"] == translate(text_key)
        assert "reply_markup" not in reply and camera_events.empty()
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bot_app", "text_key", "help_includes_cameras"),
    [
        (
            replace(_LIVE_BOT_CONFIG, hikvision=None),
            "hikvision.cameras.not_configured",
            False,
        ),
        (_BOT_CONFIG, "hikvision.viewer.live_unavailable", False),
        (_LIVE_BOT_CONFIG, "hikvision.viewer.live_unavailable", True),
    ],
    ids=["disabled", "no-turn", "bridge-unavailable"],
    indirect=["bot_app"],
)
async def test_cameras_command_handles_unconfigured_or_unavailable_viewer(
    bot_app: _BotApp,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
    text_key: str,
    help_includes_cameras: bool,
) -> None:
    app, calls, _ = bot_app
    monkeypatch.setattr("app.hikvision.hikvision_webrtc.which", lambda _: None)
    await app.start()
    try:
        await app.process_update(make_update(app, "/cameras"))
        async with asyncio.timeout(2):
            while not calls:
                await _SLEEP(0.005)
        (reply,) = calls
        assert int(reply["chat_id"]) == 123 and reply["text"] == translate(text_key)
        assert "reply_markup" not in reply and camera_events.empty()
        await app.process_update(make_update(app, "/start"))
        assert (
            translate("commands.start.cameras") in calls[-1]["text"]
        ) is help_includes_cameras
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second_name", "expires"),
    [("Workshop", False), ("Garden", True)],
    ids=["unique-names-restart", "same-name-expiry"],
)
async def test_camera_list_links_are_ready_on_cold_start_without_an_alert(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, second_name: str, expires: bool
) -> None:
    from app.hikvision.hikvision_live import LiveCameraSelection

    agent.ready = False
    reads: list[str] = []
    opened: list[LiveCameraSelection] = []
    steady = 1000.0
    channels = (
        "<InputProxyChannelList>"
        "<InputProxyChannel><id>2</id><name>Garden</name></InputProxyChannel>"
        f"<InputProxyChannel><id>3</id><name>{second_name}</name></InputProxyChannel>"
        "<InputProxyChannel><id>4</id><name>Garage</name></InputProxyChannel>"
        "</InputProxyChannelList>"
    )

    async def recorder(
        self: RecorderTransport, request: httpx.Request
    ) -> httpx.Response:
        path = request.url.path
        reads.append(path)
        if path.endswith("/status"):
            return httpx.Response(
                200,
                text=(
                    "<InputProxyChannelStatusList>"
                    "<InputProxyChannelStatus><id>4</id><online>false</online></InputProxyChannelStatus>"
                    "<InputProxyChannelStatus><id>3</id><online>true</online></InputProxyChannelStatus>"
                    "<InputProxyChannelStatus><id>2</id><online>true</online></InputProxyChannelStatus>"
                    "</InputProxyChannelStatusList>"
                ),
            )
        assert path == "/ISAPI/ContentMgmt/InputProxy/channels"
        return httpx.Response(200, text=channels)

    async def open_selection(
        self: HikvisionWebRTC,
        camera: LiveCameraSelection,
        scope: tuple[str, str],
        expires: tuple[float, float],
    ) -> WebRTCSession:
        assert scope[0] == _VIEWERS[0]
        assert expires[1] == steady + _LIVE_LINK_LIFETIME_SECONDS
        opened.append(camera)
        return WebRTCSession(
            "fictional-peer", TurnCredentials("ephemeral", "fixture-secret")
        )

    monkeypatch.setattr(RecorderTransport, "handle_async_request", recorder)
    monkeypatch.setattr(
        "app.hikvision.hikvision_webrtc.which", lambda _: "fixture-go2rtc"
    )
    monkeypatch.setattr("app.bot.hikvision_viewer.monotonic", lambda: steady)
    monkeypatch.setattr(HikvisionWebRTC, "open", open_selection)
    live = HikvisionWebRTC(
        "http://recorder.example.invalid",
        "fictional-reader",
        _RECORDER_PASSWORD,
        CloudflareTurn("fictional-id", "fictional-key"),
    )
    viewer = HikvisionViewer(_VIEWERS, webrtc=live)
    viewer.start()
    try:
        listing = asyncio.create_task(viewer.camera_links())
        async with asyncio.timeout(3):
            await agent.started.wait()
            assert not listing.done()
            agent.announce_ready()
            result = await listing
        assert result is not None and not result.all_offline
        assert [(link.channel, link.name) for link in result.links] == [
            (2, "Garden"),
            (3, second_name),
        ]
        assert reads.count("/ISAPI/ContentMgmt/InputProxy/channels/status") == 1
        assert not opened
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as http:
            playback = {"X-Home-Notify-Playback": "1"}
            outside = {
                **agent.forwarded_headers("unlisted@example.invalid"),
                **playback,
            }
            allowed = {**agent.forwarded_headers(_VIEWERS[0]), **playback}
            first_path, path = (link.url.removeprefix(_ORIGIN) for link in result.links)
            assert first_path != path
            assert (await http.get(path, headers=outside)).status_code == 403
            assert (
                await http.post(path + "/session", headers=outside)
            ).status_code == 403
            page = await http.get(path, headers=allowed)
            assert page.status_code == 200
            assert 'data-session-timeout-extra="10000"' in page.text
            assert not opened
            assert (
                await http.post(path + "/session", headers=allowed)
            ).status_code == 200
            assert (
                await http.post(first_path + "/session", headers=allowed)
            ).status_code == 200
            assert opened == [
                LiveCameraSelection(3, second_name),
                LiveCameraSelection(2, "Garden"),
            ]
            if expires:
                steady += _LIVE_LINK_LIFETIME_SECONDS
                assert (
                    await http.post(path + "/session", headers=allowed)
                ).status_code == 410
        if not expires:
            await viewer.stop()
            agent.ready = True
            viewer.start()
            await _wait_for_origin(viewer)
            async with httpx.AsyncClient(
                base_url=agent.local_origin, trust_env=False
            ) as restarted:
                allowed = {**agent.forwarded_headers(_VIEWERS[0]), **playback}
                assert (
                    await restarted.post(path + "/session", headers=allowed)
                ).status_code == 410
        assert len(opened) == 2
    finally:
        await viewer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_recordings", [False, True])
async def test_camera_listing_waits_for_config_check_and_tunnel_start(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch, with_recordings: bool
) -> None:
    from app.hikvision.hikvision_client import CameraAvailability

    agent.ready = False
    clock = asyncio.get_running_loop().time
    elapsed = 0.0
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: clock() + elapsed)
    original_spawn = asyncio.create_subprocess_exec
    waiting_for_tunnel = asyncio.Event()

    async def delayed_spawn(executable: str, *args: str, **kwargs: Any) -> Any:
        nonlocal elapsed
        if executable == agent.executable and args == ("config", "check"):
            elapsed += 4.6 if with_recordings else 3
        if executable == agent.executable and args[0] == "http" and with_recordings:
            elapsed += 1  # Process creation precedes ngrok's endpoint timeout.
        process = await original_spawn(executable, *args, **kwargs)
        if executable == agent.executable and args[0] == "http":
            assert process.stdout is not None
            readline = process.stdout.readline

            async def observe_read() -> bytes:
                waiting_for_tunnel.set()
                return await readline()

            monkeypatch.setattr(process.stdout, "readline", observe_read)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_spawn)
    live = Mock(spec=HikvisionWebRTC)
    live.camera_availability.return_value = CameraAvailability(())
    recordings = None
    if with_recordings:
        recordings = Mock(spec=HikvisionRecordings)

        async def probe_ffmpeg() -> None:
            nonlocal elapsed
            await _SLEEP(0)
            elapsed += 11.6  # Two FFmpeg launches plus two successful probes.

        recordings.start.side_effect = probe_ffmpeg
    viewer = HikvisionViewer(_VIEWERS, webrtc=live, recordings=recordings)
    viewer.start()
    try:
        listing = asyncio.create_task(viewer.camera_links())
        await asyncio.wait_for(waiting_for_tunnel.wait(), timeout=22)
        assert not listing.done()
        elapsed += 18.2 if with_recordings else 18
        # Let timers at the new monotonic time run before the agent announces its route.
        await _SLEEP(0.001)
        agent.announce_ready()
        result = await asyncio.wait_for(listing, timeout=2)
        assert result is not None and result.all_offline
        live.camera_availability.assert_awaited_once()
    finally:
        await viewer.stop()


@pytest.mark.asyncio
async def test_webrtc_routes_authorize_and_keep_event_camera_across_requests(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    monkeypatch.setattr("app.bot.hikvision_viewer.monotonic", lambda: now)

    def camera_for(event: CameraEvent) -> LiveCamera:
        return LiveCamera(
            event.channel_id, CameraSource(None, None, event.channel_name)
        )

    def open_live(
        camera: LiveCamera, scope: tuple[str, str], expires: tuple[float, float]
    ) -> WebRTCSession | LiveStatus:
        if camera.channel == 4:
            return LiveStatus.BUSY
        if camera.channel == 5:
            return LiveStatus.UNAVAILABLE
        return WebRTCSession(
            f"fixture-peer-{camera.channel}",
            TurnCredentials("ephemeral", "fixture-secret"),
        )

    webrtc = Mock(spec=HikvisionWebRTC)
    webrtc.camera_for.side_effect = camera_for
    webrtc.open.side_effect = open_live
    viewer = HikvisionViewer(_VIEWERS, webrtc=webrtc)
    viewer.start()
    try:
        await _wait_for_origin(viewer)
        paths: dict[int, str] = {}
        for channel in (2, 3, 4, 5):
            url = viewer.register_live(
                CameraEvent(channel, datetime.now(UTC), EventKind.INTRUSION, None)
            )
            assert url is not None
            paths[channel] = url.removeprefix(_ORIGIN)
        playback = {"X-Home-Notify-Playback": "1"}
        first, second = (
            {**agent.forwarded_headers(email), **playback} for email in _VIEWERS
        )
        outsider = {
            **agent.forwarded_headers("unlisted@example.invalid"),
            **playback,
        }
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            for method, suffix in (
                ("GET", ""),
                ("GET", "/player.js"),
                ("POST", "/session"),
                ("POST", "/session/fixture-peer-2/offer"),
                ("POST", "/session/fixture-peer-2/heartbeat"),
                ("DELETE", "/session/fixture-peer-2"),
            ):
                for headers in (playback, outsider):
                    response = await client.request(
                        method, paths[2] + suffix, headers=headers
                    )
                    assert response.status_code == 403
            webrtc.open.assert_not_called()
            webrtc.offer.assert_not_called()
            webrtc.heartbeat.assert_not_called()
            webrtc.close.assert_not_called()
            for channel, headers in ((2, first), (3, second), (2, second)):
                path = paths[channel]
                page = await client.get(path, headers=headers)
                assert page.status_code == 200
                assert path + "/player.js" in page.text
                session = await client.post(path + "/session", headers=headers)
                assert session.status_code == 200
                assert session.json()["id"] == f"fixture-peer-{channel}"
            busy = await client.post(paths[4] + "/session", headers=first)
            assert busy.status_code == 409
            failed_page = await client.get(paths[5], headers=first)
            assert failed_page.status_code == 200
            assert translate("hikvision.viewer.live_unavailable") in failed_page.text
            unavailable = await client.post(paths[5] + "/session", headers=first)
            assert unavailable.status_code == 503
            now = _LIVE_LINK_LIFETIME_SECONDS
            opens_before_expiry = webrtc.open.await_count
            assert (await client.get(paths[2], headers=first)).status_code == 410
            assert (
                await client.post(paths[2] + "/session", headers=first)
            ).status_code == 410
            assert webrtc.open.await_count == opens_before_expiry
            new_url = viewer.register_live(
                CameraEvent(3, datetime.now(UTC), EventKind.INTRUSION, None)
            )
            assert new_url is not None
            restart_path = new_url.removeprefix(_ORIGIN)
            assert (await client.get(restart_path, headers=first)).status_code == 200
    finally:
        await viewer.stop()

    viewer.start()
    try:
        await _wait_for_origin(viewer)
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            headers = {**agent.forwarded_headers(_VIEWERS[0]), **playback}
            assert (await client.get(restart_path, headers=headers)).status_code == 410
            assert (
                await client.post(restart_path + "/session", headers=headers)
            ).status_code == 410
    finally:
        await viewer.stop()


@pytest.mark.asyncio
async def test_restarted_viewer_denies_removed_account(agent: _Agent) -> None:
    original = HikvisionViewer(_VIEWERS)
    original.start()
    try:
        await _wait_for_origin(original)
        old_headers = agent.forwarded_headers(_VIEWERS[1])
    finally:
        await original.stop()
    revised = HikvisionViewer((_VIEWERS[0],))
    revised.start()
    try:
        await _wait_for_origin(revised)
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            for headers in (old_headers, agent.forwarded_headers(_VIEWERS[1])):
                assert (await client.get("/", headers=headers)).status_code == 403
            assert (
                await client.get("/", headers=agent.forwarded_headers(_VIEWERS[0]))
            ).status_code == 200
    finally:
        await revised.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["none", "timeouts", "launch"])
async def test_viewer_withdraws_access_while_agent_reconnects(
    agent: _Agent, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.bot.hikvision_viewer._RECONNECT_SECONDS", 0.01)
    viewer = HikvisionViewer(_VIEWERS)
    viewer.start()
    try:
        await _wait_for_origin(viewer)
        headers = agent.forwarded_headers(_VIEWERS[0])
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            previous = agent.agent
            agent.ready = False
            agent.started.clear()
            agent.launch_failures = int(failure == "launch")
            failed_restarts = 2 if failure == "timeouts" else 0
            if failed_restarts:
                monkeypatch.setattr("app.bot.hikvision_viewer._START_SECONDS", 0.05)
            agent.emit("failed to reconnect session")
            await asyncio.wait_for(agent.started.wait(), timeout=3)
            assert previous.returncode == -1
            assert agent.launch_failures == 0
            for _ in range(failed_restarts):
                previous = agent.agent
                agent.started.clear()
                await asyncio.wait_for(agent.started.wait(), timeout=0.5)
                assert previous.returncode == -1
            assert (await client.get("/", headers=headers)).status_code == 403
            agent.emit("client session established")
            assert (await client.get("/", headers=headers)).status_code == 403
            agent.announce_ready()
            await _wait_for_origin(viewer)
            assert (await client.get("/", headers=headers)).status_code == 200
    finally:
        await viewer.stop()


@pytest.mark.asyncio
async def test_viewer_retries_launch_error_after_initial_timeout(
    agent: _Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.bot.hikvision_viewer._START_SECONDS", 0.05)
    monkeypatch.setattr("app.bot.hikvision_viewer._RECONNECT_SECONDS", 0.01)
    agent.ready = False
    viewer = HikvisionViewer(_VIEWERS)
    viewer.start()
    try:
        await asyncio.wait_for(agent.started.wait(), timeout=2)
        original = agent.agent
        agent.launch_failures = 1
        agent.ready = True
        await _wait_for_origin(viewer)
        assert original.returncode == -1
        assert agent.launch_failures == 0
    finally:
        await viewer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["agent missing", "invalid configuration", "policy rejected", "policy timeout"],
)
@pytest.mark.parametrize("bot_app", [_BOT_CONFIG], indirect=True)
async def test_viewer_failure_keeps_application_and_camera_alerts_running(
    bot_app: _BotApp,
    agent: _Agent,
    failure: str,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app, calls, _ = bot_app
    if failure == "agent missing":
        monkeypatch.setattr("shutil.which", lambda name: None)
    else:
        agent.config_valid = failure != "invalid configuration"
        agent.ready = False
        agent.rejected = failure == "policy rejected"
        agent.report_error = failure in {"policy rejected", "policy timeout"}
    if failure == "policy timeout":
        monkeypatch.setattr(
            asyncio,
            "timeout",
            lambda seconds: _TIMEOUT(0.1 if seconds == 20 else seconds),
        )
    await app.start()
    try:
        viewer = app.bot_data["hikvision_viewer"]
        assert isinstance(viewer, HikvisionViewer)
        camera_events.put_nowait(
            CameraEvent(
                2, datetime(2026, 1, 1, tzinfo=UTC), EventKind.INTRUSION, "Entry"
            )
        )
        async with asyncio.timeout(3):
            while len(calls) < 2 or "remote viewing is unavailable" not in caplog.text:
                await _SLEEP(0.005)
        assert viewer.public_url is None
        assert [int(call["chat_id"]) for call in calls] == [123, 456]
        assert all(
            translate("hikvision.heading").format(camera="Entry") in call["text"]
            for call in calls
        )
        await app.process_update(make_update(app, "/start"))
        assert translate("commands.start") in calls[-1]["text"]
    finally:
        await app.stop()
    if agent.report_error:
        assert not agent.agent_dir.exists()
        assert "ERR_NGROK_334" in caplog.text
        assert _VIEWERS[0] not in caplog.text
    if failure == "policy timeout":
        assert "ngrok startup timed out" in caplog.text
        assert agent.agent.returncode == -1


@pytest.mark.asyncio
async def test_first_recording_can_recover_after_interrupted_write(
    tmp_path: Path,
) -> None:
    process = multiprocessing.get_context("spawn").Process(
        target=_interrupt_first_recording_write, args=(tmp_path,)
    )
    process.start()
    try:
        process.join(timeout=10)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
        process.close()

    base = tmp_path / HIKVISION_RECORDING_LINKS_FILENAME
    assert base.with_name(base.name + "-journal").is_file()
    with patch.object(HikvisionClient, "camera_sources", _recording_test_sources):
        await _register_recording_for_crash_test(tmp_path)
    with closing(sqlite3.connect(base)) as database:
        row = database.execute("SELECT count(*) FROM recording_links").fetchone()
    assert row == (1,)


async def _recording_test_sources(self: HikvisionClient) -> dict[int, CameraSource]:
    return {2: CameraSource("fixture-device", 1, "Entry")}


async def _register_recording_for_crash_test(directory: Path) -> None:
    config = _recording_config(directory).hikvision
    assert config is not None
    recordings = HikvisionRecordings(config, directory)
    with patch("app.bot.hikvision_recording.recording_ffmpeg", return_value=_FFMPEG):
        await recordings.start()
    try:
        await _SLEEP(0)
        event = CameraEvent(
            2, datetime.now(UTC) + timedelta(seconds=1), EventKind.INTRUSION, "Entry"
        )
        assert recordings.register(event) is not None
    finally:
        await recordings.stop()


def _interrupt_first_recording_write(directory: Path) -> None:
    base = directory / HIKVISION_RECORDING_LINKS_FILENAME
    journal = base.with_name(base.name + "-journal")

    def interrupt_when_journal_is_open() -> int:
        if journal.is_file() and journal.stat().st_size > 0:
            os._exit(0)
        return 0

    sqlite_connect = sqlite3.connect

    def connect(
        database: str | Path, *, timeout: float = 5.0, uri: bool = False
    ) -> sqlite3.Connection:
        connection = sqlite_connect(database, timeout=timeout, uri=uri)
        connection.set_progress_handler(interrupt_when_journal_is_open, 1)
        return connection

    with (
        patch.object(sqlite3, "connect", connect),
        patch.object(HikvisionClient, "camera_sources", _recording_test_sources),
    ):
        asyncio.run(_register_recording_for_crash_test(directory))
    raise AssertionError("The first recording write did not start.")


@pytest.mark.asyncio
@pytest.mark.parametrize("unreachable", [True, False])
async def test_next_event_refreshes_catalog_after_unavailable_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreachable: bool
) -> None:
    startup_complete = asyncio.Event()
    recovered = asyncio.Event()
    calls = 0

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        nonlocal calls
        calls += 1
        if unreachable and calls < 3:
            if calls == 2:
                startup_complete.set()
            raise HikvisionError("Temporary recorder failure.", status_code=503)
        if not unreachable and calls == 1:
            startup_complete.set()
            return {}
        recovered.set()
        return {2: CameraSource("fixture-device", 1, "Entry")}

    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr("app.bot.hikvision_recording._CATALOG_RETRY_SECONDS", 0)
    config = _recording_config(tmp_path).hikvision
    assert config is not None
    recordings = HikvisionRecordings(config, tmp_path)
    await recordings.start()
    try:
        await asyncio.wait_for(startup_complete.wait(), timeout=2)
        await _SLEEP(0)
        event = CameraEvent(
            2, datetime.now(UTC) + timedelta(seconds=1), EventKind.INTRUSION, "Entry"
        )
        assert recordings.register(event) is None
        await asyncio.wait_for(recovered.wait(), timeout=0.5)
        await _SLEEP(0)
        assert recordings.register(event) is not None
    finally:
        await recordings.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "archive_changed"),
    [
        (ArchiveFailure("search", "HTTP 503", 503), False),
        (ArchiveFailure("recording", "deadline"), False),
        (ArchiveFailure("download", "HTTP 503", 503), True),
        (
            ArchiveFailure("decode", "incomplete or oversized MP4", retryable=False),
            False,
        ),
        (
            ArchiveFailure(
                "search", "overlap", retryable=False, invalidates_recording=True
            ),
            False,
        ),
    ],
)
async def test_archive_failure_controls_when_the_recording_can_be_retried(
    tmp_path: Path,
    agent: _Agent,
    monkeypatch: pytest.MonkeyPatch,
    failure: ArchiveFailure,
    archive_changed: bool,
) -> None:
    checked = asyncio.Event()
    calls = 0
    catalog_calls = 0
    elapsed = 0.0
    loop = asyncio.get_running_loop()
    clock = loop.time
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        nonlocal catalog_calls
        catalog_calls += 1
        if catalog_calls == 2:
            raise HikvisionError("Temporary recorder failure.", status_code=503)
        checked.set()
        return {2: CameraSource("fixture-device", 1, "Entry")}

    async def recording(
        self: HikvisionArchive,
        occurred_at: datetime,
        *,
        track_id: int,
        confirm_segment: ConfirmRecording,
    ) -> ArchiveVideo | ArchiveFailure:
        nonlocal calls
        calls += 1
        if calls == 1 and failure.invalidates_recording:
            return failure
        segment = "fixture-b" if archive_changed and calls > 1 else "fixture-a"
        confirmation = await confirm_segment(
            ((segment, occurred_at + timedelta(seconds=16)),)
        )
        if isinstance(confirmation, ArchiveFailure):
            return confirmation
        assert confirmation
        return failure if calls == 1 else ArchiveVideo(b"fixture-mp4")

    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    monkeypatch.setattr(
        "app.bot.hikvision_recording.recording_end_at", lambda _: datetime.now(UTC)
    )
    monkeypatch.setattr("app.bot.hikvision_recording._CATALOG_RETRY_SECONDS", 0)
    config = _recording_config(tmp_path).hikvision
    assert config is not None
    viewer = HikvisionViewer(_VIEWERS, recordings=HikvisionRecordings(config, tmp_path))
    viewer.start()
    try:
        await _wait_for_origin(viewer)
        await asyncio.wait_for(checked.wait(), timeout=2)
        event = CameraEvent(
            2, datetime.now(UTC) + timedelta(seconds=1), EventKind.INTRUSION, "Entry"
        )
        url = viewer.register_recording(event)
        assert url is not None
        path = url.removeprefix(_ORIGIN)
        headers = agent.forwarded_headers(_VIEWERS[0])
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            first = await client.get(path + "/video.mp4", headers=headers)
            status = 503 if failure.retryable else 404
            assert first.status_code == status
            assert catalog_calls >= 3
            assert (await client.get(path, headers=headers)).status_code == status
            assert calls == 1
            elapsed += 10
            if not failure.retryable:
                assert (await client.get(path, headers=headers)).status_code == 404
                assert calls == 1
                elapsed += 120
            recovered = await client.get(path + "/video.mp4", headers=headers)
            rejected = archive_changed or failure.invalidates_recording
            assert recovered.status_code == (404 if rejected else 200)
            if not rejected:
                assert recovered.content == b"fixture-mp4"
            assert calls == 2
    finally:
        await viewer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seek_after_eviction", "ready_at", "expected_status"),
    [
        pytest.param(False, 75, 206, id="early-75s"),
        pytest.param(False, 63, 206, id="early-63s"),
        pytest.param(False, None, 503, id="early-unavailable"),
        pytest.param(True, 48, 206, id="seek"),
        pytest.param(True, None, 410, id="expired-in-queue"),
    ],
)
async def test_mp4_range_request_waits_for_recording_preparation(
    tmp_path: Path,
    agent: _Agent,
    monkeypatch: pytest.MonkeyPatch,
    seek_after_eviction: bool,
    ready_at: int | None,
    expected_status: int,
) -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0
    catalog_read = asyncio.Event()
    request_entered = asyncio.Event()
    frame_time_checked = asyncio.Event()
    rendering = asyncio.Event()
    finish_rendering = asyncio.Event()
    finish_fresh_jobs = asyncio.Event()
    fresh_jobs = 0
    opened = start + timedelta(seconds=1)
    clip = ArchiveVideo(b"fixture-mp4")
    reads = 0
    media = HikvisionRecordings.media

    class RecorderClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(start.timestamp() + elapsed, tz)

    def recording_end(event: datetime) -> datetime:
        frame_time_checked.set()
        return recording_end_at(event)

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        catalog_read.set()
        return {2: CameraSource("fixture-device", 1, "Entry")}

    async def recording(
        self: HikvisionArchive, occurred_at: datetime, **kwargs: Any
    ) -> ArchiveVideo | ArchiveFailure:
        nonlocal fresh_jobs, reads
        if occurred_at != opened:
            fresh_jobs += 1
            await finish_fresh_jobs.wait()
            return clip
        reads += 1
        if seek_after_eviction and reads == 1:
            return clip
        rendering.set()
        await finish_rendering.wait()
        if ready_at is None:
            return ArchiveFailure("recording", "deadline")
        return clip

    async def track_media(
        self: HikvisionRecordings, token: str
    ) -> ArchiveVideo | RecordingStatus:
        request_entered.set()
        return await media(self, token)

    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    monkeypatch.setattr(
        "app.bot.hikvision_recording.time", lambda: start.timestamp() + elapsed
    )
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    monkeypatch.setattr(HikvisionRecordings, "media", track_media)
    if not seek_after_eviction:
        monkeypatch.setattr("app.bot.hikvision_recording.datetime", RecorderClock)
        monkeypatch.setattr(
            "app.bot.hikvision_recording.recording_end_at", recording_end
        )
    config = _recording_config(tmp_path).hikvision
    assert config is not None
    viewer = HikvisionViewer(_VIEWERS, recordings=HikvisionRecordings(config, tmp_path))
    viewer.start()
    try:
        await _wait_for_origin(viewer)
        await asyncio.wait_for(catalog_read.wait(), timeout=2)
        url = viewer.register_recording(
            CameraEvent(2, opened, EventKind.INTRUSION, "Entry")
        )
        assert url is not None
        path = url.removeprefix(_ORIGIN)
        headers = agent.forwarded_headers(_VIEWERS[0])
        range_headers = {**headers, "Range": "bytes=0-1"}
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False, timeout=None
        ) as client:
            if seek_after_eviction:
                first = await client.get(path + "/video.mp4", headers=range_headers)
                assert first.status_code == 206
                assert reads == 1
                request_entered.clear()
                elapsed += 24 * 60 * 60 - 5 if expected_status == 410 else 121
                await _SLEEP(0.01)
                for offset in (1, 2):
                    occurred_at = start + timedelta(seconds=elapsed + offset)
                    fresh = viewer.register_recording(
                        CameraEvent(2, occurred_at, EventKind.INTRUSION, "Entry")
                    )
                    assert fresh is not None
                    fresh_path = fresh.removeprefix(_ORIGIN)
                    # Continue polling until the captured link can start its job.
                    async with asyncio.timeout(2):
                        while fresh_jobs < offset:
                            pending = await client.get(fresh_path, headers=headers)
                            assert pending.status_code == 202
                            await _SLEEP(0.01)
            else:
                elapsed = 1

            request = asyncio.create_task(
                client.get(path + "/video.mp4", headers=range_headers)
            )
            try:
                await asyncio.wait_for(request_entered.wait(), timeout=2)
                await _SLEEP(0.01)
                if expected_status == 410:
                    elapsed += 131
                elif seek_after_eviction:
                    elapsed += 85
                    await _SLEEP(0.01)
                    assert not request.done()
                    finish_fresh_jobs.set()
                    await asyncio.wait_for(rendering.wait(), timeout=2)
                    assert ready_at is not None
                    elapsed += ready_at
                else:
                    await asyncio.wait_for(frame_time_checked.wait(), timeout=2)
                    assert not rendering.is_set()
                    elapsed += 27
                    await asyncio.wait_for(rendering.wait(), timeout=2)
                    elapsed += (ready_at if ready_at is not None else 87) - 27
                await _SLEEP(0.01)
                finish_rendering.set()
                result = await asyncio.wait_for(request, timeout=2)
                assert result.status_code == expected_status
                if expected_status == 206:
                    assert result.content == b"fi"
                    assert result.headers["Content-Range"] == "bytes 0-1/11"
                else:
                    assert result.content == b""
            finally:
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
    finally:
        await viewer.stop()


@pytest.mark.asyncio
async def test_recordings_prepare_ready_links_in_order_and_share_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    first, second, seek, newcomer, fresh = (
        start + timedelta(seconds=offset) for offset in (1, 2, 3, 4, 100)
    )
    events = (first, second, seek, newcomer, fresh)
    now = start + timedelta(seconds=60)
    clock_offset = 0.0
    loop = asyncio.get_running_loop()
    clock = loop.time
    catalog_read = asyncio.Event()
    eligible = {event: asyncio.Event() for event in events}
    rendering = {event: asyncio.Event() for event in events}
    finish = {event: asyncio.Event() for event in events}
    reads: list[datetime] = []
    requests: list[asyncio.Task[ArchiveVideo | RecordingStatus]] = []
    clip = ArchiveVideo(b"fixture-mp4")

    class RecorderClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(now.timestamp(), tz)

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        catalog_read.set()
        return {2: CameraSource("fixture-device", 1, "Entry")}

    async def recording(
        self: HikvisionArchive, occurred_at: datetime, **kwargs: Any
    ) -> ArchiveVideo:
        reads.append(occurred_at)
        rendering[occurred_at].set()
        await finish[occurred_at].wait()
        return clip

    def recording_end(event: datetime) -> datetime:
        eligible[event].set()
        return recording_end_at(event)

    monkeypatch.setattr(loop, "time", lambda: clock() + clock_offset)
    monkeypatch.setattr("app.bot.hikvision_recording.time", start.timestamp)
    monkeypatch.setattr("app.bot.hikvision_recording.datetime", RecorderClock)
    monkeypatch.setattr("app.bot.hikvision_recording.recording_end_at", recording_end)
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    config = _recording_config(tmp_path).hikvision
    assert config is not None
    service = HikvisionRecordings(config, tmp_path)
    await service.start()
    try:
        async with asyncio.timeout(3):
            await catalog_read.wait()
            tokens = {}
            for event in events:
                token = service.register(
                    CameraEvent(2, event, EventKind.INTRUSION, "Entry")
                )
                assert token is not None
                tokens[event] = token

            for event in (fresh, first, second):
                requests.append(asyncio.create_task(service.media(tokens[event])))
                await eligible[event].wait()
                if event != fresh:
                    await rendering[event].wait()
            assert reads == [first, second]

            requests.append(asyncio.create_task(service.media(tokens[seek])))
            await eligible[seek].wait()
            requests.append(asyncio.create_task(service.media(tokens[seek])))
            requests.append(asyncio.create_task(service.media(tokens[newcomer])))
            await eligible[newcomer].wait()
            assert reads == [first, second]

            finish[first].set()
            await rendering[seek].wait()
            assert reads == [first, second, seek]
            finish[second].set()
            await rendering[newcomer].wait()
            assert reads == [first, second, seek, newcomer]
            finish[seek].set()
            finish[newcomer].set()

        # Simulate the wall clock moving 12 seconds back during the initial wait.
        now = recording_end_at(fresh) - timedelta(seconds=12)
        clock_offset += 68
        await _SLEEP(0.01)
        assert not rendering[fresh].is_set()
        now = recording_end_at(fresh)
        clock_offset += 13
        async with asyncio.timeout(3):
            await rendering[fresh].wait()
            finish[fresh].set()
            assert await asyncio.gather(*requests) == [clip] * len(requests)
        assert reads == [first, second, seek, newcomer, fresh]
    finally:
        await service.stop()
        await asyncio.gather(*requests, return_exceptions=True)


@pytest.mark.asyncio
async def test_recording_keeps_queue_position_after_the_range_request_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epoch = datetime(2026, 1, 1, tzinfo=UTC)
    elapsed = 0.0
    loop = asyncio.get_running_loop()
    clock = loop.time
    names = "ABCDEFGH"
    dates = {
        name: epoch + timedelta(seconds=index) for index, name in enumerate(names, 1)
    }
    by_date = {date: name for name, date in dates.items()}
    checking = {name: asyncio.Event() for name in names}
    started = {name: asyncio.Event() for name in names}
    finish = {name: asyncio.Event() for name in names}
    catalog_read = asyncio.Event()
    order: list[str] = []
    requests: dict[str, asyncio.Task[ArchiveVideo | RecordingStatus]] = {}
    tokens: dict[str, str] = {}
    clip = ArchiveVideo(b"fixture-mp4")

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        catalog_read.set()
        return {2: CameraSource("fixture-device", 1, "Entry")}

    def recording_end(event: datetime) -> datetime:
        checking[by_date[event]].set()
        return recording_end_at(event)

    async def recording(
        self: HikvisionArchive, occurred_at: datetime, **kwargs: Any
    ) -> ArchiveVideo:
        name = by_date[occurred_at]
        order.append(name)
        started[name].set()
        await finish[name].wait()
        return clip

    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    monkeypatch.setattr(
        "app.bot.hikvision_recording.time", lambda: epoch.timestamp() + elapsed
    )
    monkeypatch.setattr("app.bot.hikvision_recording.recording_end_at", recording_end)
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    config = _recording_config(tmp_path).hikvision
    assert config is not None
    service = HikvisionRecordings(config, tmp_path)
    await service.start()

    async def open_clip(name: str) -> None:
        requests[name] = asyncio.create_task(service.media(tokens[name]))
        await asyncio.wait_for(checking[name].wait(), 2)

    async def finish_pair(pair: str, next_pair: str) -> None:
        for name in pair:
            finish[name].set()
        for name in next_pair:
            await asyncio.wait_for(started[name].wait(), 2)

    try:
        await asyncio.wait_for(catalog_read.wait(), 2)
        for name, date in dates.items():
            token = service.register(CameraEvent(2, date, EventKind.INTRUSION, "Entry"))
            assert token is not None
            tokens[name] = token

        for name in "ABCDEFG":
            await open_clip(name)
        assert order == list("AB")
        elapsed = 40
        await open_clip("H")
        elapsed = 50
        await finish_pair("AB", "CD")
        elapsed = 100
        await finish_pair("CD", "EF")

        elapsed = 131
        assert await asyncio.wait_for(requests["G"], 2) is RecordingStatus.UNAVAILABLE
        assert await service.resolve(tokens["G"]) is RecordingStatus.WAITING
        elapsed = 150
        finish["E"].set()
        async with asyncio.timeout(2):
            while len(order) == 6:
                await _SLEEP(0.01)
        assert order == list("ABCDEFG")
        finish["F"].set()
        await asyncio.wait_for(started["H"].wait(), 2)
        assert order == list(names)
    finally:
        await service.stop()
        await asyncio.gather(*requests.values(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("original", "refreshed", "available"),
    [
        pytest.param(
            CameraSource("fixture-a", None, "Entry"),
            CameraSource("fixture-b", 1, "Entry"),
            False,
            id="conflicting-serial-without-initial-port",
        ),
        pytest.param(
            CameraSource(None, 1),
            CameraSource(None, 1),
            True,
            id="catalog-without-name",
        ),
        pytest.param(
            CameraSource(None, 1),
            CameraSource(None, 1, "Entry"),
            True,
            id="matching-name-on-refresh",
        ),
        pytest.param(
            CameraSource(None, 1),
            CameraSource(None, 1, "Other"),
            False,
            id="conflicting-name-on-refresh",
        ),
    ],
)
async def test_recording_links_compare_available_camera_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    original: CameraSource,
    refreshed: CameraSource,
    available: bool,
) -> None:
    opening = datetime(2026, 1, 1, tzinfo=UTC)
    catalog_read = asyncio.Event()
    archive_reads: list[tuple[datetime, int]] = []
    clip = ArchiveVideo(b"fixture-mp4")

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        if catalog_read.is_set():
            return {2: refreshed}
        catalog_read.set()
        return {2: original}

    async def recording(
        self: HikvisionArchive, occurred_at: datetime, *, track_id: int, **kwargs: Any
    ) -> ArchiveVideo:
        archive_reads.append((occurred_at, track_id))
        return clip

    monkeypatch.setattr("app.bot.hikvision_recording.time", lambda: opening.timestamp())
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    config = _recording_config(tmp_path).hikvision
    assert config is not None
    recordings = HikvisionRecordings(config, tmp_path)
    await recordings.start()
    try:
        await asyncio.wait_for(catalog_read.wait(), timeout=2)
        token = recordings.register(
            CameraEvent(2, opening, EventKind.INTRUSION, "Entry")
        )
        assert token is not None
        async with asyncio.timeout(2):
            result = await recordings.media(token)
        if available:
            assert result == clip
            assert archive_reads == [(opening, 201)]
        else:
            assert result is RecordingStatus.UNAVAILABLE
            assert not archive_reads
    finally:
        await recordings.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "redownload",
        "after-render",
        "search-conflict",
        "search-conflict-503",
        "rename-during-render",
        "rename-after-503",
    ],
)
async def test_recording_rejects_camera_change_during_archive_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    opening = datetime(2026, 1, 1, tzinfo=UTC)
    rename = scenario in {"rename-during-render", "rename-after-503"}
    search_conflict = scenario in {"search-conflict", "search-conflict-503"}
    initial_name = "Entry" if rename else None
    source: CameraSource | None = CameraSource(None, None, initial_name)
    original = CameraSource("fixture-original", 1, initial_name)
    downloads = 0
    initial_read = asyncio.Event()
    clip = ArchiveVideo(b"fixture-mp4")

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        if scenario == "search-conflict-503" and source is None:
            raise HikvisionError("Temporary recorder failure.", status_code=503)
        initial_read.set()
        return {2: source} if source is not None else {}

    async def recording(
        self: HikvisionArchive,
        occurred_at: datetime,
        *,
        track_id: int,
        confirm_segment: ConfirmRecording,
    ) -> ArchiveVideo | ArchiveFailure:
        nonlocal source, downloads
        assert (occurred_at, track_id) == (opening, 201)
        if await confirm_segment((("fixture-segment", opening),)) is not True:
            assert search_conflict
            return ArchiveFailure(
                "search",
                "recording evidence changed",
                retryable=False,
                invalidates_recording=True,
            )
        downloads += 1
        if rename:
            source = replace(original, name="Renamed")
            if scenario == "rename-after-503" and downloads == 1:
                return ArchiveFailure("download", "HTTP 503", 503)
            return clip
        if search_conflict:
            if downloads > 1:
                return clip
            source = None
            return ArchiveFailure(
                "search", "overlap", retryable=False, invalidates_recording=True
            )
        source = CameraSource("fixture-other", 1)
        if scenario == "redownload":
            decision = await confirm_segment((("fixture-segment", opening),))
            if isinstance(decision, ArchiveFailure):
                return decision
            assert decision
            downloads += 1
        return clip

    monkeypatch.setattr("app.bot.hikvision_recording.time", lambda: opening.timestamp())
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    config = _recording_config(tmp_path).hikvision
    assert config is not None

    service = HikvisionRecordings(config, tmp_path)
    await service.start()
    try:
        await asyncio.wait_for(initial_read.wait(), timeout=2)
        token = service.register(CameraEvent(2, opening, EventKind.INTRUSION, None))
        assert token is not None
    finally:
        await service.stop()

    source = original
    await service.start()
    try:
        if rename:
            first_result = (
                RecordingStatus.RETRY_LATER if scenario == "rename-after-503" else clip
            )
            assert await service.media(token) == first_result
            assert downloads == 1
        else:
            assert await service.media(token) is RecordingStatus.UNAVAILABLE
            assert downloads == 1
    finally:
        await service.stop()

    if rename or search_conflict:
        source = original if search_conflict else source
        restarted = HikvisionRecordings(config, tmp_path)
        await restarted.start()
        try:
            if search_conflict:
                assert await restarted.media(token) is RecordingStatus.UNAVAILABLE
                assert downloads == 1
            else:
                assert await restarted.media(token) == clip
                assert downloads == 2
        finally:
            await restarted.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("alternating_parts", [False, True])
async def test_recording_link_recovers_after_catalog_omits_a_known_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alternating_parts: bool
) -> None:
    opening = datetime(2026, 1, 1, tzinfo=UTC)
    catalog_ready = asyncio.Event()
    calls = 0
    left = ("fixture-earlier", opening + timedelta(seconds=14))
    right = ("fixture-later", opening + timedelta(seconds=33))
    catalogs = (
        ((left,), (right,), (left, right))
        if alternating_parts
        else ((left, right), (left,), (left, right))
    ) + ((left, (right[0], right[1] - timedelta(seconds=1))),)
    result = ArchiveVideo(b"fixture-complete")

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        catalog_ready.set()
        return {2: CameraSource("fixture-device", 1, "Entry")}

    async def recording(
        self: HikvisionArchive,
        occurred_at: datetime,
        *,
        track_id: int,
        confirm_segment: ConfirmRecording,
    ) -> ArchiveVideo | ArchiveFailure:
        nonlocal calls
        calls += 1
        assert (occurred_at, track_id) == (opening, 201)
        decision = await confirm_segment(catalogs[calls - 1])
        if isinstance(decision, ArchiveFailure):
            assert decision.awaiting_segment == (alternating_parts and calls == 2)
            return decision
        if not decision:
            return ArchiveFailure(
                "search",
                "recording evidence changed",
                retryable=False,
                invalidates_recording=True,
            )
        if calls == 1:
            return ArchiveFailure("download", "HTTP 503", 503)
        if calls == 2:
            return ArchiveVideo(b"fixture-partial", partial=True)
        return result

    monkeypatch.setattr("app.bot.hikvision_recording.time", lambda: opening.timestamp())
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    config = _recording_config(tmp_path).hikvision
    assert config is not None

    service = HikvisionRecordings(config, tmp_path)
    await service.start()
    try:
        await asyncio.wait_for(catalog_ready.wait(), timeout=2)
        token = service.register(CameraEvent(2, opening, EventKind.INTRUSION, "Entry"))
        assert token is not None
        assert await service.media(token) is RecordingStatus.RETRY_LATER
    finally:
        await service.stop()

    incomplete = (
        RecordingStatus.RETRY_LATER
        if alternating_parts
        else ArchiveVideo(b"fixture-partial", partial=True)
    )
    for expected in (incomplete, result):
        restarted = HikvisionRecordings(config, tmp_path)
        await restarted.start()
        try:
            assert await restarted.media(token) == expected
        finally:
            await restarted.stop()
    assert calls == 3

    # The previous release checks the exact table names and reads only the
    # original fingerprint/end pair when it verifies the first file.
    with (
        closing(
            sqlite3.connect(tmp_path / HIKVISION_RECORDING_LINKS_FILENAME)
        ) as previous,
        previous,
    ):
        assert set(
            previous.execute(
                "SELECT type, name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
            )
        ) == {
            ("table", "recording_links"),
            ("table", "recording_camera_evidence"),
            ("table", "recording_segments"),
        }
        left_end = left[1].isoformat(timespec="microseconds")
        assert (
            previous.execute(
                "SELECT 1 FROM recording_segments WHERE token = ? "
                "AND (fingerprint != ? OR archive_end > ?)",
                (token, left[0], left_end),
            ).fetchone()
            is None
        )
        assert (
            previous.execute(
                "UPDATE recording_segments SET archive_end = ? "
                "WHERE token = ? AND fingerprint = ? AND archive_end <= ?",
                (left_end, token, left[0], left_end),
            ).rowcount
            == 1
        )

    # Returning to the new release must still recognize a shortened neighbor.
    restarted = HikvisionRecordings(config, tmp_path)
    await restarted.start()
    try:
        assert await restarted.media(token) is RecordingStatus.UNAVAILABLE
    finally:
        await restarted.stop()
    assert calls == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("second_segment", ["fixture-a", "fixture-b"])
async def test_recording_preserves_segment_conflict_during_catalog_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_segment: str
) -> None:
    opening = datetime(2026, 1, 1, tzinfo=UTC)
    catalog_ready = asyncio.Event()
    catalog_outage = False
    attempts = 0
    downloads: list[str] = []
    clip = ArchiveVideo(b"fixture-mp4")
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        if catalog_outage:
            raise HikvisionError("Temporary recorder failure.", status_code=503)
        catalog_ready.set()
        return {2: CameraSource("fixture-device", 1, "Entry")}

    async def recording(
        self: HikvisionArchive,
        occurred_at: datetime,
        *,
        track_id: int,
        confirm_segment: ConfirmRecording,
    ) -> ArchiveVideo | ArchiveFailure:
        nonlocal attempts, catalog_outage
        attempts += 1
        assert (occurred_at, track_id) == (opening, 201)
        segment = second_segment if attempts == 2 else "fixture-a"
        catalog_outage = attempts == 2
        try:
            decision = await confirm_segment(
                ((segment, opening + timedelta(seconds=12)),)
            )
        finally:
            catalog_outage = False
        if isinstance(decision, ArchiveFailure):
            return decision
        if not decision:
            return ArchiveFailure(
                "search",
                "recording evidence changed",
                retryable=False,
                invalidates_recording=True,
            )
        downloads.append(segment)
        return ArchiveFailure("download", "HTTP 503", 503) if attempts == 1 else clip

    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    monkeypatch.setattr("app.bot.hikvision_recording.time", lambda: opening.timestamp())
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    config = _recording_config(tmp_path).hikvision
    assert config is not None

    service = HikvisionRecordings(config, tmp_path)
    await service.start()
    try:
        await asyncio.wait_for(catalog_ready.wait(), timeout=2)
        token = service.register(CameraEvent(2, opening, EventKind.INTRUSION, "Entry"))
        assert token is not None
        assert await service.media(token) is RecordingStatus.RETRY_LATER
        elapsed += 6
        await _SLEEP(0.01)
        second_result = await service.media(token)
        assert downloads == ["fixture-a"]
    finally:
        await service.stop()

    restarted = HikvisionRecordings(config, tmp_path)
    await restarted.start()
    try:
        result = await restarted.media(token)
        if second_segment == "fixture-a":
            assert second_result is RecordingStatus.RETRY_LATER
            assert result == clip
            assert downloads == ["fixture-a", "fixture-a"]
        else:
            assert result is RecordingStatus.UNAVAILABLE
            assert second_result is RecordingStatus.UNAVAILABLE
            assert downloads == ["fixture-a"]
    finally:
        await restarted.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "original, changed, learned, archive_fails, result",
    [
        pytest.param(
            CameraSource(None, None, "Entry"),
            CameraSource("fixture-other", 1),
            None,
            False,
            RecordingStatus.RETRY_LATER,
            id="original-name-is-missing",
        ),
        pytest.param(
            CameraSource(None, 1, "Entry"),
            CameraSource("fixture-other", 1),
            None,
            False,
            RecordingStatus.RETRY_LATER,
            id="new-serial-without-original-name",
        ),
        pytest.param(
            CameraSource(None, None),
            None,
            None,
            True,
            RecordingStatus.RETRY_LATER,
            id="original-channel-is-missing",
        ),
        pytest.param(
            CameraSource("fixture-original", 1, "Entry"),
            CameraSource("fixture-original", 1, "Renamed"),
            None,
            True,
            ArchiveVideo(b"fixture-mp4"),
            id="confirmed-camera-is-renamed",
        ),
        pytest.param(
            CameraSource("fixture-original", 1, "Entry"),
            CameraSource("fixture-original", 1, "Renamed"),
            None,
            False,
            ArchiveVideo(b"fixture-mp4"),
            id="pending-camera-is-renamed",
        ),
        pytest.param(
            CameraSource(None, 1),
            CameraSource(None, 1, "Other"),
            CameraSource(None, 1, "Entry"),
            False,
            RecordingStatus.UNAVAILABLE,
            id="keeps-camera-name-verified-on-recovery",
        ),
    ],
)
async def test_recording_rechecks_original_camera_after_catalog_outage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    original: CameraSource,
    changed: CameraSource | None,
    learned: CameraSource | None,
    archive_fails: bool,
    result: ArchiveVideo | RecordingStatus,
) -> None:
    opening = datetime(2026, 1, 1, tzinfo=UTC)
    initial_read = asyncio.Event()
    source: CameraSource | None = original
    catalog_override: CameraSource | None = None
    outage = False
    reads: list[tuple[datetime, int]] = []
    clip = ArchiveVideo(b"fixture-mp4")
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        nonlocal catalog_override
        if outage:
            raise HikvisionError("Temporary recorder failure.", status_code=503)
        initial_read.set()
        if catalog_override is not None:
            latest, catalog_override = catalog_override, None
            return {2: latest}
        return {2: source} if source is not None else {}

    async def recording(
        self: HikvisionArchive,
        occurred_at: datetime,
        *,
        track_id: int,
        confirm_segment: ConfirmRecording,
    ) -> ArchiveVideo | ArchiveFailure:
        reads.append((occurred_at, track_id))
        assert await confirm_segment((("fixture-segment", occurred_at),)) is True
        return ArchiveFailure("download", "HTTP 503", 503) if archive_fails else clip

    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    monkeypatch.setattr("app.bot.hikvision_recording.time", lambda: opening.timestamp())
    monkeypatch.setattr("app.bot.hikvision_recording._CATALOG_RETRY_SECONDS", 0)
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    config = _recording_config(tmp_path).hikvision
    assert config is not None

    first = HikvisionRecordings(config, tmp_path)
    await first.start()
    try:
        await asyncio.wait_for(initial_read.wait(), timeout=2)
        outage = True
        token = first.register(
            CameraEvent(2, opening, EventKind.INTRUSION, original.name)
        )
        assert token is not None
        assert await first.media(token) is RecordingStatus.RETRY_LATER
        assert not reads
    finally:
        await first.stop()

    outage = False
    source = original if archive_fails else changed
    initial_read.clear()
    second = HikvisionRecordings(config, tmp_path)
    await second.start()
    try:
        await asyncio.wait_for(initial_read.wait(), timeout=2)
        catalog_override = learned
        if archive_fails:
            assert await second.media(token) is RecordingStatus.RETRY_LATER
            assert reads == [(opening, 201)]
            archive_fails = False
            source = changed
            elapsed += 6
            await _SLEEP(0.01)
        previous_reads = len(reads)
        assert await second.media(token) == result
        if result is RecordingStatus.UNAVAILABLE:
            assert not reads
            return
        if result is RecordingStatus.RETRY_LATER:
            assert len(reads) == previous_reads
            source = original
            elapsed += 6
            await _SLEEP(0.01)
            assert await second.media(token) == clip
        assert reads[-1] == (opening, 201)
    finally:
        await second.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_recording_config], indirect=True)
@pytest.mark.parametrize(
    "restart, replacement, missing, original_port",
    [
        pytest.param(False, None, None, 1, id="same-process"),
        pytest.param(True, None, None, 1, id="restart"),
        pytest.param(True, "on-restart", None, 1, id="replacement-after-restart"),
        pytest.param(True, None, "serial", 1, id="missing-serial"),
        pytest.param(True, None, "port", 1, id="missing-port"),
        pytest.param(True, None, "channel", 1, id="missing-channel"),
        pytest.param(True, None, "serial", None, id="missing-only-known-serial"),
        pytest.param(
            True, "after-archive-error", None, None, id="preserve-partial-identity"
        ),
    ],
)
async def test_issued_recording_link_recovers_after_catalog_outage(
    bot_app: _BotApp,
    tmp_path: Path,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
    restart: bool,
    replacement: str | None,
    missing: str | None,
    original_port: int | None,
) -> None:
    app, calls, _ = bot_app
    opening = datetime(2026, 1, 1, tzinfo=UTC)
    original = CameraSource("fixture-original-camera", original_port, "Entry")
    source: CameraSource | None = original
    catalog_errors = 0
    recorder_available = True
    reads: list[tuple[datetime, int]] = []
    clip = ArchiveVideo(b"fixture-mp4")

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        nonlocal catalog_errors
        if not recorder_available:
            catalog_errors += 1
            raise HikvisionError("Temporary recorder failure.", status_code=503)
        return {2: source} if source is not None else {}

    async def recording(
        self: HikvisionArchive, occurred_at: datetime, *, track_id: int, **kwargs: Any
    ) -> ArchiveVideo | ArchiveFailure:
        reads.append((occurred_at, track_id))
        if replacement == "after-archive-error" and len(reads) == 1:
            return ArchiveFailure("recording", "HTTP 503", 503)
        return clip

    async def open_link(path: str) -> int:
        headers = agent.forwarded_headers(_VIEWERS[0])
        async with (
            httpx.AsyncClient(base_url=agent.local_origin, trust_env=False) as client,
            asyncio.timeout(3),
        ):
            while True:
                page = await client.get(path, headers=headers)
                if page.status_code != 202:
                    return page.status_code
                await _SLEEP(0.005)

    monkeypatch.setattr("app.bot.hikvision_recording.time", lambda: opening.timestamp())
    monkeypatch.setattr("app.bot.hikvision_recording._CATALOG_RETRY_SECONDS", 0)
    monkeypatch.setattr("app.bot.hikvision_recording._RETRY_ARCHIVE_SECONDS", 0.15)
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)

    viewer = app.bot_data["hikvision_viewer"]
    restarted: HikvisionViewer | None = None
    await app.start()
    try:
        await _wait_for_origin(viewer)
        recorder_available = False
        camera_events.put_nowait(CameraEvent(2, opening, EventKind.INTRUSION, "Entry"))
        async with asyncio.timeout(3):
            while len(calls) < 2:
                await _SLEEP(0.005)
        first_url = calls[0]["reply_markup"]["inline_keyboard"][0][0]["url"]
        path = first_url.removeprefix(_ORIGIN)
        assert await open_link(path) == 503
        assert catalog_errors == 2
        assert not reads

        recorder_available = True
        if replacement == "on-restart":
            source = CameraSource("fixture-replacement-camera", 1, "Entry")
        elif missing == "serial":
            source = replace(original, serial=None)
        elif missing == "port":
            source = replace(original, port=None)
        elif missing == "channel":
            source = None
        if restart:
            await app.stop()
            config = _recording_config(tmp_path).hikvision
            assert config is not None
            restarted = HikvisionViewer(
                _VIEWERS, recordings=HikvisionRecordings(config, tmp_path)
            )
            restarted.start()
            await _wait_for_origin(restarted)
        else:
            await _SLEEP(0.16)

        if missing is not None:
            assert await open_link(path) == 503
            assert not reads
            source = original
            await _SLEEP(0.16)
        if replacement == "after-archive-error":
            assert await open_link(path) == 503
            source = CameraSource("fixture-replacement-camera", None, "Other")
            await _SLEEP(0.16)
        assert await open_link(path) == (404 if replacement is not None else 200)
        assert reads == ([] if replacement == "on-restart" else [(opening, 201)])
        if replacement is None:
            async with httpx.AsyncClient(
                base_url=agent.local_origin, trust_env=False
            ) as client:
                media = await client.get(
                    path + "/video.mp4", headers=agent.forwarded_headers(_VIEWERS[0])
                )
            assert media.status_code == 200
            assert media.content == clip.mp4
    finally:
        if restarted is not None:
            await restarted.stop()
        if app.running:
            await app.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bot_app", [partial(_recording_config, turn=_TURN_CONFIG)], indirect=True
)
@pytest.mark.parametrize(
    ("hall_serial", "hall_port", "serial_on_refresh"),
    [
        pytest.param("fixture-device-3", 1, False, id="with-serial"),
        pytest.param(None, 1, False, id="without-serial"),
        pytest.param(None, None, False, id="without-source-identity"),
        pytest.param(None, 1, True, id="serial-on-refresh"),
    ],
)
async def test_recording_links_survive_grouped_events_media_and_restart(
    bot_app: _BotApp,
    tmp_path: Path,
    agent: _Agent,
    camera_events: asyncio.Queue[CameraEvent],
    monkeypatch: pytest.MonkeyPatch,
    hall_serial: str | None,
    hall_port: int | None,
    serial_on_refresh: bool,
) -> None:
    app, calls, _ = bot_app
    recorder_cameras = {
        2: CameraSource("fixture-device-2", 1, "Entry"),
        3: CameraSource(hall_serial, hall_port, "Hall"),
    }
    opening = datetime(2026, 1, 1, tzinfo=UTC)
    clock = [opening.timestamp() - 1]
    reads: list[tuple[datetime, int]] = []
    release_catalog = asyncio.Event()
    catalog_read = asyncio.Event()
    show_collage = asyncio.Event()
    prepare_clip = asyncio.Event()
    transport = HTTPXRequest.do_request

    async def catalog(
        self: RecorderTransport, request: httpx.Request
    ) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/ISAPI/ContentMgmt/InputProxy/channels"
        await release_catalog.wait()
        channels = []
        for number, source in recorder_cameras.items():
            serial = (
                f"<serialNumber>{source.serial}</serialNumber>"
                if source.serial is not None
                else "<deviceID/>"
            )
            port = (
                f"<srcInputPort>{source.port}</srcInputPort>"
                if source.port is not None
                else ""
            )
            channels.append(
                f"<InputProxyChannel><id>{number}</id><name>{source.name}</name>"
                f"<sourceInputPortDescriptor>{serial}{port}"
                "</sourceInputPortDescriptor></InputProxyChannel>"
            )
        catalog_read.set()
        return httpx.Response(
            200,
            text=f"<InputProxyChannelList>{''.join(channels)}</InputProxyChannelList>",
        )

    async def recording(
        self: HikvisionArchive, occurred_at: datetime, *, track_id: int, **kwargs: Any
    ) -> ArchiveVideo:
        reads.append((occurred_at, track_id))
        await prepare_clip.wait()
        return ArchiveVideo(b"mp4-fixture-bytes")

    async def collage(
        self: HikvisionArchive, occurred_at: datetime, *, track_id: int
    ) -> ArchiveCollage | ArchiveFailure:
        if (occurred_at, track_id) not in {
            (opening, 301),
            (opening + timedelta(seconds=10), 301),
            (opening + timedelta(seconds=10), 201),
        }:
            return ArchiveFailure("search", "no confirmed frame", retryable=False)
        await show_collage.wait()
        return ArchiveCollage(b"fixture-jpeg", (occurred_at,))

    async def request(
        self: HTTPXRequest,
        url: str,
        method: str,
        request_data: Any = None,
        **kwargs: Any,
    ) -> tuple[int, bytes]:
        operation = url.rsplit("/", 1)[-1]
        if operation in {"editMessageMedia", "editMessageCaption"}:
            params = {**request_data.parameters, "operation": operation}
            calls.append(params)
            result = {
                "message_id": params["message_id"],
                "date": 1,
                "chat": {"id": int(params["chat_id"]), "type": "private"},
            }
            return 200, json.dumps({"ok": True, "result": result}).encode()
        return await transport(self, url, method, request_data, **kwargs)

    def url(call: dict[str, Any]) -> str:
        keyboard = call["reply_markup"]["inline_keyboard"]
        assert len(keyboard) == 1
        assert keyboard[0][0]["text"] == translate("hikvision.viewer.recording")
        return str(keyboard[0][0]["url"])

    def live_url(call: dict[str, Any]) -> str:
        buttons = call["reply_markup"]["inline_keyboard"][0]
        assert [button["text"] for button in buttons] == [
            translate("hikvision.viewer.recording"),
            translate("hikvision.viewer.live"),
        ]
        return str(buttons[1]["url"])

    async def open_live(
        self: HikvisionWebRTC,
        camera: LiveCamera,
        scope: tuple[str, str],
        expires: tuple[float, float],
    ) -> WebRTCSession:
        return WebRTCSession(
            f"fixture-peer-{camera.channel}",
            TurnCredentials("ephemeral", "fixture-secret"),
        )

    async def wait_calls(count: int) -> None:
        async with asyncio.timeout(3):
            while len(calls) < count:
                await _SLEEP(0.005)

    def event(channel: int, offset: int, name: str | None) -> CameraEvent:
        kind = EventKind.INTRUSION if offset == 0 else EventKind.LINE_CROSSING
        return CameraEvent(channel, opening + timedelta(seconds=offset), kind, name)

    def send_event(channel: int, offset: int, name: str | None) -> None:
        clock[0] = max(clock[0], opening.timestamp() + offset + 0.5)
        camera_events.put_nowait(event(channel, offset, name))

    async def ready(
        client: httpx.AsyncClient, path: str, headers: dict[str, str]
    ) -> httpx.Response:
        async with asyncio.timeout(3):
            while True:
                response = await client.get(path, headers=headers)
                if response.status_code != 202:
                    return response
                await _SLEEP(0.005)

    monkeypatch.setattr("app.bot.hikvision_recording.time", lambda: clock[0])
    monkeypatch.setattr(
        "app.hikvision.hikvision_webrtc.which", lambda _: "fictional-go2rtc"
    )
    monkeypatch.setattr(HikvisionWebRTC, "open", open_live)
    monkeypatch.setattr("app.bot.hikvision_monitor.which", lambda _: "fictional-ffmpeg")
    monkeypatch.setattr(RecorderTransport, "handle_async_request", catalog)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
    monkeypatch.setattr(HikvisionArchive, "collage", collage)
    monkeypatch.setattr(HTTPXRequest, "do_request", request)

    await app.start()
    try:
        await _wait_for_origin(app.bot_data["hikvision_viewer"])
        send_event(4, -20, "Other")
        await wait_calls(2)
        assert all("reply_markup" not in call for call in calls)
        release_catalog.set()
        async with asyncio.timeout(3):
            await catalog_read.wait()
            viewer = app.bot_data["hikvision_viewer"]
            assert isinstance(viewer, HikvisionViewer)
            while viewer.register_live(event(3, 0, "Hall")) is None:
                await _SLEEP(0.005)
        if serial_on_refresh:
            recorder_cameras[3] = CameraSource("fixture-device-3", 1, "Hall")
        send_event(3, 0, "Hall")
        await wait_calls(4)
        first = url(calls[2])
        assert first == url(calls[3])
        first_live = live_url(calls[2])
        assert first_live == live_url(calls[3])
        assert {call["chat_id"] for call in calls[2:4]} == {123, 456}
        send_event(3, 2, "Hall")
        await wait_calls(6)
        assert {url(call) for call in calls[4:6]} == {first}
        assert {live_url(call) for call in calls[4:6]} == {first_live}
        send_event(3, 10, "Hall")
        await wait_calls(8)
        later = url(calls[6])
        later_live = live_url(calls[6])
        assert later_live != first_live and live_url(calls[7]) == later_live
        assert later != first and url(calls[7]) == later
        send_event(2, 10, None)
        await wait_calls(10)
        other = url(calls[8])
        other_live = live_url(calls[8])
        assert other_live not in {first_live, later_live}
        assert live_url(calls[9]) == other_live
        assert other not in {first, later} and url(calls[9]) == other
        assert not reads
        show_collage.set()
        await wait_calls(16)
        media = [call for call in calls if call.get("operation") == "editMessageMedia"]
        assert len(media) == 6
        assert {(url(call), live_url(call)) for call in media} == {
            (first, first_live),
            (later, later_live),
            (other, other_live),
        }
        send_event(3, 12, "Hall")
        await wait_calls(18)
        assert {url(call) for call in calls[-2:]} == {later}
        assert {live_url(call) for call in calls[-2:]} == {later_live}
        assert all(call["operation"] == "editMessageCaption" for call in calls[-2:])
        path = first.removeprefix(_ORIGIN)
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            assert (
                await client.get(path + "/video.mp4", headers={"Range": "bytes=0-1"})
            ).status_code == 403
            headers = agent.forwarded_headers(_VIEWERS[0])
            playback_headers = {**headers, "X-Home-Notify-Playback": "1"}
            for link, channel in ((first_live, 3), (later_live, 3), (other_live, 2)):
                live_path = link.removeprefix(_ORIGIN)
                live_page = await client.get(live_path, headers=headers)
                assert live_page.status_code == 200
                session = await client.post(
                    live_path + "/session", headers=playback_headers
                )
                assert session.status_code == 200
                assert session.json()["id"] == f"fixture-peer-{channel}"
            pending = await client.get(path, headers=headers)
            assert pending.status_code == 202
            assert 'http-equiv="refresh"' in pending.text
            assert translate("hikvision.viewer.recording_waiting") in pending.text
            assert (await client.get(path, headers=headers)).status_code == 202
            prepare_clip.set()
            page = await ready(client, path, headers)
            assert page.status_code == 200 and "video.mp4" in page.text
            partial = await client.get(
                path + "/video.mp4", headers={**headers, "Range": "bytes=0-1"}
            )
            assert partial.status_code == 206 and partial.content == b"mp"
            assert partial.headers["Content-Range"] == "bytes 0-1/17"
            assert partial.headers["Cache-Control"] == "no-store"
            for range_header in ("bytes=-0", "Bytes=-0"):
                invalid = await client.get(
                    path + "/video.mp4", headers={**headers, "Range": range_header}
                )
                assert (
                    invalid.status_code == 416
                    and invalid.headers["Content-Range"] == "bytes */17"
                )
            assert reads == [(opening, 301)]
            for link in (later, other):
                assert (
                    await ready(client, link.removeprefix(_ORIGIN), headers)
                ).status_code == 200
            seek = await client.get(
                path + "/video.mp4",
                headers={
                    **headers,
                    "Range": "bytes=4-10",
                    "If-Range": partial.headers["ETag"],
                },
            )
            assert seek.status_code == 206 and seek.content == b"fixture"
            assert reads[-1] == (opening, 301) and len(reads) == 4

            # Same recorder channel, with a delayed alert from before the official catalogue.
            send_event(2, -30, "Prior camera")
            await wait_calls(20)
            missing = await ready(client, url(calls[-1]).removeprefix(_ORIGIN), headers)
            assert missing.status_code == 404
            assert len(reads) == 4
            send_event(2, 33, "Prior camera")
            await wait_calls(22)
            conflicting = await ready(
                client, url(calls[-1]).removeprefix(_ORIGIN), headers
            )
            assert conflicting.status_code == 404
            assert len(reads) == 4

            # The record timestamp may lead the host clock even for a fresh event.
            clock[0] = opening.timestamp() + 48
            camera_events.put_nowait(event(2, 49, "Entry"))
            await wait_calls(24)
            ahead = await ready(client, url(calls[-1]).removeprefix(_ORIGIN), headers)
            assert ahead.status_code == 200
            assert reads[-1] == (opening + timedelta(seconds=49), 201)
    finally:
        await app.stop()

    restarted_config = _recording_config(tmp_path).hikvision
    assert restarted_config is not None
    if hall_serial is None:
        # Previously issued links can still play if the catalog now has a serial.
        recorder_cameras[3] = CameraSource("fixture-device-3", 1, "Hall")
    viewer = HikvisionViewer(
        _VIEWERS, recordings=HikvisionRecordings(restarted_config, tmp_path)
    )
    viewer.start()
    try:
        await _wait_for_origin(viewer)
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            headers = agent.forwarded_headers(_VIEWERS[1])
            assert (await ready(client, path, headers)).status_code == 200
            assert reads[-1] == (opening, 301) and len(reads) == 6
            assert (
                await ready(client, other.removeprefix(_ORIGIN), headers)
            ).status_code == 200
            assert reads[-1] == (opening + timedelta(seconds=10), 201)
            if hall_serial is not None or serial_on_refresh:
                recorder_cameras[3] = CameraSource(
                    "fixture-replacement-3", 1, "Replacement"
                )
                unavailable = await ready(client, later.removeprefix(_ORIGIN), headers)
                assert unavailable.status_code == 404
                assert (
                    translate("hikvision.viewer.recording_unavailable")
                    in unavailable.text
                )
            clock[0] += 24 * 60 * 60
            expired = await client.get(path, headers=headers)
            assert expired.status_code == 410
            assert translate("hikvision.viewer.link_expired") in expired.text
            assert (
                await client.get(path + "/video.mp4", headers=headers)
            ).status_code == 410
    finally:
        await viewer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_app", [_LIVE_BOT_CONFIG], indirect=True)
async def test_webrtc_button_and_media_requests_use_the_same_protected_camera(
    bot_app: _BotApp,
    camera_events: asyncio.Queue[CameraEvent],
    agent: _Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application, calls, _ = bot_app
    fixed_time = 1000.0
    steady = 2000.0
    opened: list[tuple[int, tuple[str, str]]] = []
    session = WebRTCSession(
        "fictional-peer", TurnCredentials("ephemeral", "fixture-secret"), 1185
    )

    async def start(self: HikvisionWebRTC) -> None:
        pass

    def camera_for(self: HikvisionWebRTC, event: CameraEvent) -> LiveCamera:
        return LiveCamera(event.channel_id, CameraSource("fixture-camera", 1, "Entry"))

    async def open_live(
        self: HikvisionWebRTC,
        camera: LiveCamera,
        scope: tuple[str, str],
        expires: tuple[float, float],
    ) -> WebRTCSession:
        assert expires == (
            fixed_time + _LIVE_LINK_LIFETIME_SECONDS,
            steady + _LIVE_LINK_LIFETIME_SECONDS,
        )
        opened.append((camera.channel, scope))
        return session

    async def offer(
        self: HikvisionWebRTC, identifier: str, scope: tuple[str, str], sdp: str
    ) -> str | None:
        assert (identifier, scope) == (session.identifier, opened[0][1])
        assert sdp == "v=0\r\na=recvonly\r\n"
        return "v=0\r\na=sendonly\r\n"

    monkeypatch.setattr("app.bot.hikvision_viewer.time", lambda: fixed_time)
    monkeypatch.setattr("app.bot.hikvision_viewer.monotonic", lambda: steady)
    monkeypatch.setattr(HikvisionWebRTC, "start", start)
    monkeypatch.setattr(HikvisionWebRTC, "camera_for", camera_for)
    monkeypatch.setattr(HikvisionWebRTC, "open", open_live)
    monkeypatch.setattr(HikvisionWebRTC, "offer", offer)
    await application.start()
    try:
        await _wait_for_origin(application.bot_data["hikvision_viewer"])
        camera_events.put_nowait(
            CameraEvent(2, datetime.now(UTC), EventKind.INTRUSION, "Entry")
        )
        async with asyncio.timeout(3):
            while len(calls) < 2:
                await _SLEEP(0.005)
        buttons = [call["reply_markup"]["inline_keyboard"][0] for call in calls[:2]]
        assert buttons[0] == buttons[1]
        assert buttons[0][0]["text"] == translate("hikvision.viewer.live")
        path = buttons[0][0]["url"].removeprefix(_ORIGIN)
        forwarded = agent.forwarded_headers(_VIEWERS[0])
        authorized = {**forwarded, "X-Home-Notify-Playback": "1"}
        negotiation = path + "/session/fictional-peer/offer"
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            assert (await client.get(path + "/player.js")).status_code == 403
            assert (await client.post(path + "/session")).status_code == 403
            assert (
                await client.post(path + "/session", headers=forwarded)
            ).status_code == 403
            assert not opened
            page = await client.get(path, headers=forwarded)
            assert page.status_code == 200
            assert translate("hikvision.viewer.live_starting") in page.text
            js = await client.get(path + "/player.js", headers=forwarded)
            assert js.status_code == 200 and "RTCPeerConnection" in js.text
            issued = await client.post(path + "/session", headers=authorized)
            assert issued.status_code == 200
            assert issued.headers["Cache-Control"] == "no-store"
            assert issued.json() == {
                "id": session.identifier,
                "iceServers": [session.turn.ice_server()],
                "renewAfterSeconds": 1185,
            }
            assert opened == [(2, (_VIEWERS[0], path.rsplit("/", 1)[1]))]
            sdp_headers = {**authorized, "Content-Type": "application/sdp"}
            assert (
                await client.post(negotiation, headers=sdp_headers, content=b"invalid")
            ).status_code == 400
            good = await client.post(
                negotiation,
                headers=sdp_headers,
                content=b"v=0\r\na=recvonly\r\n",
            )
            assert good.status_code == 200 and good.text == "v=0\r\na=sendonly\r\n"
            steady += _LIVE_LINK_LIFETIME_SECONDS
            assert (
                await client.get(path + "/player.js", headers=forwarded)
            ).status_code == 410
            assert (
                await client.post(negotiation, headers=sdp_headers, content=b"v=0\r\n")
            ).status_code == 410
    finally:
        await application.stop()
