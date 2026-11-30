"""
Verify the protected viewer and ngrok lifecycle without an external network.
"""

import asyncio
import csv
import json
import multiprocessing
import os
import sqlite3
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from _fixtures import bot_app as _bot_app  # noqa: F401 - register pytest fixture
from telegram.ext import Application
from telegram.request import HTTPXRequest
from test_handlers import make_update

from app.bot.hikvision_recording import HikvisionRecordings, RecordingStatus
from app.bot.hikvision_viewer import HikvisionViewer
from app.core.config import (
    HIKVISION_RECORDING_LINKS_FILENAME,
    Config,
    HikvisionConfig,
    HikvisionRecorder,
)
from app.hikvision.hikvision_archive import (
    ArchiveCollage,
    ArchiveFailure,
    ArchiveVideo,
    HikvisionArchive,
)
from app.hikvision.hikvision_client import (
    CameraSource,
    HikvisionClient,
    HikvisionError,
    RecorderTransport,
)
from app.hikvision.hikvision_models import CameraEvent, EventKind
from app.i18n.messages import translate

_VIEWERS = (
    "hnb.fixture.first.a9317c08@gmail.com",
    "hnb.fixture.second.a9317c08@gmail.com",
)
_ORIGIN = "https://viewer.example.invalid"
_RECORDING_CONFIG = HikvisionRecorder("recorder.example.invalid", "fictional-operator")
_RECORDER_PASSWORD = "fictional-recorder-password"
_FFMPEG = "fictional-ffmpeg"
_SLEEP = asyncio.sleep
_TIMEOUT = asyncio.timeout
_BOT_CONFIG = Config(
    "123456:FICTIONAL_TOKEN",
    (123, 456),
    hikvision=HikvisionConfig(_RECORDING_CONFIG, _RECORDER_PASSWORD, _VIEWERS),
)
_BotApp = tuple[Application[Any, Any, Any, Any, Any, Any], list[dict[str, Any]], object]


def _recording_config(directory: Path) -> Config:
    return replace(
        _BOT_CONFIG,
        hikvision=HikvisionConfig(
            _RECORDING_CONFIG, _RECORDER_PASSWORD, _VIEWERS, directory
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
        assert ("FFmpeg 9.0.2 or newer" in caplog.text) is not has_button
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
            for path in ("/", "/event.mp4", "/live/index.m3u8", "/live/0001.ts"):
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
        confirm_segment: Callable[[str, datetime], Awaitable[bool]],
    ) -> ArchiveVideo | ArchiveFailure:
        nonlocal calls
        calls += 1
        if calls == 1 and failure.invalidates_recording:
            return failure
        segment = "fixture-b" if archive_changed and calls > 1 else "fixture-a"
        if not await confirm_segment(segment, occurred_at + timedelta(seconds=16)):
            return ArchiveFailure(
                "search", "recording evidence changed", retryable=False
            )
        return failure if calls == 1 else ArchiveVideo(b"fixture-mp4")

    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(HikvisionArchive, "recording", recording)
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
        confirm_segment: Callable[[str, datetime], Awaitable[bool | ArchiveFailure]],
    ) -> ArchiveVideo | ArchiveFailure:
        nonlocal source, downloads
        assert (occurred_at, track_id) == (opening, 201)
        if await confirm_segment("fixture-segment", opening) is not True:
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
            decision = await confirm_segment("fixture-segment", opening)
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
        confirm_segment: Callable[[str, datetime], Awaitable[bool | ArchiveFailure]],
    ) -> ArchiveVideo | ArchiveFailure:
        nonlocal attempts, catalog_outage
        attempts += 1
        assert (occurred_at, track_id) == (opening, 201)
        segment = second_segment if attempts == 2 else "fixture-a"
        catalog_outage = attempts == 2
        try:
            decision = await confirm_segment(segment, opening + timedelta(seconds=12))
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
        confirm_segment: Callable[[str, datetime], Awaitable[bool]],
    ) -> ArchiveVideo | ArchiveFailure:
        reads.append((occurred_at, track_id))
        assert await confirm_segment("fixture-segment", occurred_at)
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
@pytest.mark.parametrize("bot_app", [_recording_config], indirect=True)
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
        self: HikvisionArchive, occurred_at: datetime, **kwargs: Any
    ) -> ArchiveCollage:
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
        assert len(keyboard) == len(keyboard[0]) == 1
        assert keyboard[0][0]["text"] == translate("hikvision.viewer.recording")
        return str(keyboard[0][0]["url"])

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
        if serial_on_refresh:
            recorder_cameras[3] = CameraSource("fixture-device-3", 1, "Hall")
        send_event(3, 0, "Hall")
        await wait_calls(4)
        first = url(calls[2])
        assert first == url(calls[3])
        assert {call["chat_id"] for call in calls[2:4]} == {123, 456}
        send_event(3, 2, "Hall")
        await wait_calls(6)
        assert {url(call) for call in calls[4:6]} == {first}
        send_event(3, 10, "Hall")
        await wait_calls(8)
        later = url(calls[6])
        assert later != first and url(calls[7]) == later
        send_event(2, 10, None)
        await wait_calls(10)
        other = url(calls[8])
        assert other not in {first, later} and url(calls[9]) == other
        assert not reads
        show_collage.set()
        await wait_calls(14)
        media = [call for call in calls if call.get("operation") == "editMessageMedia"]
        assert len(media) == 4
        assert {url(call) for call in media} == {first, later}
        send_event(3, 12, "Hall")
        await wait_calls(16)
        assert {url(call) for call in calls[-2:]} == {later}
        assert all(call["operation"] == "editMessageCaption" for call in calls[-2:])
        path = first.removeprefix(_ORIGIN)
        async with httpx.AsyncClient(
            base_url=agent.local_origin, trust_env=False
        ) as client:
            assert (
                await client.get(path + "/video.mp4", headers={"Range": "bytes=0-1"})
            ).status_code == 403
            headers = agent.forwarded_headers(_VIEWERS[0])
            pending = await client.get(path, headers=headers)
            assert pending.status_code == 202
            assert translate("hikvision.viewer.recording_waiting") in pending.text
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
            await wait_calls(18)
            missing = await ready(client, url(calls[-1]).removeprefix(_ORIGIN), headers)
            assert missing.status_code == 404
            assert len(reads) == 4
            send_event(2, 33, "Prior camera")
            await wait_calls(20)
            conflicting = await ready(
                client, url(calls[-1]).removeprefix(_ORIGIN), headers
            )
            assert conflicting.status_code == 404
            assert len(reads) == 4

            # The record timestamp may lead the host clock even for a fresh event.
            clock[0] = opening.timestamp() + 48
            camera_events.put_nowait(event(2, 49, "Entry"))
            await wait_calls(22)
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
