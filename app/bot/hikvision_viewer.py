"""
Serve the private Hikvision viewer over a Google-authenticated ngrok endpoint.
"""

import asyncio
import csv
import json
import logging
import os
import re
import secrets
import shutil
from asyncio.subprocess import DEVNULL, PIPE, STDOUT, Process
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
from html import escape
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time
from urllib.parse import urlsplit

from aiohttp import web

from app.bot.hikvision_recording import HikvisionRecordings, RecordingStatus
from app.hikvision.hikvision_archive import (
    RECORDING_FFMPEG_PROBE_BUDGET_SECONDS,
    ArchiveVideo,
    RecordingTimings,
)
from app.hikvision.hikvision_client import CAMERA_AVAILABILITY_BUDGET_SECONDS
from app.hikvision.hikvision_live import LiveCamera, LiveCameraSelection, LiveStatus
from app.hikvision.hikvision_models import CameraEvent
from app.hikvision.hikvision_webrtc import HikvisionWebRTC, WebRTCSession
from app.i18n.messages import translate
from app.utils.logging import LOGGER_NAME

_LOOPBACK = "127.0.0.1"
_ROUTE_HEADER = "x-home-notify-viewer-route"
_EMAIL_HEADER = "x-home-notify-viewer-email"
_GOOGLE_EMAIL = "actions.ngrok.oauth.identity.email"
_CONFIG_SECONDS = 5
_START_SECONDS = 20
_ROUTE_STARTUP_GRACE_SECONDS = 5  # Process creation and local HTTP listener setup.
_RECONNECT_SECONDS = 5
_CONFIG_PREFIX = "Valid configuration file at "
_NGROK_ERROR = re.compile(rb"\bERR_NGROK_[0-9]{1,6}\b")
_DISCONNECTED_MESSAGES = {"session closed", "failed to reconnect session"}
_RECORDING_REFRESH_SECONDS = 2
_LIVE_LINK_LIFETIME_SECONDS = 24 * 60 * 60
_LIVE_WEBRTC_HEADER = "X-Home-Notify-Playback"
_LIVE_WEBRTC_SCRIPT = Path(__file__).with_name("hikvision_webrtc.js")
_MAX_SDP_BYTES = 32 * 1024
_RECORDING_STATES = {
    RecordingStatus.WAITING: (202, "hikvision.viewer.recording_waiting"),
    RecordingStatus.RETRY_LATER: (503, "hikvision.viewer.recording_unavailable"),
    RecordingStatus.UNAVAILABLE: (404, "hikvision.viewer.recording_unavailable"),
    RecordingStatus.EXPIRED: (410, "hikvision.viewer.link_expired"),
}
_PRIVATE_RESPONSE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_LOGGER = logging.getLogger(LOGGER_NAME)
_HTTP_LOGGER = logging.getLogger(f"{LOGGER_NAME}.hikvision_viewer.http")
_HTTP_LOGGER.addHandler(logging.NullHandler())
_HTTP_LOGGER.propagate = False
_AGENT_ENVIRONMENT = (
    "PATH",
    "HOME",
    "XDG_CONFIG_HOME",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "SystemRoot",
    "WINDIR",
    "TEMP",
    "TMP",
    "TMPDIR",
)


class _ViewerUnavailable(Exception):
    pass


class _TunnelInterrupted(_ViewerUnavailable):
    pass


@dataclass(frozen=True, slots=True)
class _LiveLink:
    camera: LiveCamera | LiveCameraSelection
    expires: float
    wall_expiry: float


@dataclass(frozen=True, slots=True)
class LiveCameraLink:
    """
    Hold a protected URL for one channel and its recorder display name.
    """

    channel: int
    name: str
    url: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class LiveCameraLinks:
    """
    Hold protected URLs for named online cameras and the confirmed empty state.
    """

    links: tuple[LiveCameraLink, ...]
    all_offline: bool


class HikvisionViewer:
    """
    Run one optional viewer and the native ngrok agent for this bot process.
    """

    def __init__(
        self,
        emails: tuple[str, ...],
        *,
        recordings: HikvisionRecordings | None = None,
        webrtc: HikvisionWebRTC | None = None,
    ) -> None:
        self._emails = emails
        self._recordings = recordings
        self._webrtc = webrtc
        self._live_links: dict[str, _LiveLink] = {}
        self._task: asyncio.Task[None] | None = None
        self._public_url: str | None = None
        self._route_ready = asyncio.Event()
        self._live_alert_waiting_for_route = False

    @property
    def public_url(self) -> str | None:
        """
        Return the HTTPS origin advertised by the running ngrok agent.

        :return: Viewer origin once ready, or None while unavailable.
        """
        return self._public_url

    def start(self) -> None:
        """
        Start the protected viewer in the background when configured.
        """
        if self._emails and self._task is None:
            self._route_ready.clear()
            self._task = asyncio.create_task(self._run())

    def register_recording(self, event: CameraEvent) -> str | None:
        """
        Reserve one URL for an opening event when the protected viewer is ready.

        :param event: Event that opened the notification.
        :return: Protected recording page URL or None when the viewer is unavailable.
        """
        if self._public_url is None or self._recordings is None:
            return None
        token = self._recordings.register(event)
        return f"{self._public_url}/event/{token}" if token is not None else None

    def register_live(self, event: CameraEvent) -> str | None:
        """
        Issue an in-memory link to the opening event's camera.

        :param event: Event that opened the notification.
        :return: Protected live page URL if the channel and viewer are ready.
        """
        live = self._webrtc
        if live is None:
            return None
        if self._public_url is None:
            self._live_alert_waiting_for_route = True
            return None
        return self._register_live_camera(live.camera_for(event))

    async def wait_for_live(self, event: CameraEvent) -> str | None:
        """
        Issue a live link after the protected route and camera lookup are ready.

        :param event: Event that opened the notification.
        :return: Protected live page URL if the channel and viewer are ready.
        """
        live = self._webrtc
        if live is None or not await self._wait_for_route():
            return None
        camera = await live.wait_for_camera(event)
        if camera is None or not await self._wait_for_route():
            return None
        return self._register_live_camera(camera)

    async def camera_links(self) -> LiveCameraLinks | None:
        """
        Issue protected links from fresh recorder evidence, without opening feeds.

        :return: Available camera links, or None if protected live viewing is unavailable.
        :raises HikvisionError: If the recorder cannot confirm camera availability.
        """
        task = self._task
        live = self._webrtc
        if live is None or task is None:
            return None
        route_wait = _CONFIG_SECONDS + _START_SECONDS + _ROUTE_STARTUP_GRACE_SECONDS
        if self._recordings is not None:
            route_wait += RECORDING_FFMPEG_PROBE_BUDGET_SECONDS
        try:
            async with asyncio.timeout(route_wait):
                if not await self._wait_for_route():
                    return None
        except TimeoutError:
            return None
        availability = await live.camera_availability()
        if availability is None or task is not self._task or self._public_url is None:
            return None
        links = []
        for number, name in availability.online_cameras.items():
            if (
                url := self._register_live_camera(LiveCameraSelection(number, name))
            ) is not None:
                links.append(LiveCameraLink(number, name, url))
        return LiveCameraLinks(tuple(links), availability.all_offline)

    async def _wait_for_route(self) -> bool:
        while self._public_url is None:
            task = self._task
            if task is None or task.done():
                return False
            await self._route_ready.wait()
        return True

    def _register_live_camera(
        self, camera: LiveCamera | LiveCameraSelection | None
    ) -> str | None:
        if self._public_url is None or camera is None:
            return None
        now = monotonic()
        while self._live_links:
            token = next(iter(self._live_links))
            if (
                self._live_links[token].expires > now
                and self._live_links[token].wall_expiry > time()
            ):
                break
            del self._live_links[token]
        token = secrets.token_hex()
        self._live_links[token] = _LiveLink(
            camera,
            now + _LIVE_LINK_LIFETIME_SECONDS,
            time() + _LIVE_LINK_LIFETIME_SECONDS,
        )
        return f"{self._public_url}/live/{token}"

    async def stop(self) -> None:
        """
        Stop serving requests and wait for the agent and its files to be cleaned up.
        """
        self._public_url = None
        self._route_ready.clear()
        self._live_alert_waiting_for_route = False
        self._live_links.clear()
        # Mark both services as stopping before yielding to in-flight requests.
        services = asyncio.gather(
            *(
                asyncio.create_task(service.stop(), eager_start=True)
                for service in (self._recordings, self._webrtc)
                if service is not None
            )
        )
        task = self._task
        if task is not None:
            task.cancel()
        await services
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
            self._task = None
        self._route_ready.set()

    async def _run(self) -> None:
        try:
            if self._recordings is not None:
                await self._recordings.start()
            if self._webrtc is not None:
                await self._webrtc.start()
            executable = shutil.which("ngrok")
            if executable is None:
                raise _ViewerUnavailable("ngrok was not found in PATH")
            base_config = await _config_path(executable)
            route_key = secrets.token_urlsafe()
            async with self._local_server(route_key) as port:
                await self._serve(executable, base_config, port, route_key)
        except _ViewerUnavailable as error:
            _LOGGER.warning("Hikvision remote viewing is unavailable (%s).", error)
        except OSError, ValueError, RuntimeError, NotImplementedError:
            _LOGGER.warning("Hikvision remote viewing could not start or stopped.")
        finally:
            # Wake pending notifications even if the agent never opened a route.
            self._route_ready.set()

    @asynccontextmanager
    async def _local_server(self, route_key: str) -> AsyncIterator[int]:
        @web.middleware
        async def authorize(
            request: web.Request,
            handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
        ) -> web.StreamResponse:
            keys = request.headers.getall(_ROUTE_HEADER, [])
            emails = request.headers.getall(_EMAIL_HEADER, [])
            if (
                self._public_url is None
                or len(keys) != 1
                or not compare_digest(
                    keys[0].encode("utf-8", "surrogateescape"), route_key.encode()
                )
                or len(emails) != 1
                or emails[0] not in self._emails
            ):
                return web.Response(status=403, headers={"Cache-Control": "no-store"})
            return await handler(request)

        app = web.Application(middlewares=[authorize], logger=_HTTP_LOGGER)
        app.router.add_get("/", _test_page)
        if self._recordings is not None:
            app.router.add_get("/event/{token}", self._recording_page)
            app.router.add_get("/event/{token}/video.mp4", self._recording_media)
        if self._webrtc is not None:
            app.router.add_get("/live/{token}", self._live_page, allow_head=False)
            app.router.add_post("/live/{token}/session", self._webrtc_session)
            app.router.add_post("/live/{token}/session/{id}/offer", self._webrtc_offer)
            app.router.add_post(
                "/live/{token}/session/{id}/heartbeat", self._webrtc_heartbeat
            )
            app.router.add_delete("/live/{token}/session/{id}", self._webrtc_close)
            app.router.add_get(
                "/live/{token}/player.js", self._webrtc_script, allow_head=False
            )
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, _LOOPBACK, 0).start()
            yield int(runner.addresses[0][1])
        finally:
            await runner.cleanup()

    async def _recording_page(self, request: web.Request) -> web.Response:
        assert self._recordings is not None
        result = await self._recordings.resolve(request.match_info["token"])
        heading = escape(translate("hikvision.viewer.recording"))
        refresh = ""
        status = 200
        if isinstance(result, ArchiveVideo):
            token = escape(request.match_info["token"], quote=True)
            version = sha256(result.mp4).hexdigest()
            body = f'<video controls playsinline preload="metadata" src="/event/{token}/video.mp4?v={version}" style="max-width:100%"></video>'
            if result.partial:
                note = escape(translate("hikvision.viewer.recording_partial"))
                body = f"<p>{note}</p>{body}"
            if request.query.get("preparing") != "1":
                cached = escape(translate("hikvision.viewer.recording_cached"))
                body += f"<p>{cached}</p>"
            body += _recording_timings(result.timings)
        else:
            status, key = _RECORDING_STATES[result]
            body = f"<p>{escape(translate(key))}</p>"
            if result is RecordingStatus.WAITING:
                refresh = f'<meta http-equiv="refresh" content="{_RECORDING_REFRESH_SECONDS};url=?preparing=1">'
        return web.Response(
            status=status,
            text=(
                '<!doctype html><html lang="uk"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                f"{refresh}<title>{heading}</title></head>"
                f"<body><main><h1>{heading}</h1>{body}</main></body></html>"
            ),
            content_type="text/html",
            headers=_PRIVATE_RESPONSE,
        )

    async def _recording_media(self, request: web.Request) -> web.Response:
        assert self._recordings is not None
        result = await self._recordings.media(request.match_info["token"])
        if not isinstance(result, ArchiveVideo):
            return web.Response(
                status=_RECORDING_STATES[result][0], headers=_PRIVATE_RESPONSE
            )
        return _mp4_response(request, result.mp4)

    def _live_link(self, request: web.Request) -> _LiveLink | None:
        token = request.match_info["token"]
        link = self._live_links.get(token)
        if link is not None and (
            link.expires <= monotonic() or link.wall_expiry <= time()
        ):
            del self._live_links[token]
            return None
        return link

    async def _live_page(self, request: web.Request) -> web.Response:
        link = self._live_link(request)
        heading = escape(translate("hikvision.viewer.live"))
        if link is None:
            status = 410
            body = f"<p>{escape(translate('hikvision.viewer.link_expired'))}</p>"
        else:
            status = 200
            token = escape(request.match_info["token"], quote=True)
            body = _webrtc_player(
                token, selected=isinstance(link.camera, LiveCameraSelection)
            )
        return web.Response(
            status=status,
            text=(
                '<!doctype html><html lang="uk"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                f"<title>{heading}</title></head>"
                f"<body><main><h1>{heading}</h1>{body}</main></body></html>"
            ),
            content_type="text/html",
            headers=_PRIVATE_RESPONSE,
        )

    def _webrtc_scope(self, request: web.Request) -> tuple[_LiveLink, tuple[str, str]]:
        link = self._live_link(request)
        if link is None:
            raise web.HTTPGone(headers=_PRIVATE_RESPONSE)
        if request.headers.getall(_LIVE_WEBRTC_HEADER, []) != ["1"]:
            # Browsers cannot send this header cross-origin without a CORS grant.
            raise web.HTTPForbidden(headers=_PRIVATE_RESPONSE)
        return link, (request.headers[_EMAIL_HEADER], request.match_info["token"])

    async def _webrtc_script(self, request: web.Request) -> web.Response:
        if self._live_link(request) is None:
            raise web.HTTPGone(headers=_PRIVATE_RESPONSE)
        return web.Response(
            text=_LIVE_WEBRTC_SCRIPT.read_text(encoding="utf-8"),
            content_type="application/javascript",
            headers=_PRIVATE_RESPONSE,
        )

    async def _webrtc_session(self, request: web.Request) -> web.Response:
        assert self._webrtc is not None
        link, scope = self._webrtc_scope(request)
        session = await self._webrtc.open(
            link.camera, scope, (link.wall_expiry, link.expires)
        )
        if isinstance(session, WebRTCSession):
            if self._live_link(request) is not link or self._public_url is None:
                self._webrtc.close(session.identifier, scope)
                raise web.HTTPGone(headers=_PRIVATE_RESPONSE)
            return web.json_response(
                {
                    "id": session.identifier,
                    "iceServers": [session.turn.ice_server()],
                    "renewAfterSeconds": session.renew_after_seconds,
                },
                headers=_PRIVATE_RESPONSE,
            )
        return web.Response(
            status=409 if session == LiveStatus.BUSY else 503, headers=_PRIVATE_RESPONSE
        )

    async def _webrtc_offer(self, request: web.Request) -> web.Response:
        assert self._webrtc is not None
        _, scope = self._webrtc_scope(request)
        if request.content_type != "application/sdp":
            raise web.HTTPUnsupportedMediaType(headers=_PRIVATE_RESPONSE)
        payload = await request.read()
        if (
            not payload.startswith(b"v=0")
            or len(payload) > _MAX_SDP_BYTES
            or not payload.isascii()
        ):
            raise web.HTTPBadRequest(headers=_PRIVATE_RESPONSE)
        answer = await self._webrtc.offer(
            request.match_info["id"], scope, payload.decode("ascii")
        )
        if self._live_link(request) is None:
            raise web.HTTPGone(headers=_PRIVATE_RESPONSE)
        if answer is None:
            return web.Response(status=503, headers=_PRIVATE_RESPONSE)
        return web.Response(
            text=answer, content_type="application/sdp", headers=_PRIVATE_RESPONSE
        )

    async def _webrtc_heartbeat(self, request: web.Request) -> web.Response:
        assert self._webrtc is not None
        _, scope = self._webrtc_scope(request)
        if not self._webrtc.heartbeat(request.match_info["id"], scope):
            return web.Response(status=404, headers=_PRIVATE_RESPONSE)
        return web.Response(status=204, headers=_PRIVATE_RESPONSE)

    async def _webrtc_close(self, request: web.Request) -> web.Response:
        assert self._webrtc is not None
        _, scope = self._webrtc_scope(request)
        self._webrtc.close(request.match_info["id"], scope)
        return web.Response(status=204, headers=_PRIVATE_RESPONSE)

    async def _serve(
        self, executable: str, base_config: Path, port: int, route_key: str
    ) -> None:
        with TemporaryDirectory(prefix="home-notify-viewer-") as folder:
            directory = Path(folder)
            policy = directory / "traffic-policy.json"
            policy.write_text(
                _traffic_policy(self._emails, route_key), encoding="utf-8"
            )
            config = directory / "agent.json"
            config.write_text(
                json.dumps({"version": 3, "agent": {"web_addr": "false"}}),
                encoding="utf-8",
            )
            args = (
                "http",
                f"http://{_LOOPBACK}:{port}",
                "--config",
                _config_argument(base_config),
                "--config",
                _config_argument(config),
                "--traffic-policy-file",
                str(policy),
                "--inspect=false",
                "--log=stdout",
                "--log-format=json",
                "--log-level=info",
            )
            had_endpoint = False
            retrying = False
            while True:
                try:
                    async with _agent_command(executable, *args) as process:
                        await self._watch_agent(process)
                except _ViewerUnavailable as error:
                    if not had_endpoint and not isinstance(error, _TunnelInterrupted):
                        raise
                    _LOGGER.warning(
                        "Hikvision remote viewing is unavailable (%s). Retrying.", error
                    )
                except OSError:
                    if not retrying:
                        raise
                    _LOGGER.warning(
                        "Hikvision remote viewing could not restart. Retrying."
                    )
                else:
                    had_endpoint = True
                retrying = True
                await asyncio.sleep(_RECONNECT_SECONDS)

    async def _watch_agent(self, process: Process) -> None:
        assert process.stdout is not None
        try:
            async with aclosing(_agent_records(process.stdout)) as records:
                self._public_url = await _read_origin(records)
                if self._webrtc is not None:
                    self._webrtc.route_ready(
                        new_alert=self._live_alert_waiting_for_route
                    )
                self._live_alert_waiting_for_route = False
                self._route_ready.set()
                _LOGGER.info("Hikvision remote viewing test page is ready.")
                async for record in records:
                    message = record.get("msg")
                    if isinstance(message, str) and message in _DISCONNECTED_MESSAGES:
                        # Start a fresh agent to require a new endpoint announcement.
                        break
                    elif endpoint := _https_origin(record):
                        self._public_url = endpoint
            _LOGGER.warning("Hikvision remote viewing connection interrupted.")
        finally:
            self._public_url = None
            self._route_ready.clear()


def _recording_timings(timings: RecordingTimings) -> str:
    total = translate("hikvision.viewer.recording_time_total").format(
        seconds=f"{timings.total_seconds:.1f}".replace(".", ",")
    )
    stages = (
        ("hikvision.viewer.recording_time_frames", timings.frame_wait_seconds),
        ("hikvision.viewer.recording_time_queue", timings.queue_seconds),
        ("hikvision.viewer.recording_time_archive", timings.archive_seconds),
        ("hikvision.viewer.recording_time_mp4", timings.mp4_seconds),
    )
    lines = "".join(
        f"<li>{escape(translate(key).format(seconds=f'{value:.1f}'.replace('.', ',')))}</li>"
        for key, value in stages
    )
    return f"<section><h2>{escape(total)}</h2><ul>{lines}</ul></section>"


def _webrtc_player(token: str, *, selected: bool) -> str:
    starting = escape(translate("hikvision.viewer.live_starting"), quote=True)
    unavailable = escape(translate("hikvision.viewer.live_unavailable"), quote=True)
    busy = escape(translate("hikvision.viewer.live_busy"), quote=True)
    expired = escape(translate("hikvision.viewer.link_expired"), quote=True)
    session_timeout_extra = (
        f' data-session-timeout-extra="{CAMERA_AVAILABILITY_BUDGET_SECONDS * 1000}"'
        if selected
        else ""
    )
    return (
        f'<p id="live-status" role="status" data-starting="{starting}" '
        f'data-unavailable="{unavailable}" data-busy="{busy}" data-expired="{expired}"'
        f"{session_timeout_extra}>{starting}</p>"
        '<video id="live-video" autoplay muted controls playsinline style="max-width:100%"></video>'
        f'<script defer src="/live/{token}/player.js"></script>'
    )


async def _test_page(request: web.Request) -> web.Response:
    text = escape(translate("hikvision.viewer.access_confirmed"))
    return web.Response(
        text=(
            '<!doctype html><html lang="uk"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>Hikvision</title></head><body><main><h1>{text}</h1></main></body></html>"
        ),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


def _mp4_response(request: web.Request, video: bytes) -> web.Response:
    version = sha256(video).hexdigest()
    requested_version = request.query.get("v")
    if requested_version is not None and requested_version != version:
        return web.Response(status=412, headers=_PRIVATE_RESPONSE)
    etag = f'"{version}"'
    headers = {**_PRIVATE_RESPONSE, "Accept-Ranges": "bytes", "ETag": etag}
    size = len(video)
    status = 200
    range_header = request.headers.get("Range")
    if range_header is not None and request.headers.get("If-Range", etag) == etag:
        try:
            requested = request.http_range
            if requested.start == 0 and range_header.lower().startswith("bytes=-"):
                start = stop = size
            else:
                start, stop, _ = requested.indices(size)
        except ValueError:
            start = stop = size
        if start >= stop:
            return web.Response(
                status=416, headers={**headers, "Content-Range": f"bytes */{size}"}
            )
        headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
        status = 206
        video = video[start:stop]
    return web.Response(
        body=video, status=status, headers=headers, content_type="video/mp4"
    )


def _traffic_policy(emails: tuple[str, ...], route_key: str) -> str:
    return json.dumps(
        {
            "on_http_request": [
                {
                    "actions": [
                        {
                            "type": "remove-headers",
                            "config": {"headers": [_ROUTE_HEADER, _EMAIL_HEADER]},
                        },
                        {"type": "oauth", "config": {"provider": "google"}},
                    ]
                },
                {
                    "expressions": [f"!({_GOOGLE_EMAIL} in {json.dumps(emails)})"],
                    "actions": [{"type": "deny", "config": {"status_code": 403}}],
                },
                {
                    "actions": [
                        {
                            "type": "add-headers",
                            "config": {
                                "headers": {
                                    _ROUTE_HEADER: route_key,
                                    _EMAIL_HEADER: "${" + _GOOGLE_EMAIL + "}",
                                }
                            },
                        }
                    ]
                },
            ],
        }
    )


async def _config_path(executable: str) -> Path:
    try:
        async with (
            asyncio.timeout(_CONFIG_SECONDS),
            _agent_command(executable, "config", "check") as process,
        ):
            output, _ = await process.communicate()
    except TimeoutError:
        raise _ViewerUnavailable("ngrok configuration check timed out") from None
    for line in output.decode(errors="replace").splitlines():
        if process.returncode == 0 and line.startswith(_CONFIG_PREFIX):
            path = Path(line.removeprefix(_CONFIG_PREFIX))
            if path.is_absolute():
                return path
    raise _ViewerUnavailable("ngrok configuration is unavailable")


async def _agent_records(
    output: asyncio.StreamReader,
) -> AsyncGenerator[dict[str, object]]:
    while line := await output.readline():
        if code := _NGROK_ERROR.search(line):
            # The surrounding vendor diagnostic may contain private data.
            yield {"error_code": code[0].decode("ascii")}
        try:
            record = json.loads(line)
        except ValueError, RecursionError:
            continue
        if isinstance(record, dict):
            yield {"msg": record.get("msg"), "url": record.get("url")}


async def _read_origin(records: AsyncIterator[dict[str, object]]) -> str:
    code = None
    error: type[_ViewerUnavailable]
    try:
        async with asyncio.timeout(_START_SECONDS):
            async for record in records:
                if origin := _https_origin(record):
                    return origin
                if (reported := record.get("error_code")) is not None:
                    code = reported
    except TimeoutError:
        detail = "ngrok startup timed out"
        error = _TunnelInterrupted
    else:
        detail = "ngrok did not open an HTTPS endpoint"
        error = _TunnelInterrupted if code is None else _ViewerUnavailable
    if code is not None:
        detail += f" ({code})"
    raise error(detail)


def _https_origin(record: dict[str, object]) -> str | None:
    if record.get("msg") not in ("started tunnel", "started endpoint"):
        return None
    url = record.get("url")
    if not isinstance(url, str) or not url.isascii() or not url.isprintable():
        return None
    try:
        origin = urlsplit(url)
        if (
            origin.scheme == "https"
            and origin.hostname
            and origin.netloc == origin.hostname
            and not origin.path
            and not origin.query
            and not origin.fragment
        ):
            return url
    except ValueError:
        pass
    return None


def _config_argument(path: Path) -> str:
    # ngrok accepts one or more comma-separated files in each --config value.
    output = StringIO()
    csv.writer(output, lineterminator="\n").writerow([str(path)])
    return output.getvalue().removesuffix("\n")


@asynccontextmanager
async def _agent_command(executable: str, *args: str) -> AsyncIterator[Process]:
    started = asyncio.create_task(
        asyncio.create_subprocess_exec(
            executable,
            *args,
            stdin=DEVNULL,
            stdout=PIPE,
            stderr=STDOUT,
            env={
                name: os.environ[name]
                for name in _AGENT_ENVIRONMENT
                if name in os.environ
            },
        )
    )
    process = None
    try:
        process = await asyncio.shield(started)
        yield process
    finally:
        if process is None:
            with suppress(OSError, NotImplementedError):
                process = await started
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
