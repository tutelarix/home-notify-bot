import asyncio
from collections.abc import AsyncIterator
from datetime import datetime

import httpx
import pytest

from app.hikvision.hikvision_client import (
    HikvisionClient,
    HikvisionError,
    RecorderAuth,
    RecorderTransport,
)
from app.hikvision.hikvision_models import CameraEvent, EventKind

_STREAM = "/ISAPI/Event/notification/alertStream"
_CHANNELS = "/ISAPI/ContentMgmt/InputProxy/channels"
_CHANNEL_STATUS = f"{_CHANNELS}/status"
_EMPTY_CHANNEL_DOCUMENTS = {
    _CHANNELS: b"<InputProxyChannelList/>",
    _CHANNEL_STATUS: b"<InputProxyChannelStatusList/>",
}
_BASE_URL = "http://recorder.example.invalid"
_BOUNDARY = "fictional-boundary"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mime", "opening", "following", "expected", "reject"),
    [
        (
            "mixed",
            "boundary",
            "boundary",
            [EventKind.INTRUSION, EventKind.LINE_CROSSING],
            False,
        ),
        ("mixed", "unrelated", "unrelated", [], True),
        ("mixed", "boundary", "myboundary", [EventKind.INTRUSION], True),
        ("mixed", "myboundary", "boundary", [EventKind.INTRUSION], True),
        ("related", "boundary", "boundary", [], True),
    ],
)
async def test_recorder_placeholder_boundary_is_resolved_once(
    mime: str,
    opening: str,
    following: str,
    expected: list[EventKind],
    reject: bool,
) -> None:
    stream = b"Multipart preamble\r\n--myboundary \tx\r\n" + b"".join(
        _part(body, boundary=boundary, padding=" \t")
        for boundary, body in (
            (opening, _event("videoloss")),
            (opening, _event("fielddetection")),
            (following, _event("linedetection")),
        )
    )
    stream += f"--{following}--\t ".encode()

    class FragmentedStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for index in range(0, len(stream), 17):
                yield stream[index : index + 17]

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=FragmentedStream(),
            headers={"Content-Type": f"multipart/{mime};boundary=myboundary"},
        )

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        events = HikvisionClient(http).read_events()
        if not reject:
            assert [event.kind async for event in events] == expected
        else:
            assert [(await anext(events)).kind for _ in expected] == expected
            with pytest.raises(
                HikvisionError, match="Invalid recorder event stream boundary"
            ):
                await anext(events)


def _event(kind: str, state: str = "active") -> bytes:
    return (
        '<EventNotificationAlert xmlns="http://www.isapi.org/ver20/XMLSchema">'
        "<channelID/><dynChannelID>3</dynChannelID>"
        "<dateTime>2026-11-22T17:50:22+02:00</dateTime>"
        f"<eventState>{state}</eventState><eventType>{kind}</eventType>"
        "</EventNotificationAlert>"
    ).encode()


def _part(
    body: bytes,
    mime: str = "application/xml",
    *,
    with_length: bool = True,
    boundary: str = _BOUNDARY,
    padding: str = "",
) -> bytes:
    length = f"Content-Length: {len(body)}\r\n" if with_length else ""
    return (
        f"--{boundary}{padding}\r\nContent-Type: {mime}\r\n{length}\r\n".encode()
        + body
        + b"\r\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("over_limit", [False, True])
async def test_multipart_preamble_has_a_total_size_limit(over_limit: bool) -> None:
    preamble = b"xy\r\n" * (8 * 1024 // 4)
    if over_limit:
        preamble += b"\r\n"
    stream = (
        preamble + _part(_event("fielddetection")) + f"--{_BOUNDARY}--\r\n".encode()
    )

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=stream,
            headers={"Content-Type": f"multipart/mixed; boundary={_BOUNDARY}"},
        )

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        events = HikvisionClient(http).read_events()
        if over_limit:
            with pytest.raises(HikvisionError, match="preamble is too large"):
                await anext(events)
        else:
            assert [event.kind async for event in events] == [EventKind.INTRUSION]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("advertised", "opening", "ending", "body_size", "error"),
    [
        pytest.param(_BOUNDARY, _BOUNDARY, b"\r\n--%b--", 0, None, id="exact"),
        pytest.param("myboundary", "boundary", b"\r\n--%b--", 0, None, id="vendor"),
        pytest.param(
            _BOUNDARY,
            _BOUNDARY,
            b"\r\n--%b--" + b"\t" * (8 * 1024 - len(_BOUNDARY) - len(b"----")),
            256 * 1024,
            None,
            id="padded-eof-at-part-limit",
        ),
        pytest.param(
            _BOUNDARY,
            _BOUNDARY,
            b"\r\n--%b--",
            256 * 1024 + 1,
            "exceeds its size limit",
            id="over-limit",
        ),
        pytest.param(_BOUNDARY, _BOUNDARY, b"", 0, "Incomplete", id="missing"),
        pytest.param(_BOUNDARY, _BOUNDARY, b"\r\n--%b-", 0, "Incomplete", id="partial"),
        pytest.param(
            _BOUNDARY, _BOUNDARY, b"\r\n--%b--x", 0, "Incomplete", id="extra-byte"
        ),
        pytest.param(
            _BOUNDARY,
            _BOUNDARY,
            b"\r\n--%b-- \tx\r\n",
            0,
            "Incomplete",
            id="extra-byte-after-padding",
        ),
        pytest.param(
            _BOUNDARY,
            _BOUNDARY,
            b"\r\n--%b \t--",
            0,
            "Incomplete",
            id="padding-before-closing-dashes",
        ),
        pytest.param(
            _BOUNDARY,
            _BOUNDARY,
            b"\r\n--%b \t",
            0,
            "Incomplete",
            id="opening-without-line-break",
        ),
        pytest.param(
            _BOUNDARY,
            _BOUNDARY,
            b"\r\n--%b--" + b" \t" * 4096,
            0,
            "headers are too large",
            id="oversized-padding",
        ),
        pytest.param(
            _BOUNDARY, _BOUNDARY, b"\r\n--%b--\r", 0, "Incomplete", id="partial-crlf"
        ),
        pytest.param(
            _BOUNDARY, _BOUNDARY, b"--%b--", 0, "Incomplete", id="missing-line-break"
        ),
        pytest.param(
            "myboundary",
            "boundary",
            b"\r\n--my%b--",
            0,
            "Incomplete",
            id="wrong-boundary",
        ),
    ],
)
async def test_final_xml_without_content_length_requires_a_complete_delimiter(
    advertised: str, opening: str, ending: bytes, body_size: int, error: str | None
) -> None:
    xml = _event("fielddetection").ljust(body_size)
    part = _part(xml, with_length=False, boundary=opening).removesuffix(b"\r\n")
    closing = ending % opening.encode() if ending else b""

    class FragmentedStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for index in range(0, len(part), 4096):
                yield part[index : index + 4096]
            for byte in closing:
                yield bytes([byte])

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _STREAM
        return httpx.Response(
            200,
            stream=FragmentedStream(),
            headers={"Content-Type": f"multipart/mixed; boundary={advertised}"},
        )

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        events = HikvisionClient(http).read_events()
        if error:
            with pytest.raises(HikvisionError, match=error):
                await anext(events)
        else:
            stamp = datetime.fromisoformat("2026-11-22T17:50:22+02:00")
            assert [event async for event in events] == [
                CameraEvent(3, stamp, EventKind.INTRUSION)
            ]


class _Chunked(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        data = (
            _part(_event("fielddetection", "inactive"))
            + _part(_event("videoloss"))
            + _part(b"\x00\xff\xfe", "image/jpeg")
            + _part(
                b'<?xml version="1.0" encoding="unknown-encoding"?>'
                + _event("fielddetection")
            )
            + _part(
                _event("fielddetection").replace(
                    b"</EventNotificationAlert>",
                    f"<unused><![CDATA[\r\n--{_BOUNDARY} \tx\r\n]]></unused>"
                    "</EventNotificationAlert>".encode(),
                ),
                "application/xml ; charset=utf-8",
                with_length=False,
            )
            + _part(
                _event("linedetection").replace(
                    b"<channelID/>", b"<channelID>1</channelID>"
                ),
                padding=" \t",
            )
            + _part(
                _event("linedetection").replace(
                    b"<dynChannelID>3", b"<dynChannelID>1_0"
                )
            )
            + _part(
                _event("linedetection").replace(
                    b"2026-11-22T17:50:22+02:00", b"0001-01-01T00:00:00+02:00"
                )
            )
            + f"--{_BOUNDARY}-- \t\r\n".encode()
        )
        for index in range(0, len(data), 17):
            yield data[index : index + 17]


@pytest.mark.asyncio
async def test_digest_stream_with_chunked_events_and_camera_names() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path != _STREAM:
            assert request.url.path == "/ISAPI/ContentMgmt/InputProxy/channels"
            return httpx.Response(
                200,
                content=(
                    '<InputProxyChannelList xmlns="http://www.isapi.org/ver20/XMLSchema">'
                    "<InputProxyChannel><id>1</id></InputProxyChannel>"
                    "<InputProxyChannel><id>2</id><name>Hall&#10;&#x202E;fixture</name></InputProxyChannel>"
                    "<InputProxyChannel><id>3</id><name>Hall</name></InputProxyChannel>"
                    "</InputProxyChannelList>"
                ),
            )
        if "Authorization" not in request.headers:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="camera", nonce="fictional", qop="auth"'
                },
            )
        assert request.headers["Authorization"].startswith("Digest ")
        return httpx.Response(
            200,
            stream=_Chunked(),
            headers={"Content-Type": f'multipart/mixed; boundary="{_BOUNDARY}"'},
        )

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        auth=httpx.DigestAuth("fictional-operator", "fictional-password"),
        transport=httpx.MockTransport(respond),
    ) as http:
        client = HikvisionClient(http)
        assert await client.camera_names() == {3: "Hall"}
        events = [event async for event in client.read_events()]
    stamp = datetime.fromisoformat("2026-11-22T17:50:22+02:00")
    assert events == [
        CameraEvent(3, stamp, EventKind.INTRUSION),
        CameraEvent(3, stamp, EventKind.LINE_CROSSING),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("nested_status", [False, True], ids=["direct", "nested"])
async def test_camera_availability_matches_fresh_authenticated_statuses_by_id(
    nested_status: bool,
) -> None:
    requests: list[str] = []
    statuses = iter(
        (
            ("false", "true", "false", "true"),
            ("true", "false", "false", "false"),
            ("false", "false", "false", "false"),
        )
    )

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if "Authorization" not in request.headers:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="recorder", nonce="fictional", qop="auth"'
                },
            )
        assert request.headers["Authorization"].startswith("Digest ")
        requests.append(request.url.path)
        if request.url.path == _CHANNELS:
            return httpx.Response(
                200,
                text=(
                    '<InputProxyChannelList xmlns="http://www.isapi.org/ver20/XMLSchema">'
                    "<InputProxyChannel><id>11</id><name>Майстерня</name></InputProxyChannel>"
                    "<InputProxyChannel><id>12</id><name>Гараж</name></InputProxyChannel>"
                    "<InputProxyChannel><id>13</id><name>Сад</name></InputProxyChannel>"
                    "<InputProxyChannel><id>14</id><name>Ґанок</name></InputProxyChannel>"
                    "</InputProxyChannelList>"
                ),
            )
        assert request.url.path == _CHANNEL_STATUS
        entries = []
        for number, online in zip((14, 13, 12, 11), next(statuses), strict=True):
            flag = f"<isapi:online>{online}</isapi:online>"
            if nested_status:
                flag = f"<isapi:sourceInputPortDescriptor>{flag}</isapi:sourceInputPortDescriptor>"
            entries.append(
                f"<isapi:InputProxyChannelStatus><isapi:id>{number}</isapi:id>"
                f"{flag}</isapi:InputProxyChannelStatus>"
            )
        return httpx.Response(
            200,
            text=(
                '<isapi:InputProxyChannelStatusList xmlns:isapi="http://www.isapi.org/ver20/XMLSchema">'
                f"{''.join(entries)}</isapi:InputProxyChannelStatusList>"
            ),
        )

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        auth=RecorderAuth("fictional-operator", "fictional-password"),
        transport=httpx.MockTransport(respond),
    ) as http:
        client = HikvisionClient(http)
        initial = await client.camera_availability()
        later = await client.camera_availability()
        disconnected = await client.camera_availability()
    assert list(initial.online_cameras.items()) == [(11, "Майстерня"), (13, "Сад")]
    assert not initial.all_offline
    assert list(later.online_cameras.items()) == [(14, "Ґанок")]
    assert disconnected.all_offline
    assert requests == [_CHANNELS, _CHANNEL_STATUS] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entries", "states", "online_cameras", "all_offline"),
    [
        pytest.param(((1, "false"), (2, "0")), (False, False), {}, True, id="offline"),
        pytest.param(((1, "false"),), (False, None), {}, False, id="missing-status"),
        pytest.param(
            ((1, "standby"), (2, "1")),
            (None, True),
            {2: "Сад"},
            False,
            id="online-with-unrecognized-status",
        ),
        pytest.param(
            ((1, "true"), (1, "false"), (2, "true"), (55, "true")),
            (None, True),
            {2: "Сад"},
            False,
            id="ambiguous-and-unconfigured-status",
        ),
    ],
)
async def test_camera_availability_preserves_unknown_status(
    entries: tuple[tuple[int, str], ...],
    states: tuple[bool | None, ...],
    online_cameras: dict[int, str],
    all_offline: bool,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _CHANNELS:
            return httpx.Response(
                200,
                text=(
                    "<InputProxyChannelList>"
                    "<InputProxyChannel><id>1</id><name>Майстерня</name></InputProxyChannel>"
                    "<InputProxyChannel><id>2</id><name>Сад</name></InputProxyChannel>"
                    "</InputProxyChannelList>"
                ),
            )
        assert request.url.path == _CHANNEL_STATUS
        parts = "".join(
            f"<InputProxyChannelStatus><id>{number}</id><online>{online}</online>"
            "</InputProxyChannelStatus>"
            for number, online in entries
        )
        return httpx.Response(
            200,
            text=f"<InputProxyChannelStatusList>{parts}</InputProxyChannelStatusList>",
        )

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        availability = await HikvisionClient(http).camera_availability()
    assert tuple(channel.online for channel in availability.channels) == states
    assert availability.online_cameras == online_cameras
    assert availability.all_offline is all_offline


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("has_configured_channel", "extra_status", "expected_error"),
    [
        pytest.param(False, "", False, id="two-empty-lists"),
        pytest.param(
            False,
            "<id>2</id><online>true</online>",
            True,
            id="online-channel-missing-from-empty-list",
        ),
        pytest.param(
            True,
            "<id>2</id><online>true</online>",
            True,
            id="online-channel-missing-from-offline-list",
        ),
        pytest.param(True, "<id>2</id>", True, id="unmatched-channel-with-no-state"),
        pytest.param(
            False, "<online>true</online>", True, id="online-channel-with-no-id"
        ),
        pytest.param(
            False, "<id>2</id><online>false</online>", False, id="unmatched-offline"
        ),
    ],
)
async def test_camera_availability_rejects_contradictory_offline_evidence(
    has_configured_channel: bool, extra_status: str, expected_error: bool
) -> None:
    channels = ""
    statuses = ""
    if has_configured_channel:
        channels = "<InputProxyChannel><id>1</id><name>Сад</name></InputProxyChannel>"
        statuses = (
            "<InputProxyChannelStatus><id>1</id><online>false</online>"
            "</InputProxyChannelStatus>"
        )
    if extra_status:
        statuses += f"<InputProxyChannelStatus>{extra_status}</InputProxyChannelStatus>"
    documents = {
        _CHANNELS: f"<InputProxyChannelList>{channels}</InputProxyChannelList>",
        _CHANNEL_STATUS: (
            f"<InputProxyChannelStatusList>{statuses}</InputProxyChannelStatusList>"
        ),
    }

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=documents[request.url.path])

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        client = HikvisionClient(http)
        if expected_error:
            with pytest.raises(HikvisionError, match="could not be matched"):
                await client.camera_availability()
        else:
            availability = await client.camera_availability()
            assert not availability.channels
            assert availability.all_offline


@pytest.mark.asyncio
async def test_camera_availability_does_not_resolve_conflicting_online_fields() -> None:
    documents = {
        _CHANNELS: (
            "<InputProxyChannelList>"
            "<InputProxyChannel><id>1</id><name>Сад</name></InputProxyChannel>"
            "</InputProxyChannelList>"
        ),
        _CHANNEL_STATUS: (
            "<InputProxyChannelStatusList><InputProxyChannelStatus>"
            "<id>1</id><online>true</online>"
            "<sourceInputPortDescriptor><online>false</online></sourceInputPortDescriptor>"
            "</InputProxyChannelStatus></InputProxyChannelStatusList>"
        ),
    }

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=documents[request.url.path])

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        availability = await HikvisionClient(http).camera_availability()
    assert availability.channels[0].online is None
    assert availability.online_cameras == {}
    assert not availability.all_offline


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["http", "xml", "transport"])
async def test_camera_availability_does_not_hide_failed_status_read(error: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _CHANNELS:
            return httpx.Response(200, text="<InputProxyChannelList/>")
        assert request.url.path == _CHANNEL_STATUS
        if error == "http":
            return httpx.Response(503)
        if error == "transport":
            raise httpx.ReadTimeout("Fictional timeout.", request=request)
        return httpx.Response(200, text="<ResponseStatus/>")

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        with pytest.raises(HikvisionError) as exc:
            await HikvisionClient(http).camera_availability()
    assert exc.value.status_code == (503 if error == "http" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("slow_path", [_CHANNELS, _CHANNEL_STATUS])
async def test_camera_availability_bounds_each_recorder_request(
    slow_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal elapsed
        if request.url.path == slow_path:
            response_ready = asyncio.Event()
            loop.call_later(6, response_ready.set)
            elapsed += 6
            await response_ready.wait()
        return httpx.Response(200, content=_EMPTY_CHANNEL_DOCUMENTS[request.url.path])

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        with pytest.raises(HikvisionError, match="Unable to read the recorder"):
            await HikvisionClient(http).camera_availability()


@pytest.mark.asyncio
@pytest.mark.parametrize("oversized_path", [_CHANNELS, _CHANNEL_STATUS])
async def test_camera_availability_rejects_oversized_channel_documents(
    oversized_path: str,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        document = _EMPTY_CHANNEL_DOCUMENTS[request.url.path]
        if request.url.path == oversized_path:
            document += b" " * (256 * 1024)
        return httpx.Response(200, content=document)

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        with pytest.raises(HikvisionError, match="exceeds its size limit"):
            await HikvisionClient(http).camera_availability()


@pytest.mark.asyncio
async def test_failed_stream_reconnects_with_bounded_waits() -> None:
    statuses = iter((403, 503, 503, 200))
    failures: list[HikvisionError] = []
    delays: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _STREAM
        status = next(statuses)
        return httpx.Response(
            status,
            stream=_Chunked(),
            headers={"Content-Type": f"multipart/mixed; boundary={_BOUNDARY}"},
        )

    async def sleep(delay: float) -> None:
        delays.append(delay)

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        events = HikvisionClient(http).watch(on_failure=failures.append, sleep=sleep)
        try:
            assert (await anext(events)).kind is EventKind.INTRUSION
        finally:
            await events.aclose()
    assert [failure.status_code for failure in failures] == [403, 503, 503]
    assert 0 < delays[1] < delays[2] <= delays[0] <= 60
    assert _BASE_URL not in str(failures[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "challenge", ['qop="auth-int"', 'algorithm="unknown"', "broken"]
)
async def test_invalid_digest_challenge_reports_a_safe_error(challenge: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": f'Digest realm="camera", nonce="fictional", {challenge}'
            },
        )

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        auth=RecorderAuth("fictional-operator", "fictional-password"),
        transport=httpx.MockTransport(respond),
    ) as http:
        with pytest.raises(HikvisionError) as failure:
            await anext(HikvisionClient(http).read_events())
    assert failure.value.status_code == (None if challenge == "broken" else 401)
    assert "fictional" not in str(failure.value)


@pytest.mark.asyncio
async def test_digest_challenge_cannot_exceed_the_read_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = 0
    closed = False

    class LargeChallenge(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal read
            for _ in range(10):
                read += 1
                yield b"x" * 65536

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    async def response(
        self: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        return httpx.Response(
            401,
            stream=LargeChallenge(),
            headers={
                "WWW-Authenticate": 'Digest realm="camera", nonce="fictional", qop="auth"'
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", response)
    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        auth=httpx.DigestAuth("fictional-operator", "fictional-password"),
        transport=RecorderTransport(),
    ) as http:
        with pytest.raises(HikvisionError, match="connection failed"):
            await anext(HikvisionClient(http).read_events())
    assert read < 10
    assert closed


@pytest.mark.asyncio
async def test_encoded_success_response_is_closed_without_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = False
    closed = False

    class EncodedResponse(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal read
            read = True
            yield b"encoded body"

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    async def response(
        self: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx.Response(
            200,
            stream=EncodedResponse(),
            headers={
                "Content-Encoding": "gzip",
                "Content-Type": f"multipart/mixed; boundary={_BOUNDARY}",
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", response)
    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        headers={"Accept-Encoding": "identity"},
        transport=RecorderTransport(),
    ) as http:
        with pytest.raises(HikvisionError, match="connection failed"):
            await anext(HikvisionClient(http).read_events())
    assert not read
    assert closed
