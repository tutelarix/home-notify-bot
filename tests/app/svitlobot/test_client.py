"""
Check the channel API adapter with an offline HTTP transport.
"""

import logging
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpcore
import httpx
import pytest

from app.svitlobot.client import PingResult, SvitloBotClient


@pytest.mark.asyncio
async def test_encodes_parameters_for_both_commands_and_rejects_redirect() -> None:
    paths = []

    async def reply(request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https"
        assert request.url.host == "api.svitlobot.in.ua"
        assert request.method == "GET"
        assert dict(request.url.params) == {
            "channel_key": "fictional + &",
            "model": "Deye Inverter",
            "app": "Home Notify Bot 0.0.1",
        }
        paths.append(request.url.path)
        if request.url.path == "/channelPingOff":
            return httpx.Response(302, headers={"Location": "https://other.invalid/"})
        return httpx.Response(200, text="OK")

    client = SvitloBotClient(
        "fictional + &", "Home Notify Bot 0.0.1", transport=httpx.MockTransport(reply)
    )

    assert await client.send(True) == PingResult("success", 200)
    assert await client.send(False) == PingResult("http", 302)
    assert paths == ["/channelPing", "/channelPingOff"]


@pytest.mark.asyncio
async def test_malformed_redirect_is_a_failed_attempt() -> None:
    replies = iter(
        (
            httpx.Response(302, headers={"Location": "mailto:support@example.invalid"}),
            httpx.Response(200),
        )
    )
    client = SvitloBotClient(
        "fictional-key",
        "Home Notify Bot 0.0.1",
        transport=httpx.MockTransport(lambda _: next(replies)),
    )

    assert await client.send(True) == PingResult("response")
    assert await client.send(True) == PingResult("success", 200)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(202, json={"status": "queued"}), PingResult("queued", 202)),
        (httpx.Response(202, json=True), PingResult("queued", 202)),
        (
            httpx.Response(
                202, text="<p>Command queued</p>", headers={"Content-Type": "text/html"}
            ),
            PingResult("queued", 202),
        ),
        (
            httpx.Response(202, json=[{"status": "queued"}]),
            PingResult("queued", 202),
        ),
        (
            httpx.Response(202, headers={"Content-Type": "application/json"}),
            PingResult("queued", 202),
        ),
        (httpx.Response(403, text="fictional-secret"), PingResult("refused", 403)),
        (
            httpx.Response(429, headers={"Retry-After": "125"}),
            PingResult("rate_limit", 429, 125),
        ),
        (
            httpx.Response(429, headers={"Retry-After": "0000000000120"}),
            PingResult("rate_limit", 429, 120),
        ),
        (
            httpx.Response(
                429,
                headers={
                    "Date": "Sun, 06 Nov 1994 14:00:00 GMT",
                    "Retry-After": "Sun, 06 Nov 1994 14:02:00 GMT",
                },
            ),
            PingResult("rate_limit", 429, 120),
        ),
        (
            httpx.Response(429, headers={"Retry-After": "NaN"}),
            PingResult("rate_limit", 429),
        ),
        (httpx.Response(500), PingResult("http", 500)),
        (
            httpx.Response(200, headers={"Content-Type": "application/json"}),
            PingResult("success", 200),
        ),
        (
            httpx.Response(
                200, content=b" \r\n", headers={"Content-Type": "application/json"}
            ),
            PingResult("response", 200),
        ),
        (httpx.Response(200, text="  "), PingResult("response", 200)),
        (
            httpx.Response(200, json={"success": True}),
            PingResult("success", 200),
        ),
        (
            httpx.Response(200, json={"status": "success"}),
            PingResult("success", 200),
        ),
        (
            httpx.Response(
                200,
                text="Accepted request from Automation",
                headers={"Content-Type": "text/html; charset=utf-8"},
            ),
            PingResult("success", 200),
        ),
        (
            httpx.Response(202, text="Accepted request from Automation"),
            PingResult("queued", 202),
        ),
        (
            httpx.Response(200, text="Accepted request from Automation. Invalid key"),
            PingResult("response", 200),
        ),
        (
            httpx.Response(200, text="Accepted request from Error"),
            PingResult("response", 200),
        ),
        (
            httpx.Response(200, text="Unrecognized service reply"),
            PingResult("response", 200),
        ),
        (
            httpx.Response(200, json={"status": "processed"}),
            PingResult("response", 200),
        ),
        (
            httpx.Response(200, json={"ok": True, "message": "ERROR_INVALID_KEY"}),
            PingResult("response", 200),
        ),
        (httpx.Response(200, content=b"{"), PingResult("response", 200)),
        (
            httpx.Response(200, json={"error": "fictional-secret"}),
            PingResult("response", 200),
        ),
        (
            httpx.Response(200, json={"status": "failure"}),
            PingResult("response", 200),
        ),
        (
            httpx.Response(200, json={"status": "ERROR_INVALID_KEY"}),
            PingResult("response", 200),
        ),
        (
            httpx.Response(200, json={"message": "ERROR_INVALID_KEY"}),
            PingResult("response", 200),
        ),
        (
            httpx.Response(200, json={"code": "CHANNEL-NOT-FOUND"}),
            PingResult("response", 200),
        ),
        (
            httpx.Response(200, text="Error: fictional-secret"),
            PingResult("response", 200),
        ),
        (
            httpx.Response(200, text='Channel "fictional-secret" is not found!'),
            PingResult("response", 200),
        ),
    ],
)
async def test_classifies_response_without_retaining_its_body(
    response: httpx.Response, expected: PingResult
) -> None:
    client = SvitloBotClient(
        "fictional-secret",
        "Home Notify Bot 0.0.1",
        transport=httpx.MockTransport(lambda _: response),
    )
    result = await client.send(True)
    assert result == expected
    assert not re.search(r"fictional-secret|https?://", repr(result))


@pytest.mark.asyncio
async def test_rejects_compressed_response_before_reading_it() -> None:
    read = False
    encodings = []

    class CompressedBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal read
            read = True
            yield b"unused compressed body"

    def reply(request: httpx.Request) -> httpx.Response:
        encodings.append(request.headers["Accept-Encoding"])
        return httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=CompressedBody()
        )

    client = SvitloBotClient(
        "fictional-secret",
        "Home Notify Bot 0.0.1",
        transport=httpx.MockTransport(reply),
    )

    assert await client.send(True) == PingResult("response", 200)
    assert not read
    assert encodings == ["identity"]


@pytest.mark.asyncio
async def test_refusal_survives_a_response_close_error() -> None:
    class FailedClose(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b""

        async def aclose(self) -> None:
            raise httpx.ReadError("Fictional close error.")

    client = SvitloBotClient(
        "fictional-secret",
        "Home Notify Bot 0.0.1",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(403, stream=FailedClose())
        ),
    )

    assert await client.send(True) == PingResult("refused", 403)


@pytest.mark.asyncio
async def test_injected_transport_can_handle_successive_commands() -> None:
    class OfflineTransport(httpx.MockTransport):
        closed = False

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert not self.closed
            return await super().handle_async_request(request)

        async def aclose(self) -> None:
            self.closed = True

    async with OfflineTransport(lambda _: httpx.Response(200)) as transport:
        client = SvitloBotClient(
            "fictional-secret", "Home Notify Bot 0.0.1", transport=transport
        )
        assert await client.send(True) == PingResult("success", 200)
        assert await client.send(False) == PingResult("success", 200)
        assert not transport.closed
    assert transport.closed


@pytest.mark.asyncio
async def test_confirmed_ping_survives_a_transport_close_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailedCloseTransport(httpx.MockTransport):
        async def aclose(self) -> None:
            raise httpx.ReadError("Fictional transport close error.")

    monkeypatch.setattr(
        httpx,
        "AsyncHTTPTransport",
        lambda **_: FailedCloseTransport(lambda _: httpx.Response(200, text="OK")),
    )
    client = SvitloBotClient("fictional-secret", "Home Notify Bot 0.0.1")

    assert await client.send(True) == PingResult("success", 200)


@pytest.mark.asyncio
async def test_queued_status_survives_an_interrupted_response_body() -> None:
    class InterruptedBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"status":'
            raise httpx.ReadError("Fictional interrupted response.")

    client = SvitloBotClient(
        "fictional-secret",
        "Home Notify Bot 0.0.1",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(202, stream=InterruptedBody())
        ),
    )

    assert await client.send(True) == PingResult("queued", 202)


@pytest.mark.asyncio
async def test_respects_asctime_retry_after_in_utc() -> None:
    retry_at = datetime.now(UTC) + timedelta(minutes=10)
    client = SvitloBotClient(
        "fictional-secret",
        "Home Notify Bot 0.0.1",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                429, headers={"Retry-After": retry_at.ctime(), "Date": "invalid"}
            )
        ),
    )

    result = await client.send(True)

    assert result.category == "rate_limit"
    assert result.retry_after == pytest.approx(600, abs=3)


@pytest.mark.asyncio
async def test_httpx_request_logging_does_not_include_the_channel_key(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        assert request.url.params["channel_key"] == "fictional-private-marker"
        return httpx.Response(
            200,
            text="OK",
            extensions={
                "reason_phrase": b"fictional-private-marker https://other.invalid/"
            },
        )

    client = SvitloBotClient(
        "fictional-private-marker",
        "Home Notify Bot 0.0.1",
        transport=httpx.MockTransport(reply),
    )
    monkeypatch.setattr(logging.getLogger("httpx"), "propagate", True)
    with caplog.at_level("DEBUG", logger="httpx"):
        assert await client.send(True) == PingResult("success", 200)
    assert "HTTP Request: GET" in caplog.text
    assert "channel_key" not in caplog.text
    assert "fictional-private-marker" not in caplog.text
    assert "other.invalid" not in caplog.text


@pytest.mark.asyncio
async def test_wire_logging_does_not_include_the_channel_key(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_pool = httpcore.AsyncConnectionPool

    def pool(**kwargs: Any) -> httpcore.AsyncConnectionPool:
        response = (
            b"HTTP/1.1 302 Found\r\n"
            b"Location: /channelPing?channel_key=fictional-private-marker\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        return original_pool(
            network_backend=httpcore.AsyncMockBackend([response]), **kwargs
        )

    monkeypatch.setattr(httpcore, "AsyncConnectionPool", pool)
    logger = logging.getLogger("httpcore.http11")
    monkeypatch.setattr(logging.getLogger("httpcore"), "propagate", True)
    client = SvitloBotClient("fictional-private-marker", "Home Notify Bot 0.0.1")

    with caplog.at_level(logging.DEBUG, logger=logger.name):
        assert await client.send(True) == PingResult("http", 302)
        logger.debug("Another HTTP client's diagnostic")

    assert "fictional-private-marker" not in caplog.text
    assert "Another HTTP client's diagnostic" in caplog.text
