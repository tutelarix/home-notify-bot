"""
Keep one recorder feed per camera and an independently closable WebRTC peer per viewer.
"""

import asyncio
import json
import logging
import os
from asyncio.subprocess import DEVNULL, Process
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from secrets import token_hex, token_urlsafe
from shutil import which
from socket import AF_INET, SOCK_STREAM, socket
from tempfile import TemporaryDirectory
from time import monotonic, time

import httpx

from app.hikvision.hikvision_client import (
    CAMERA_AVAILABILITY_BUDGET_SECONDS,
    CameraAvailability,
    CameraSource,
    HikvisionError,
)
from app.hikvision.hikvision_live import (
    LiveCamera,
    LiveCameraCatalog,
    LiveCameraSelection,
    LiveStatus,
    live_rtsp_source,
    same_live_camera,
)
from app.hikvision.hikvision_models import CameraEvent
from app.hikvision.hikvision_turn import (
    CloudflareTurn,
    TurnCredentials,
    TurnUnavailable,
)
from app.utils.logging import LOGGER_NAME

_LOOPBACK = "127.0.0.1"
_START_SECONDS = 15
_NEGOTIATION_SECONDS = 10
_IDLE_SECONDS = 30
_POLL_SECONDS = 0.25
_MAX_CAMERAS = 2
_MAX_SESSIONS = 8
_MIN_TURN_SECONDS = 60
_MAX_TURN_SECONDS = 20 * 60
_TURN_RENEWAL_LEAD_SECONDS = 15
_CLOCK_MARGIN_SECONDS = 15
_CHILD_ENV = ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR")
_STREAM_NAME = "camera"
_HTTP_USERNAME = "viewer"
_LOGGER = logging.getLogger(LOGGER_NAME)
type _Activity = tuple[float, float]


def _activity() -> _Activity:
    return time(), monotonic()


def _recent(last_used: _Activity) -> bool:
    return (
        time() < last_used[0] + _IDLE_SECONDS
        and monotonic() < last_used[1] + _IDLE_SECONDS
    )


def _seconds_left(deadline: _Activity) -> float:
    return min(deadline[0] - time(), deadline[1] - monotonic())


@dataclass(frozen=True, slots=True)
class WebRTCSession:
    """
    Hold the authorized client's session identifier and temporary relay credentials.
    """

    identifier: str = field(repr=False)
    turn: TurnCredentials = field(repr=False)
    renew_after_seconds: int | None = None


@dataclass(slots=True)
class _Feed:
    camera: LiveCamera
    ready: asyncio.Future[str | None] = field(repr=False)
    last_used: _Activity
    viewers: int = 0
    task: asyncio.Task[None] | None = None
    from_selection: bool = False


@dataclass(frozen=True, slots=True)
class _Peer:
    port: int
    password: str = field(repr=False)
    credentials: TurnCredentials = field(repr=False)


@dataclass(slots=True)
class _Session:
    scope: tuple[str, str] = field(repr=False)
    feed: _Feed
    ready: asyncio.Future[_Peer | None] = field(repr=False)
    last_used: _Activity
    expires: _Activity
    task: asyncio.Task[None] | None = None
    offering: bool = False
    negotiated: bool = False
    closed: bool = False
    holding_feed: bool = True
    turn_deadline: _Activity | None = None


class HikvisionWebRTC:
    """
    Start private go2rtc relays on demand for authorized live requests.
    """

    def __init__(
        self, address: str, username: str, password: str, turn: CloudflareTurn
    ) -> None:
        self._address = address
        self._username = username
        self._password = password
        self._turn = turn
        self._catalog = LiveCameraCatalog(address, username, password)
        self._executable: str | None = None
        self._generation = 0
        self._feeds: dict[int, _Feed] = {}
        self._sessions: dict[str, _Session] = {}

    async def start(self) -> None:
        """
        Locate the native bridge and prime camera identities for new links.
        """
        self._executable = which("go2rtc")
        if self._executable is None:
            _LOGGER.warning("Hikvision WebRTC live view requires go2rtc on PATH.")
            return
        if self._executable:
            self._executable = str(Path(self._executable).absolute())
        self._catalog.warm()

    async def stop(self) -> None:
        """
        Stop every viewer and shared feed and wait for process cleanup.
        """
        self._executable = None
        self._generation += 1
        for session in self._sessions.values():
            session.closed = True
            # A task cancelled before its first run cannot signal readiness itself.
            if not session.ready.done():
                session.ready.set_result(None)
        feeds = (feed.task for feed in self._feeds.values())
        sessions = (session.task for session in self._sessions.values())
        tasks = [task for task in (*sessions, *feeds) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, self._catalog.stop(), return_exceptions=True)
        self._sessions.clear()
        self._feeds.clear()

    def route_ready(self, *, new_alert: bool) -> None:
        """
        Allow a shared camera catalog refresh when the viewing route is ready.

        :param new_alert: Whether a new live alert arrived while the route was down.
        """
        if self._executable is not None:
            self._catalog.route_ready(new_alert=new_alert)

    def camera_for(self, event: CameraEvent) -> LiveCamera | None:
        """
        Bind a live alert to the camera known at event time.

        :param event: Event opening the notification.
        :return: The known camera, if WebRTC can be offered.
        """
        return self._catalog.camera_for(event) if self._executable is not None else None

    async def wait_for_camera(self, event: CameraEvent) -> LiveCamera | None:
        """
        Wait for the bridge's camera lookup without starting a live stream.

        :param event: Event opening the notification.
        :return: The confirmed camera, if WebRTC can be offered.
        """
        if self._executable is None:
            return None
        camera = await self._catalog.wait_for_camera(event)
        return camera if self._executable is not None else None

    async def camera_availability(self) -> CameraAvailability | None:
        """
        Read the live camera list when its playback bridge can be offered.

        :return: Fresh availability evidence, or None if the bridge is unavailable.
        :raises HikvisionError: If recorder availability cannot be read.
        """
        if self._executable is None:
            return None
        generation = self._generation
        availability = await self._catalog.camera_availability()
        return availability if generation == self._generation else None

    async def open(
        self,
        camera: LiveCamera | LiveCameraSelection,
        scope: tuple[str, str],
        expires: _Activity,
    ) -> WebRTCSession | LiveStatus:
        """
        Reserve a viewer and prepare its independent peer.

        :param camera: The camera bound to the protected live link.
        :param scope: The authorized identity and the link that admitted it.
        :param expires: Wall-clock and monotonic deadlines of that link, in order.
        :return: Session settings, or a displayable failure state.
        """
        startup_budget = _START_SECONDS
        if isinstance(camera, LiveCameraSelection):
            startup_budget += CAMERA_AVAILABILITY_BUDGET_SECONDS
        try:
            async with asyncio.timeout(startup_budget):
                return await self._open_session(camera, scope, expires)
        except TimeoutError, HikvisionError:
            return LiveStatus.UNAVAILABLE

    async def _open_session(
        self,
        camera: LiveCamera | LiveCameraSelection,
        scope: tuple[str, str],
        expires: _Activity,
    ) -> WebRTCSession | LiveStatus:
        executable = self._executable
        if executable is None or _seconds_left(expires) <= 0:
            return LiveStatus.UNAVAILABLE
        generation = self._generation
        from_selection = isinstance(camera, LiveCameraSelection)
        if isinstance(camera, LiveCameraSelection):
            availability = await self.camera_availability()
            if (
                availability is None
                or availability.online_cameras.get(camera.channel) != camera.name
                or _seconds_left(expires) <= 0
            ):
                return LiveStatus.UNAVAILABLE
            camera = LiveCamera(camera.channel, CameraSource(None, None, camera.name))
        feed = self._feeds.get(camera.channel)
        # A fresh selection can join its channel when the alert catalog had no name.
        if feed is not None and not (
            same_live_camera(camera.source, feed.camera.source)
            or (from_selection and feed.camera.source.name is None)
        ):
            if (
                from_selection
                or not feed.from_selection
                or feed.camera.source.serial is not None
                or feed.camera.source.port is not None
            ):
                return LiveStatus.UNAVAILABLE
            # Strengthen a name-only feed with the existing alert identity check.
            current = await self._catalog.confirm(camera)
            previous = feed.camera.source
            if (
                current is None
                or generation != self._generation
                or _seconds_left(expires) <= 0
                or self._feeds.get(camera.channel) is not feed
                or current.source.name not in (None, previous.name)
                or (
                    previous.serial is not None
                    and previous.serial != current.source.serial
                )
                or (previous.port is not None and previous.port != current.source.port)
            ):
                return LiveStatus.UNAVAILABLE
            # A missing display name must not erase the selection's known name.
            feed.camera = replace(
                current, source=replace(current.source, name=previous.name)
            )
        if feed is None and len(self._feeds) >= _MAX_CAMERAS:
            return LiveStatus.BUSY
        if len(self._sessions) >= _MAX_SESSIONS:
            return LiveStatus.UNAVAILABLE
        loop = asyncio.get_running_loop()
        last_used = _activity()
        if feed is None:
            feed = _Feed(
                camera, loop.create_future(), last_used, from_selection=from_selection
            )
            self._feeds[camera.channel] = feed
            feed.task = asyncio.create_task(self._run_feed(executable, feed))
        identifier = token_hex()
        session = _Session(scope, feed, loop.create_future(), last_used, expires)
        feed.viewers += 1
        self._sessions[identifier] = session
        session.task = asyncio.create_task(
            self._run_session(executable, identifier, session)
        )
        try:
            peer = await asyncio.shield(session.ready)
            if peer is not None and self._get(identifier, scope) is session:
                assert session.turn_deadline is not None
                remaining_turn = _seconds_left(session.turn_deadline)
                renew_after = (
                    max(0, int(remaining_turn - _TURN_RENEWAL_LEAD_SECONDS))
                    if _seconds_left(session.expires) > remaining_turn
                    else None
                )
                return WebRTCSession(identifier, peer.credentials, renew_after)
        except asyncio.CancelledError:
            session.closed = True
            _release_feed(session)
            raise
        session.closed = True
        _release_feed(session)
        return LiveStatus.UNAVAILABLE

    async def offer(
        self, identifier: str, scope: tuple[str, str], sdp: str
    ) -> str | None:
        """
        Negotiate once with the private peer assigned to this viewer.

        :param identifier: Opaque session identifier returned by open.
        :param scope: The authenticated identity and original viewing link.
        :param sdp: WebRTC offer from the viewer.
        :return: SDP answer, or None when the session cannot negotiate.
        """
        session = self._get(identifier, scope)
        if session is None or session.offering or not session.ready.done():
            return None
        peer = session.ready.result()
        if peer is None:
            return None
        session.offering = True
        session.last_used = _activity()
        try:
            async with httpx.AsyncClient(
                base_url=f"http://{_LOOPBACK}:{peer.port}",
                auth=(_HTTP_USERNAME, peer.password),
                trust_env=False,
                timeout=_NEGOTIATION_SECONDS,
            ) as http:
                response = await http.post(
                    "/api/webrtc",
                    params={"src": _STREAM_NAME},
                    content=sdp.encode("ascii"),
                    headers={"Content-Type": "application/sdp"},
                )
            if (
                self._get(identifier, scope) is session
                and response.status_code == 201
                and response.headers.get("Content-Type") == "application/sdp"
                and response.content.startswith(b"v=0")
            ):
                session.negotiated = True
                session.last_used = _activity()
                return response.text
        except httpx.HTTPError, UnicodeError:
            pass
        finally:
            if not session.negotiated:
                session.closed = True
        return None

    def heartbeat(self, identifier: str, scope: tuple[str, str]) -> bool:
        """
        Extend an active viewer's idle deadline after an authenticated request.

        :param identifier: Viewer session identifier.
        :param scope: The authenticated identity and original viewing link.
        :return: Whether the viewer can continue.
        """
        session = self._get(identifier, scope)
        if session is None or not session.negotiated:
            return False
        session.last_used = _activity()
        return True

    def close(self, identifier: str, scope: tuple[str, str]) -> None:
        """
        Terminate only the peer belonging to this identity and link.

        :param identifier: Viewer session identifier.
        :param scope: The authenticated identity and original viewing link.
        """
        session = self._sessions.get(identifier)
        if session is not None and session.scope == scope and not session.closed:
            session.last_used = _activity()
            session.closed = True

    def _get(self, identifier: str, scope: tuple[str, str]) -> _Session | None:
        session = self._sessions.get(identifier)
        if session is not None and session.scope == scope and _active(session):
            return session
        return None

    async def _run_feed(self, executable: str, feed: _Feed) -> None:
        channel = feed.camera.channel
        try:
            if not feed.from_selection:
                if (current := await self._catalog.confirm(feed.camera)) is None:
                    return
                feed.camera = current
            port = _free_port()
            capability = token_hex()
            source = live_rtsp_source(
                self._address, self._username, self._password, channel
            )
            async with _bridge(
                executable,
                port,
                {
                    "app": {"modules": ["streams", "rtsp"]},
                    "rtsp": {"listen": f"{_LOOPBACK}:{port}"},
                    "streams": {capability: "${HNB_RTC_SOURCE}"},
                },
                {"HNB_RTC_SOURCE": source + "#backchannel=0&transport=tcp"},
            ) as process:
                feed.ready.set_result(f"rtsp://{_LOOPBACK}:{port}/{capability}")
                while process.returncode is None and (
                    feed.viewers or _recent(feed.last_used)
                ):
                    await asyncio.sleep(_POLL_SECONDS)
        except OSError, TimeoutError, NotImplementedError:
            pass
        finally:
            if not feed.ready.done():
                feed.ready.set_result(None)
            self._feeds.pop(channel, None)

    async def _run_session(
        self, executable: str, identifier: str, session: _Session
    ) -> None:
        credentials = None
        feed = session.feed
        try:
            source = await asyncio.shield(feed.ready)
            if source is None or not _active(session):
                return
            wall_now, steady_now = _activity()
            ttl = min(
                _MAX_TURN_SECONDS,
                max(
                    _MIN_TURN_SECONDS,
                    int(_seconds_left(session.expires)) + _CLOCK_MARGIN_SECONDS,
                ),
            )
            session.turn_deadline = (wall_now + ttl, steady_now + ttl)
            credentials = await self._turn.issue(ttl)
            if not _active(session):
                return
            port = _free_port()
            password = token_urlsafe()
            async with _bridge(
                executable,
                port,
                {
                    "app": {"modules": ["api", "streams", "webrtc", "rtsp"]},
                    "api": {
                        "listen": f"{_LOOPBACK}:{port}",
                        "allow_paths": ["/api/webrtc"],
                        "username": _HTTP_USERNAME,
                        "password": "${HNB_RTC_HTTP_PASSWORD}",
                        "local_auth": True,
                    },
                    "rtsp": {"listen": ""},
                    "streams": {_STREAM_NAME: "${HNB_RTC_SOURCE}"},
                    "webrtc": {
                        "listen": "",
                        "ice_servers": [
                            {
                                "urls": credentials.ice_server()["urls"],
                                "username": "${HNB_RTC_TURN_USERNAME}",
                                "credential": "${HNB_RTC_TURN_CREDENTIAL}",
                            }
                        ],
                    },
                },
                {
                    "HNB_RTC_HTTP_PASSWORD": password,
                    "HNB_RTC_SOURCE": source + "#backchannel=0&transport=tcp",
                    "HNB_RTC_TURN_USERNAME": credentials.username,
                    "HNB_RTC_TURN_CREDENTIAL": credentials.credential,
                },
            ) as process:
                session.last_used = _activity()
                session.ready.set_result(_Peer(port, password, credentials))
                while process.returncode is None and _active(session):
                    await asyncio.sleep(_POLL_SECONDS)
        except TurnUnavailable, OSError, TimeoutError, NotImplementedError:
            pass
        finally:
            session.closed = True
            if not session.ready.done():
                session.ready.set_result(None)
            _release_feed(session)
            try:
                if credentials is not None:
                    await _complete_cleanup(
                        asyncio.create_task(self._turn.revoke(credentials))
                    )
            finally:
                self._sessions.pop(identifier, None)


def _release_feed(session: _Session) -> None:
    if session.holding_feed:
        session.holding_feed = False
        feed = session.feed
        feed.viewers -= 1
        feed.last_used = (
            max(feed.last_used[0], session.last_used[0]),
            max(feed.last_used[1], session.last_used[1]),
        )


def _active(session: _Session) -> bool:
    return (
        not session.closed
        and _seconds_left(session.expires) > 0
        and _recent(session.last_used)
        and (session.turn_deadline is None or _seconds_left(session.turn_deadline) > 0)
        and session.feed.task is not None
        and not session.feed.task.done()
    )


def _free_port() -> int:
    with socket(AF_INET, SOCK_STREAM) as listener:
        listener.bind((_LOOPBACK, 0))
        return int(listener.getsockname()[1])


@asynccontextmanager
async def _bridge(
    executable: str, port: int, config: dict[str, object], values: dict[str, str]
) -> AsyncIterator[Process]:
    with TemporaryDirectory(prefix="hikvision-webrtc-") as folder:
        path = Path(folder) / "go2rtc.json"
        config["log"] = {"level": "error"}
        path.write_text(json.dumps(config), encoding="ascii")
        environment = {key: os.environ[key] for key in _CHILD_ENV if key in os.environ}
        # go2rtc substitutes environment values before parsing its JSON configuration.
        environment.update(
            {key: json.dumps(value)[1:-1] for key, value in values.items()}
        )
        # go2rtc can interpret a directory name containing dots and "=" as inline config.
        started = asyncio.create_task(
            asyncio.create_subprocess_exec(
                executable,
                "-config",
                path.name,
                cwd=folder,
                env=environment,
                stdin=DEVNULL,
                stdout=DEVNULL,
                stderr=DEVNULL,
            )
        )
        try:
            process = await asyncio.shield(started)
            async with asyncio.timeout(_START_SECONDS):
                while process.returncode is None:
                    try:
                        _, writer = await asyncio.open_connection(_LOOPBACK, port)
                    except OSError:
                        await asyncio.sleep(_POLL_SECONDS)
                    else:
                        writer.close()
                        await writer.wait_closed()
                        break
                else:
                    raise OSError("The live bridge stopped before listening.")
            yield process
        finally:
            await _finish(started)


async def _finish(started: asyncio.Task[Process]) -> None:
    async def kill() -> None:
        with suppress(OSError, NotImplementedError):
            process = await started
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()

    await _complete_cleanup(asyncio.create_task(kill()))


async def _complete_cleanup(stopped: asyncio.Task[None]) -> None:
    try:
        await asyncio.shield(stopped)
    except asyncio.CancelledError:
        while not stopped.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait((stopped,))
        if not stopped.cancelled():
            stopped.exception()
        raise
