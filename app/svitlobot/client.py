"""
Send bounded requests to the SvitloBot channel API.
"""

import asyncio
import json
import logging
import math
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal

import httpx

_API = "https://api.svitlobot.in.ua"
_REQUEST_TIMEOUT_SECONDS = 10
_MAX_RESPONSE_BYTES = 16 * 1024
_ERROR_TEXT = re.compile(
    r"\b(?:error|invalid|fail(?:ed|ure)?|forbidden|unauthorized|denied|unavailable|unreachable|rejected)\b"
    r"|(?:unknown|missing|no such) (?:channel|key)|try again"
    r"|not (?:ok|successful|found|available|allowed|accepted|recognized)"
    r"|помилк|невірн|некоректн|недоступн|не знайден",
    re.IGNORECASE,
)
_SUCCESS_LABELS = frozenset(("ok", "success", "successful"))
_ACCEPTED_REQUEST = re.compile(
    r"accepted\s+request\s+from\s+([^\W\d_]+)", re.IGNORECASE
)
_ASCTIME_DATE = re.compile(
    r"[A-Za-z]{3} [A-Za-z]{3} (?: [0-9]|[0-9]{2}) [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}"
)
_PRIVATE_WIRE = ContextVar("svitlobot_private_wire", default=False)
_WIRE_LOGGERS = tuple(
    logging.getLogger(f"httpcore.{name}")
    for name in ("connection", "http11", "http2", "proxy", "socks")
)

type _Category = Literal[
    "success",
    "queued",
    "refused",
    "rate_limit",
    "http",
    "response",
    "timeout",
    "connection",
    "obsolete",
]


class _ObsoleteCommand(Exception):
    pass


@dataclass(frozen=True, slots=True)
class PingResult:
    """
    Describe the outcome without retaining a request URL or response body.
    """

    category: _Category
    status_code: int | None = None
    retry_after: float | None = None


def _http_date(value: str) -> datetime | None:
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None and _ASCTIME_DATE.fullmatch(value):
            date = date.replace(tzinfo=UTC)
    except ValueError, TypeError, OverflowError:
        return None
    return date if date.tzinfo is not None else None


def _retry_after(value: str, server_date: str) -> float | None:
    if value.isascii() and value.isdecimal():
        return float(value)
    deadline = _http_date(value)
    if deadline is None:
        return None
    reference = _http_date(server_date) or datetime.now(UTC)
    return max(0.0, (deadline - reference).total_seconds())


def _failed_status(value: object) -> bool:
    if isinstance(value, str):
        # Structured status codes can use underscores or hyphens as separators.
        label = re.sub(r"[_-]+", " ", value.strip())
        return (
            label.casefold() == "false"
            or re.fullmatch(r"(?:http\s+)?[45][0-9]{2}", label, re.IGNORECASE)
            is not None
            or _ERROR_TEXT.search(label) is not None
        )
    return value is False or (type(value) is int and 400 <= value <= 599)


def _confirms_success(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.casefold().strip().rstrip(".!") in _SUCCESS_LABELS
    )


def _confirms_body(body: bytes, content_type: str) -> bool:
    if not body:
        return True
    text = body.decode("utf-8").strip()
    if "json" in content_type or text.startswith(("{", "[")):
        data = json.loads(text)
        if isinstance(data, dict):
            statuses = tuple(
                data.get(key)
                for key in ("status", "status_code", "code", "message", "detail")
            )
            if (
                data.get("error")
                or data.get("errors")
                or data.get("ok") is False
                or data.get("success") is False
                or any(_failed_status(status) for status in statuses)
            ):
                return False
            return (
                data.get("ok") is True
                or data.get("success") is True
                or any(_confirms_success(status) for status in statuses)
            )
        if not isinstance(data, str):
            return data is True
        text = data
    elif accepted := _ACCEPTED_REQUEST.fullmatch(text):
        return not _failed_status(accepted[1])
    return _confirms_success(text)


@asynccontextmanager
async def _suppress_wire_logs() -> AsyncIterator[None]:
    # Limit suppression to this task. Other HTTP clients keep their logger settings.
    def allow_other_clients(_record: logging.LogRecord) -> bool:
        return not _PRIVATE_WIRE.get()

    token = _PRIVATE_WIRE.set(True)
    for logger in _WIRE_LOGGERS:
        logger.addFilter(allow_other_clients)
    try:
        yield
    finally:
        for logger in _WIRE_LOGGERS:
            logger.removeFilter(allow_other_clients)
        _PRIVATE_WIRE.reset(token)


class _ChannelTransport(httpx.AsyncBaseTransport):
    def __init__(self, key: str, transport: httpx.AsyncBaseTransport | None) -> None:
        self._key = key
        self._owns_transport = transport is None
        self._transport = (
            transport
            if transport is not None
            else httpx.AsyncHTTPTransport(trust_env=False)
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # Add the key at the wire boundary so HTTPX's request logger sees no secret.
        wire_request = httpx.Request(
            request.method,
            request.url.copy_merge_params({"channel_key": self._key}),
            headers=request.headers,
            stream=request.stream,
            extensions=request.extensions,
        )
        response = await self._transport.handle_async_request(wire_request)
        response.extensions.pop("reason_phrase", None)
        return response

    async def aclose(self) -> None:
        if self._owns_transport:
            await self._transport.aclose()


class SvitloBotClient:
    """
    Own the channel credential and expose only safe outcomes from the API.
    """

    def __init__(
        self,
        channel_key: str,
        app: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """
        Configure the API client without opening a connection.

        :param channel_key: Secret stored for the channel.
        :param app: Application label including its version.
        :param transport: Optional caller-owned HTTP transport for offline verification.
        """
        self._channel_key = channel_key
        self._app = app
        self._transport = transport

    async def send(
        self, present: bool, can_send: Callable[[], bool] | None = None
    ) -> PingResult:
        """
        Send one command with no transport retries.

        :param present: Whether to signal confirmed presence or absence.
        :param can_send: Final admission check before writing the HTTP request.
        :return: Safe result for scheduling and diagnostics.
        """

        async def before_headers(event: str, _details: object) -> None:
            if (
                event == "http11.send_request_headers.started"
                and can_send is not None
                and not can_send()
            ):
                raise _ObsoleteCommand

        if can_send is not None and not can_send():
            return PingResult("obsolete")
        path = "/channelPing" if present else "/channelPingOff"
        params = {
            "model": "Deye Inverter",
            "app": self._app,
        }
        code = None
        known_result: PingResult | None = None
        try:
            async with (
                _suppress_wire_logs(),
                asyncio.timeout(_REQUEST_TIMEOUT_SECONDS),
                httpx.AsyncClient(
                    transport=_ChannelTransport(self._channel_key, self._transport),
                    trust_env=False,
                ) as client,
                client.stream(
                    "GET",
                    _API + path,
                    params=params,
                    headers={"Accept-Encoding": "identity"},
                    follow_redirects=False,
                    extensions={"trace": before_headers},
                ) as response,
            ):
                code = response.status_code
                if code == 202:
                    known_result = PingResult("queued", code)
                    return known_result
                if code in (400, 403):
                    known_result = PingResult("refused", code)
                    return known_result
                if code == 429:
                    delay = _retry_after(
                        response.headers.get("Retry-After", "").strip(),
                        response.headers.get("Date", "").strip(),
                    )
                    known_result = PingResult(
                        "rate_limit",
                        code,
                        delay if delay is not None and math.isfinite(delay) else None,
                    )
                    return known_result
                if code != 200:
                    return PingResult("http", code)
                if response.headers.get("Content-Encoding", "").strip().lower() not in (
                    "",
                    "identity",
                ):
                    return PingResult("response", code)
                body = bytearray()
                async for chunk in response.aiter_bytes(
                    chunk_size=_MAX_RESPONSE_BYTES + 1
                ):
                    if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                        return PingResult("response", code)
                    body.extend(chunk)
                if not _confirms_body(
                    bytes(body),
                    response.headers.get("Content-Type", "").lower(),
                ):
                    return PingResult("response", code)
                known_result = PingResult("success", code)
                return known_result
        except _ObsoleteCommand:
            return PingResult("obsolete")
        except TimeoutError, httpx.TimeoutException:
            return known_result or PingResult("timeout", code)
        except (
            httpx.DecodingError,
            httpx.InvalidURL,
            UnicodeError,
            ValueError,
            RecursionError,
        ):
            return known_result or PingResult("response", code)
        except httpx.HTTPError:
            return known_result or PingResult("connection", code)
