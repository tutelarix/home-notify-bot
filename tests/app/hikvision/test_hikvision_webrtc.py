"""
Verify private, independently bounded live peers sharing one camera source.
"""

import asyncio
import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, time
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from app.hikvision.hikvision_client import CameraSource, HikvisionClient
from app.hikvision.hikvision_live import LiveCamera, LiveStatus
from app.hikvision.hikvision_models import CameraEvent, EventKind
from app.hikvision.hikvision_turn import (
    CloudflareTurn,
    TurnCredentials,
    TurnUnavailable,
)
from app.hikvision.hikvision_webrtc import HikvisionWebRTC, WebRTCSession

_OFFER = "v=0\r\na=recvonly\r\n"
_ANSWER = "v=0\r\na=sendonly\r\n"


class _Process:
    def __init__(self, directory: Path, config: dict[str, Any], env: dict[str, str]):
        self.directory = directory
        self.config = config
        self.env = env
        self.returncode: int | None = None

    def kill(self) -> None:
        self.returncode = -1

    async def wait(self) -> int:
        assert self.returncode is not None
        return self.returncode


class _Writer:
    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


@pytest.fixture
def live_processes(monkeypatch: pytest.MonkeyPatch) -> list[_Process]:
    processes: list[_Process] = []

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        return {n: CameraSource(f"fixture-camera-{n}", 1) for n in (2, 3, 4)}

    async def spawn(
        executable: str, flag: str, config_path: str, **kwargs: Any
    ) -> _Process:
        process = _Process(
            Path(kwargs["cwd"]),
            json.loads((Path(kwargs["cwd"]) / config_path).read_text()),
            kwargs["env"],
        )
        processes.append(process)
        return process

    async def connect(host: str, port: int) -> tuple[None, _Writer]:
        return None, _Writer()

    async def revoke(self: CloudflareTurn, credentials: TurnCredentials) -> None:
        pass

    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(CloudflareTurn, "revoke", revoke)
    monkeypatch.setattr(
        "app.hikvision.hikvision_webrtc.which", lambda _: "fixture-go2rtc"
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    monkeypatch.setattr("app.hikvision.hikvision_webrtc._POLL_SECONDS", 0.001)
    return processes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "feed_origin",
    ["selection", "alert", "alert-without-name", "selection-then-name-missing"],
)
async def test_selected_camera_is_rechecked_before_starting_or_sharing_a_feed(
    monkeypatch: pytest.MonkeyPatch,
    live_processes: list[_Process],
    feed_origin: str,
) -> None:
    from app.hikvision.hikvision_client import CameraAvailability, ChannelAvailability
    from app.hikvision.hikvision_live import LiveCameraSelection

    name = "Workshop"
    catalog_name = None if feed_origin == "alert-without-name" else name
    initial_alert = feed_origin.startswith("alert")
    online = True
    reads = 0

    async def availability(self: HikvisionClient) -> CameraAvailability:
        nonlocal reads
        reads += 1
        return CameraAvailability((ChannelAvailability(2, name, online),))

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        return {2: CameraSource("fixture-camera-2", 1, catalog_name)}

    issue = AsyncMock(return_value=TurnCredentials("fixture-user", "fixture-key"))
    monkeypatch.setattr(CloudflareTurn, "issue", issue)
    monkeypatch.setattr(HikvisionClient, "camera_availability", availability)
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    live = HikvisionWebRTC(
        "http://recorder.example.invalid",
        "fictional-reader",
        "fixture-recorder-secret",
        CloudflareTurn("fictional-id", "fictional-api-secret"),
    )
    await live.start()
    try:
        camera = LiveCameraSelection(2, name)
        event_camera = LiveCamera(2, CameraSource("fixture-camera-2", 1, catalog_name))
        expires = (time() + 60, monotonic() + 60)
        scope = ("fixture-viewer", "fixture-link")
        online = False
        assert await live.open(camera, scope, expires) is LiveStatus.UNAVAILABLE
        assert not live_processes
        issue.assert_not_called()
        online = True
        initial_link = event_camera if initial_alert else camera
        assert isinstance(await live.open(initial_link, scope, expires), WebRTCSession)
        relay, _ = live_processes
        assert "/Streaming/Channels/202#" in relay.env["HNB_RTC_SOURCE"]
        catalog_name = None if feed_origin == "selection-then-name-missing" else name
        next_link = camera if initial_alert else event_camera
        assert isinstance(await live.open(next_link, scope, expires), WebRTCSession)
        online = False
        assert await live.open(camera, scope, expires) is LiveStatus.UNAVAILABLE
        assert len(live_processes) == 3  # One camera feed and two viewer peers.
        assert reads == 3
        assert issue.await_count == 2
    finally:
        await live.stop()


@pytest.mark.asyncio
async def test_named_camera_open_allows_recorder_and_turn_to_finish(
    monkeypatch: pytest.MonkeyPatch,
    live_processes: list[_Process],
) -> None:
    from app.hikvision.hikvision_client import CameraAvailability, ChannelAvailability
    from app.hikvision.hikvision_live import LiveCameraSelection

    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)

    async def delay(seconds: float) -> None:
        nonlocal elapsed
        ready = asyncio.Event()
        loop.call_later(seconds, ready.set)
        elapsed += seconds
        await ready.wait()

    async def availability(self: HikvisionClient) -> CameraAvailability:
        await delay(8)
        return CameraAvailability((ChannelAvailability(2, "Workshop", True),))

    async def issue(self: CloudflareTurn, ttl: int) -> TurnCredentials:
        await delay(7.5)
        return TurnCredentials("fixture-user", "fixture-key")

    monkeypatch.setattr(CloudflareTurn, "issue", issue)
    monkeypatch.setattr(HikvisionClient, "camera_availability", availability)
    live = HikvisionWebRTC(
        "http://recorder.example.invalid",
        "fictional-reader",
        "fixture-recorder-secret",
        CloudflareTurn("fictional-id", "fictional-api-secret"),
    )
    await live.start()
    try:
        scope = ("fixture-viewer", "fixture-link")
        expires = (time() + 60, monotonic() + 60)
        selection = LiveCameraSelection(2, "Workshop")
        assert isinstance(await live.open(selection, scope, expires), WebRTCSession)
        assert elapsed == 15.5 and len(live_processes) == 2
    finally:
        await live.stop()


@pytest.mark.asyncio
async def test_stop_releases_open_when_session_has_not_started(
    monkeypatch: pytest.MonkeyPatch, live_processes: list[_Process]
) -> None:
    issue = AsyncMock(return_value=TurnCredentials("fixture-user", "fixture-key"))
    monkeypatch.setattr(CloudflareTurn, "issue", issue)
    live = HikvisionWebRTC(
        "http://recorder.example.invalid",
        "fictional-reader",
        "fixture-recorder-secret",
        CloudflareTurn("fictional-id", "fictional-api-secret"),
    )
    await live.start()
    camera = LiveCamera(2, CameraSource("fixture-camera-2", 1))
    opening = asyncio.create_task(
        live.open(
            camera, ("fixture-viewer", "fixture-link"), (time() + 60, monotonic() + 60)
        )
    )
    # Let open enqueue its workers, then stop before either worker runs.
    await asyncio.sleep(0)
    await live.stop()
    async with asyncio.timeout(1):
        assert await opening is LiveStatus.UNAVAILABLE
    issue.assert_not_called()
    assert not live_processes


@pytest.mark.asyncio
async def test_failed_open_releases_camera_slot_while_turn_issue_is_pending(
    monkeypatch: pytest.MonkeyPatch, live_processes: list[_Process]
) -> None:
    now = 1000.0
    blocked = asyncio.Event()
    issue_calls = 0

    async def issue(self: CloudflareTurn, ttl: int) -> TurnCredentials:
        nonlocal issue_calls
        issue_calls += 1
        if issue_calls <= 2:
            await blocked.wait()
        return TurnCredentials(f"fixture-viewer-{issue_calls}", "fixture-credential")

    monkeypatch.setattr(CloudflareTurn, "issue", issue)
    monkeypatch.setattr("app.hikvision.hikvision_webrtc._START_SECONDS", 0.05)
    monkeypatch.setattr("app.hikvision.hikvision_webrtc.time", lambda: now)
    monkeypatch.setattr("app.hikvision.hikvision_webrtc.monotonic", lambda: now)
    live = HikvisionWebRTC(
        "http://recorder.example.invalid",
        "fictional-reader",
        "fixture-recorder-secret",
        CloudflareTurn("fictional-id", "fictional-api-secret"),
    )
    await live.start()
    try:
        expires = (now + 24 * 3600, now + 24 * 3600)
        for channel in (2, 3):
            camera = LiveCamera(channel, CameraSource(f"fixture-camera-{channel}", 1))
            assert (
                await live.open(camera, ("fixture-viewer", str(channel)), expires)
                is LiveStatus.UNAVAILABLE
            )
        assert issue_calls == 2
        assert len(live_processes) == 2
        now += 31
        async with asyncio.timeout(1):
            while any(process.returncode is None for process in live_processes):
                await asyncio.sleep(0.005)
        third = LiveCamera(4, CameraSource("fixture-camera-4", 1))
        assert isinstance(
            await live.open(third, ("fixture-viewer", "4"), expires), WebRTCSession
        )
    finally:
        await live.stop()


@pytest.mark.asyncio
async def test_cloudflare_issuance_has_a_total_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def post(self: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("Unexpected issuance response.")

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr("app.hikvision.hikvision_turn._REQUEST_TIMEOUT_SECONDS", 0.01)
    async with asyncio.timeout(0.2):
        with pytest.raises(TurnUnavailable):
            await CloudflareTurn("fixture-id", "fixture-secret").issue(120)


@pytest.mark.asyncio
async def test_active_peer_expires_on_monotonic_deadline_after_wall_clock_rollback(
    monkeypatch: pytest.MonkeyPatch, live_processes: list[_Process]
) -> None:
    now = 1000.0
    steady = 1000.0

    async def issue(self: CloudflareTurn, ttl: int) -> TurnCredentials:
        assert ttl == 60
        return TurnCredentials("fixture-viewer", "fixture-credential")

    async def offer(self: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(
            201, text=_ANSWER, headers={"Content-Type": "application/sdp"}
        )

    monkeypatch.setattr(CloudflareTurn, "issue", issue)
    monkeypatch.setattr(httpx.AsyncClient, "post", offer)
    monkeypatch.setattr("app.hikvision.hikvision_webrtc.time", lambda: now)
    monkeypatch.setattr("app.hikvision.hikvision_webrtc.monotonic", lambda: steady)
    live = HikvisionWebRTC(
        "http://recorder.example.invalid",
        "fictional-reader",
        "fixture-recorder-secret",
        CloudflareTurn("fictional-id", "fictional-api-secret"),
    )
    await live.start()
    try:
        camera = LiveCamera(2, CameraSource("fixture-camera-2", 1))
        scope = ("fixture-viewer", "fixture-link")
        session = await live.open(camera, scope, (now + 100, steady + 5))
        assert isinstance(session, WebRTCSession)
        assert session.renew_after_seconds is None
        assert await live.offer(session.identifier, scope, _OFFER) == _ANSWER
        relay, peer = live_processes
        now -= 50
        steady += 4
        assert live.heartbeat(session.identifier, scope)
        steady += 1
        assert not live.heartbeat(session.identifier, scope)
        async with asyncio.timeout(1):
            while peer.returncode is None:
                await asyncio.sleep(0.005)
        assert relay.returncode is None
        assert (
            await live.open(camera, scope, (now + 100, steady))
            is LiveStatus.UNAVAILABLE
        )
    finally:
        await live.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry", ["idle", "turn"])
async def test_live_shares_camera_but_closes_viewers_individually(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, expiry: str
) -> None:
    relative_executable = Path("tools") / "go2rtc"
    now = 1000.0
    steady = 1000.0
    executable_paths: list[Path] = []
    processes: list[_Process] = []
    issued: list[TurnCredentials] = []
    lifetimes: list[int] = []
    revoked: list[TurnCredentials] = []
    revocation_started = asyncio.Event()
    finish_revocation = asyncio.Event()
    bindings = {
        channel: CameraSource(f"fictional-camera-{channel}", channel)
        for channel in (2, 3, 4)
    }

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        return dict(bindings)

    async def spawn(
        executable: str, flag: str, config_path: str, **kwargs: Any
    ) -> _Process:
        executable_paths.append(Path(executable))
        assert flag == "-config"
        assert config_path == "go2rtc.json"
        config = (Path(kwargs["cwd"]) / config_path).read_text()
        assert "fixture-recorder-secret" not in config and "ephemeral-key" not in config
        assert "TELEGRAM_BOT_TOKEN" not in kwargs["env"]
        process = _Process(Path(kwargs["cwd"]), json.loads(config), kwargs["env"])
        processes.append(process)
        return process

    async def connect(host: str, port: int) -> tuple[None, _Writer]:
        assert host == "127.0.0.1" and port > 0
        return None, _Writer()

    async def issue(self: CloudflareTurn, ttl: int) -> TurnCredentials:
        nonlocal now
        assert 60 <= ttl <= 20 * 60
        lifetimes.append(ttl)
        if not issued:
            now += 13
        credentials = TurnCredentials(f"user-{len(issued)}", "ephemeral-key")
        issued.append(credentials)
        return credentials

    async def revoke(self: CloudflareTurn, credentials: TurnCredentials) -> None:
        if credentials.username == "user-1":
            revocation_started.set()
            await finish_revocation.wait()
        revoked.append(credentials)
        assert credentials in issued

    async def offer(
        _self: httpx.AsyncClient, url: str, **kwargs: Any
    ) -> httpx.Response:
        assert url == "/api/webrtc"
        assert kwargs["content"] == _OFFER.encode()
        return httpx.Response(
            201, text=_ANSWER, headers={"Content-Type": "application/sdp"}
        )

    monkeypatch.setattr(
        "app.hikvision.hikvision_webrtc.which", lambda _: str(relative_executable)
    )
    monkeypatch.setattr("app.hikvision.hikvision_webrtc.time", lambda: now)
    monkeypatch.setattr("app.hikvision.hikvision_webrtc.monotonic", lambda: steady)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    monkeypatch.setattr(CloudflareTurn, "issue", issue)
    monkeypatch.setattr(CloudflareTurn, "revoke", revoke)
    monkeypatch.setattr(httpx.AsyncClient, "post", offer)
    temporary_root = tmp_path / "fixture.cache=media"
    temporary_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary_root))

    live = HikvisionWebRTC(
        "http://[fe80::1%12]",
        "fictional-reader",
        "fixture-recorder-secret",
        CloudflareTurn("fictional-id", "fictional-api-secret"),
    )
    monkeypatch.chdir(tmp_path)
    await live.start()
    try:
        monkeypatch.chdir(tmp_path.parent)
        await asyncio.sleep(0)
        assert not processes
        first, second, third = (
            live.camera_for(
                CameraEvent(channel, datetime.now(UTC), EventKind.INTRUSION, None)
            )
            for channel in bindings
        )
        assert first is not None and second is not None and third is not None
        alice = ("first-fictional-viewer", "first-link")
        bob = ("second-fictional-viewer", "first-link")
        left = await live.open(first, alice, (now + 24 * 3600, steady + 24 * 3600))
        now += 17
        right = await live.open(first, bob, (now + 24 * 3600, steady + 24 * 3600))
        assert isinstance(left, WebRTCSession) and isinstance(right, WebRTCSession)
        assert lifetimes == [1200, 1200]
        assert left.renew_after_seconds == 1172
        assert right.renew_after_seconds == 1185
        assert len(processes) == 3
        assert executable_paths == [tmp_path / relative_executable] * len(processes)
        relay, first_peer, second_peer = processes
        assert relay.env["HNB_RTC_SOURCE"] == (
            "rtsp://fictional-reader:fixture-recorder-secret@"
            "[fe80::1%2512]:554/Streaming/Channels/202#backchannel=0&transport=tcp"
        )
        assert first_peer.env["HNB_RTC_SOURCE"] == second_peer.env["HNB_RTC_SOURCE"]
        assert all(
            child.config["api"]["local_auth"] for child in (first_peer, second_peer)
        )
        assert await live.offer(left.identifier, bob, _OFFER) is None
        assert await live.offer(left.identifier, alice, _OFFER) == _ANSWER
        assert await live.offer(left.identifier, alice, _OFFER) is None
        assert await live.offer(right.identifier, bob, _OFFER) == _ANSWER

        other = await live.open(second, bob, (now + 100, steady + 100))
        assert isinstance(other, WebRTCSession)
        assert lifetimes[-1] == 115
        assert other.renew_after_seconds is None
        assert await live.open(third, bob, (now + 100, steady + 100)) is LiveStatus.BUSY
        live.close(left.identifier, bob)
        assert live.heartbeat(left.identifier, alice)
        live.close(left.identifier, alice)
        async with asyncio.timeout(2):
            while left.turn not in revoked:
                await asyncio.sleep(0.02)
        assert first_peer.returncode == -1
        assert relay.returncode is None and second_peer.returncode is None
        assert live.heartbeat(right.identifier, bob)
        assert not live.heartbeat(left.identifier, alice)

        if expiry == "idle":
            now -= 60
            steady += 31
        else:
            for _ in range(40):
                now += 29
                steady += 29
                assert live.heartbeat(right.identifier, bob)
            now += 29
            steady += 29
            assert live.heartbeat(right.identifier, bob)
            now += 11
            steady += 11
        assert not live.heartbeat(right.identifier, bob)
        async with asyncio.timeout(2):
            await revocation_started.wait()
            if expiry == "turn":
                assert relay.returncode is None
                now += 19
                steady += 19
            while relay.returncode is None:
                await asyncio.sleep(0.02)
        assert second_peer.returncode == -1
        stopping = asyncio.create_task(live.stop())
        await asyncio.sleep(0)
        assert not stopping.done()
        finish_revocation.set()
        await stopping
        assert right.turn in revoked
    finally:
        finish_revocation.set()
        await live.stop()
    assert sorted(c.username for c in issued) == sorted(c.username for c in revoked)
    assert all(process.returncode == -1 for process in processes)
    assert all(not process.directory.exists() for process in processes)


@pytest.mark.asyncio
async def test_cloudflare_issues_tls_credentials_and_can_revoke_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    async def post(self: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        assert str(self.base_url) == "https://rtc.live.cloudflare.com"
        assert self.headers["Authorization"] == "Bearer fixture-secret"
        calls.append(url)
        if url.endswith("generate-ice-servers"):
            assert kwargs["json"] == {"ttl": 120}
            return httpx.Response(
                201,
                json={
                    "iceServers": [
                        {"urls": ["stun:stun.cloudflare.com:3478"]},
                        {
                            "urls": ["turns:turn.cloudflare.com:443?transport=tcp"],
                            "username": "fixture-user",
                            "credential": "fixture-session-key",
                        },
                    ]
                },
            )
        assert url.endswith("/fixture-user/revoke")
        return httpx.Response(503 if len(calls) == 2 else 204)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    client = CloudflareTurn("fixture-id", "fixture-secret")
    credentials = await client.issue(120)
    assert credentials.ice_server()["username"] == "fixture-user"
    assert "fixture-session-key" not in repr(credentials)
    await client.revoke(credentials)
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_invalid_turn_response_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def post(self: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(401)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(TurnUnavailable):
        await CloudflareTurn("fixture-id", "fixture-secret").issue(120)
