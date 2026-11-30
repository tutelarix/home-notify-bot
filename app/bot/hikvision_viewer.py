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
from hashlib import sha256
from hmac import compare_digest
from html import escape
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from aiohttp import web

from app.bot.hikvision_recording import HikvisionRecordings, RecordingStatus
from app.hikvision.hikvision_archive import ArchiveVideo
from app.hikvision.hikvision_models import CameraEvent
from app.i18n.messages import translate
from app.utils.logging import LOGGER_NAME

_LOOPBACK = "127.0.0.1"
_ROUTE_HEADER = "x-home-notify-viewer-route"
_EMAIL_HEADER = "x-home-notify-viewer-email"
_GOOGLE_EMAIL = "actions.ngrok.oauth.identity.email"
_CONFIG_SECONDS = 5
_START_SECONDS = 20
_RECONNECT_SECONDS = 5
_CONFIG_PREFIX = "Valid configuration file at "
_NGROK_ERROR = re.compile(rb"\bERR_NGROK_[0-9]{1,6}\b")
_DISCONNECTED_MESSAGES = {"session closed", "failed to reconnect session"}
_RECORDING_REFRESH_SECONDS = 2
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


class HikvisionViewer:
    """
    Run one optional viewer and the native ngrok agent for this bot process.
    """

    def __init__(
        self, emails: tuple[str, ...], *, recordings: HikvisionRecordings | None = None
    ) -> None:
        self._emails = emails
        self._recordings = recordings
        self._task: asyncio.Task[None] | None = None
        self._public_url: str | None = None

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

    async def stop(self) -> None:
        """
        Stop serving requests and wait for the agent and its files to be cleaned up.
        """
        self._public_url = None
        task = self._task
        if task is not None:
            task.cancel()
        if self._recordings is not None:
            await self._recordings.stop()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        try:
            if self._recordings is not None:
                await self._recordings.start()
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
            body = f'<video controls playsinline preload="metadata" src="/event/{token}/video.mp4" style="max-width:100%"></video>'
        else:
            status, key = _RECORDING_STATES[result]
            body = f"<p>{escape(translate(key))}</p>"
            if result is RecordingStatus.WAITING:
                refresh = f'<meta http-equiv="refresh" content="{_RECORDING_REFRESH_SECONDS}">'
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
    etag = f'"{sha256(video).hexdigest()}"'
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
