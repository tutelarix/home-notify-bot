import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.hikvision.hikvision_client import (
    HikvisionClient,
    HikvisionError,
    RecorderAuth,
    RecorderTransport,
)
from app.hikvision.hikvision_models import (
    CameraEvent,
    EventKind,
    ObstructionRecovery,
    decode_event,
)

_STREAM = "/ISAPI/Event/notification/alertStream"
_ALARM_JOURNAL = "/ISAPI/ContentMgmt/logSearch"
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
async def test_obstruction_events_are_opt_in_until_the_consumer_handles_them() -> None:
    body = (
        _part(_event("shelteralarm", "inactive"))
        + _part(_event("shelteralarm"))
        + _part(_event("linedetection"))
        + f"--{_BOUNDARY}--\r\n".encode()
    )

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _STREAM
        return httpx.Response(
            200,
            content=body,
            headers={"Content-Type": f"multipart/mixed; boundary={_BOUNDARY}"},
        )

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        client = HikvisionClient(http)
        ordinary = [event.kind async for event in client.read_events()]
        events = [
            event async for event in client.read_events(include_obstructions=True)
        ]

    assert ordinary == [EventKind.LINE_CROSSING]
    assert events == [
        CameraEvent(
            3,
            datetime.fromisoformat("2026-11-22T17:50:22+02:00"),
            EventKind.OBSTRUCTION,
        ),
        CameraEvent(
            3,
            datetime.fromisoformat("2026-11-22T17:50:22+02:00"),
            EventKind.LINE_CROSSING,
        ),
    ]
    assert decode_event(_event("shelteralarm")) is None
    assert decode_event(_event("shelteralarm"), include_obstructions=True) == events[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        b"<dynChannelID>2</dynChannelID>",
        b"<eventState>inactive</eventState>",
        b"<dateTime>2026-11-22T17:50:29+02:00</dateTime>",
    ],
    ids=["channel", "state", "time"],
)
async def test_obstruction_stream_rejects_conflicting_fields(field: bytes) -> None:
    conflict = _event("shelteralarm").replace(
        b"</EventNotificationAlert>", field + b"</EventNotificationAlert>"
    )
    body = (
        _part(conflict)
        + _part(_event("linedetection"))
        + f"--{_BOUNDARY}--\r\n".encode()
    )

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                content=body,
                headers={"Content-Type": f"multipart/mixed; boundary={_BOUNDARY}"},
            )
        ),
    ) as http:
        kinds = [
            event.kind
            async for event in HikvisionClient(http).read_events(
                include_obstructions=True
            )
        ]

    assert kinds == [EventKind.LINE_CROSSING]


def _alarm_item(
    kind: str, channel: int, time: str, *, local_id: str = "", date: str = "2026-11-22"
) -> str:
    return (
        "<searchMatchItem><logDescriptor>"
        f"<metaId>log.hikvision.com/Alarm/{kind}/{channel}</metaId>"
        f"<localId>{local_id or f'D{channel}'}</localId>"
        f"<StartDateTime>{date}T{time}Z</StartDateTime>"
        "</logDescriptor></searchMatchItem>"
    )


def _alarm_result(
    state: str,
    *items: str,
    search_id: str | None = None,
    count: int | None = None,
) -> bytes:
    echoed_search = f"<searchID>{search_id}</searchID>" if search_id else ""
    reported_count = count if count is not None else len(items)
    success = "false" if state == "NO MATCHES" else "true"
    return (
        '<CMSearchResult xmlns="http://www.isapi.org/ver20/XMLSchema">'
        f"{echoed_search}<responseStatus>{success}</responseStatus>"
        f"<responseStatusStrg>{state}</responseStatusStrg>"
        f"<numOfMatches>{reported_count}</numOfMatches>"
        f"<matchList>{''.join(items)}</matchList></CMSearchResult>"
    ).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("offset_minutes", [120, 330])
async def test_obstruction_journal_matches_recorder_clock_channel_and_start_across_pages(
    offset_minutes: int,
) -> None:
    zone = timezone(timedelta(minutes=offset_minutes))
    before = datetime(2026, 11, 22, 17, 50, 0, tzinfo=zone)
    start = before + timedelta(seconds=22)
    end = before + timedelta(minutes=1)
    event = CameraEvent(2, start, EventKind.OBSTRUCTION)
    searches: list[str] = []
    positions: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _ALARM_JOURNAL
        assert request.method == "POST"
        if "Authorization" not in request.headers:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="camera", nonce="fictional", qop="auth"'
                },
            )
        assert request.headers["Authorization"].startswith("Digest ")
        query = ElementTree.fromstring(request.content)
        assert query.tag == "CMSearchDescription"
        assert query.findtext("metaId") == "log.hikvision.com/Alarm"
        assert query.findtext("timeSpanList/timeSpan/startTime") == before.isoformat()
        assert query.findtext("timeSpanList/timeSpan/endTime") == end.isoformat()
        assert int(query.findtext("maxResults", "0")) > 0
        searches.append(query.findtext("searchID", ""))
        position = int(query.findtext("searchResultPostion", "-1"))
        positions.append(position)
        if position == 0:
            return httpx.Response(
                200,
                content=_alarm_result(
                    "MORE",
                    _alarm_item("hideStart", 2, "17:50:01"),
                    _alarm_item("hideStop", 2, "17:50:05"),
                    _alarm_item("hideStart", 2, "17:50:22"),
                    _alarm_item("hideStop", 3, "17:50:24"),
                    _alarm_item("linedetection", 2, "17:50:25"),
                    search_id=searches[-1],
                ),
            )
        assert position == 5
        return httpx.Response(
            200,
            content=_alarm_result(
                "OK", _alarm_item("hideStop", 2, "17:50:29"), search_id=searches[-1]
            ),
        )

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        auth=RecorderAuth("fictional-operator", "fictional-password"),
        transport=httpx.MockTransport(respond),
    ) as http:
        journal = await HikvisionClient(http).obstruction_journal(
            before, end, zone=zone
        )

    assert positions == [0, 5]
    assert searches[0] and searches[0] == searches[1]
    assert journal.next_cursor is None
    assert journal.recovery_for(event) == ObstructionRecovery(
        start.astimezone(UTC), (start + timedelta(seconds=7)).astimezone(UTC)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "items",
    [
        (),
        (_alarm_item("hideStop", 2, "17:50:29"),),
        (
            _alarm_item("hideStart", 2, "17:50:22"),
            _alarm_item("hideStop", 3, "17:50:29"),
        ),
        (
            _alarm_item("hideStart", 2, "17:50:22"),
            _alarm_item("hideStart", 2, "17:50:26"),
            _alarm_item("hideStop", 2, "17:50:29"),
        ),
        (
            _alarm_item("hideStart", 2, "17:50:22"),
            _alarm_item("hideStart", 2, "17:50:22"),
            _alarm_item("hideStop", 2, "17:50:29"),
        ),
        (
            _alarm_item("hideStart", 2, "17:50:20"),
            _alarm_item("hideStart", 2, "17:50:22"),
            _alarm_item("hideStop", 2, "17:50:29"),
        ),
        (
            _alarm_item("hideStart", 2, "17:50:19"),
            _alarm_item("hideStart", 2, "17:50:20"),
            _alarm_item("hideStop", 2, "17:50:21"),
            _alarm_item("hideStart", 2, "17:50:22"),
            _alarm_item("hideStop", 2, "17:50:29"),
        ),
        (
            _alarm_item("hideStart", 2, "17:50:22"),
            _alarm_item("hideStop", 2, "17:50:29"),
            _alarm_item("hideStop", 2, "17:50:31"),
            _alarm_item("hideStart", 2, "17:50:33"),
        ),
    ],
    ids=[
        "empty",
        "no-start",
        "other-channel",
        "second-start",
        "two-start-records-at-the-same-time",
        "unclosed-start",
        "ambiguous-preceding-starts",
        "multiple-stops-before-next-start",
    ],
)
async def test_obstruction_journal_requires_an_unambiguous_pair(
    items: tuple[str, ...],
) -> None:
    start = datetime(2026, 11, 22, 17, 50, 22, tzinfo=UTC)
    event = CameraEvent(2, start, EventKind.OBSTRUCTION)

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=_alarm_result("OK" if items else "NO MATCHES", *items)
        )

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        journal = await HikvisionClient(http).obstruction_journal(
            start - timedelta(seconds=5), start + timedelta(minutes=1), zone=UTC
        )

    assert journal.next_cursor is None
    assert journal.recovery_for(event) is None


@pytest.mark.asyncio
async def test_ambiguous_stops_do_not_hide_the_next_obstruction_episode() -> None:
    first = datetime(2026, 11, 22, 17, 50, 22, tzinfo=UTC)
    second = first + timedelta(seconds=11)
    stopped = second + timedelta(seconds=7)
    body = _alarm_result(
        "OK",
        _alarm_item("hideStart", 2, "17:50:22"),
        _alarm_item("hideStop", 2, "17:50:29"),
        _alarm_item("hideStop", 2, "17:50:31"),
        _alarm_item("hideStart", 2, "17:50:33"),
        _alarm_item("hideStop", 2, "17:50:40"),
    )

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body)),
    ) as http:
        journal = await HikvisionClient(http).obstruction_journal(
            first, stopped, zone=UTC
        )

    assert journal.recovery_for(CameraEvent(2, first, EventKind.OBSTRUCTION)) is None
    assert journal.recovery_for(CameraEvent(2, second, EventKind.OBSTRUCTION)) == (
        ObstructionRecovery(second, stopped)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_ended", [True, False], ids=["closed", "still-open"])
async def test_earlier_same_second_boundaries_only_block_an_unclosed_episode(
    prior_ended: bool,
) -> None:
    first = datetime(2026, 11, 22, 17, 50, 10, tzinfo=UTC)
    shared_second = first + timedelta(seconds=3)
    opening = first + timedelta(seconds=12)
    stopped = opening + timedelta(seconds=7)
    earlier = [
        _alarm_item("hideStart", 2, "17:50:10"),
        _alarm_item("hideStop", 2, "17:50:13"),
        _alarm_item("hideStart", 2, "17:50:13"),
    ]
    if prior_ended:
        earlier.append(_alarm_item("hideStop", 2, "17:50:18"))
    body = _alarm_result(
        "OK",
        *earlier,
        _alarm_item("hideStart", 2, "17:50:22"),
        _alarm_item("hideStop", 2, "17:50:29"),
    )

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body)),
    ) as http:
        journal = await HikvisionClient(http).obstruction_journal(
            first, stopped, zone=UTC
        )

    assert journal.recovery_for(CameraEvent(2, first, EventKind.OBSTRUCTION)) is None
    assert (
        journal.recovery_for(CameraEvent(2, shared_second, EventKind.OBSTRUCTION))
        is None
    )
    assert journal.recovery_for(CameraEvent(2, opening, EventKind.OBSTRUCTION)) == (
        ObstructionRecovery(opening, stopped) if prior_ended else None
    )


@pytest.mark.asyncio
async def test_obstruction_journal_unavailable_preserves_status() -> None:
    start = datetime(2026, 11, 22, 17, 50, 22, tzinfo=UTC)

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, content=b"private recorder response")

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        with pytest.raises(HikvisionError) as failure:
            await HikvisionClient(http).obstruction_journal(
                start, start + timedelta(minutes=1), zone=UTC
            )

    assert failure.value.status_code == 503
    assert "private recorder response" not in str(failure.value)


@pytest.mark.asyncio
async def test_obstruction_journal_resumes_after_bounded_batch() -> None:
    start = datetime(2026, 11, 22, 17, 50, 22, tzinfo=UTC)
    event = CameraEvent(2, start, EventKind.OBSTRUCTION)
    requested: list[int] = []
    searches: set[str] = set()
    pages = (
        _alarm_result("MORE", _alarm_item("hideStart", 2, "17:50:22")),
        _alarm_result("MORE", _alarm_item("hideStop", 2, "17:50:29")),
        _alarm_result("MORE", _alarm_item("linedetection", 2, "17:50:30")),
        _alarm_result("MORE", _alarm_item("linedetection", 2, "17:50:31")),
        _alarm_result("OK", _alarm_item("linedetection", 2, "17:50:32")),
    )

    def respond(request: httpx.Request) -> httpx.Response:
        query = ElementTree.fromstring(request.content)
        position = int(query.findtext("searchResultPostion", "-1"))
        requested.append(position)
        searches.add(query.findtext("searchID", ""))
        return httpx.Response(200, content=pages[position])

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        client = HikvisionClient(http)
        end = start + timedelta(minutes=1)
        partial = await client.obstruction_journal(start, end, zone=UTC)
        assert requested == [0, 1, 2, 3]
        assert partial.next_cursor is not None
        assert partial.recovery_for(event) is None
        with pytest.raises(ValueError, match="continuation does not match"):
            await HikvisionClient(http).obstruction_journal(
                start, end, zone=UTC, previous=partial
            )
        complete = await client.obstruction_journal(
            start, end, zone=UTC, previous=partial
        )

    assert requested == [0, 1, 2, 3, 4]
    assert len(searches) == 1 and "" not in searches
    assert complete.next_cursor is None
    assert complete.recovery_for(event) == ObstructionRecovery(
        start, start + timedelta(seconds=7)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        _alarm_result("MORE"),
        _alarm_result("OK", _alarm_item("hideStop", 2, "17:50:29", local_id="D3")),
        _alarm_result(
            "OK",
            _alarm_item("hideStart", 2, "17:50:22"),
            _alarm_item("hideStart", 2, "17:50:26").replace(
                "<metaId>log.hikvision.com/Alarm/hideStart/2</metaId>", ""
            ),
            _alarm_item("hideStop", 2, "17:50:29"),
        ),
        _alarm_result("OK") + b" " * (256 * 1024),
    ],
    ids=["no-page-progress", "conflicting-channels", "missing-alarm-type", "too-large"],
)
async def test_obstruction_journal_reports_unusable_page(body: bytes) -> None:
    start = datetime(2026, 11, 22, 17, 50, 22, tzinfo=UTC)

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        with pytest.raises(HikvisionError, match="alarm journal"):
            await HikvisionClient(http).obstruction_journal(
                start, start + timedelta(minutes=1), zone=UTC
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "conflict",
    [
        "clock",
        "channel",
        "descriptor",
        "page-state",
        "match-list",
        "empty-alarm-type",
        "malformed-alarm-type",
    ],
)
async def test_obstruction_journal_rejects_conflicting_xml(conflict: str) -> None:
    start = datetime(2026, 11, 22, 17, 50, 22, tzinfo=UTC)
    opening = _alarm_item("hideStart", 2, "17:50:22")
    closing = _alarm_item("hideStop", 2, "17:50:29")
    complete = _alarm_result("OK", opening, closing)
    body = {
        "clock": complete.replace(
            b"17:50:29Z</StartDateTime>",
            b"17:50:29Z</StartDateTime><StartDateTime>2026-11-22T17:50:35Z</StartDateTime>",
        ),
        "channel": _alarm_result(
            "OK",
            opening,
            closing.replace("</localId>", "</localId><localId>D3</localId>"),
        ),
        "descriptor": _alarm_result(
            "OK",
            opening,
            closing.removesuffix("</searchMatchItem>")
            + _alarm_item("hideStart", 2, "17:50:29").removeprefix("<searchMatchItem>"),
        ),
        "page-state": complete.replace(
            b"</responseStatusStrg>",
            b"</responseStatusStrg><responseStatusStrg>MORE</responseStatusStrg>",
        ),
        "match-list": complete.replace(
            b"</matchList>",
            b"</matchList><matchList/>",
        ),
        "empty-alarm-type": _alarm_result(
            "OK", opening, _alarm_item("", 2, "17:50:26"), closing
        ),
        "malformed-alarm-type": _alarm_result(
            "OK", opening, _alarm_item("hideStart ", 2, "17:50:26"), closing
        ),
    }[conflict]

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body)),
    ) as http:
        with pytest.raises(HikvisionError, match="alarm journal"):
            await HikvisionClient(http).obstruction_journal(
                start, start + timedelta(minutes=1), zone=UTC
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", ["search-id", "count", "empty", "repeat", "reordered", "partial-repeat"]
)
async def test_obstruction_journal_rejects_inconsistent_pagination(error: str) -> None:
    opening = _alarm_item("hideStart", 2, "17:50:22")
    closing = _alarm_item("hideStop", 2, "17:50:29")
    start = datetime(2026, 11, 22, 17, 50, 22, tzinfo=UTC)
    first = _alarm_result("MORE", opening, closing)
    follow_up = {
        "search-id": _alarm_result(
            "OK", closing, search_id="c0a80100-0000-4000-8000-000000000001"
        ),
        "count": _alarm_result("OK", closing, count=3),
        "empty": _alarm_result("NO MATCHES"),
        "repeat": first,
        "partial-repeat": _alarm_result("OK", closing),
        "reordered": _alarm_result(
            "OK", f"\n  {closing}", opening.replace("><", ">\n  <")
        ),
    }[error]
    pages = iter((first, follow_up))

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=next(pages))
        ),
    ) as http:
        with pytest.raises(HikvisionError, match="alarm journal page"):
            await HikvisionClient(http).obstruction_journal(
                start, start + timedelta(minutes=1), zone=UTC
            )


@pytest.mark.asyncio
async def test_resumed_obstruction_journal_rejects_partial_overlap() -> None:
    start = datetime(2026, 11, 22, 17, 50, 22, tzinfo=UTC)
    close = _alarm_item("hideStop", 2, "17:50:29")
    pages = iter(
        (
            _alarm_result("MORE", _alarm_item("hideStart", 2, "17:50:22"), close),
            _alarm_result("MORE", _alarm_item("linedetection", 2, "17:50:30")),
            _alarm_result("MORE", _alarm_item("linedetection", 2, "17:50:31")),
            _alarm_result("MORE", _alarm_item("linedetection", 2, "17:50:32")),
            _alarm_result("OK", _alarm_item("linedetection", 2, "17:50:33"), close),
        )
    )

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=next(pages))
        ),
    ) as http:
        client = HikvisionClient(http)
        end = start + timedelta(minutes=1)
        partial = await client.obstruction_journal(start, end, zone=UTC)
        assert partial.next_cursor is not None
        with pytest.raises(HikvisionError, match="alarm journal page"):
            await client.obstruction_journal(start, end, zone=UTC, previous=partial)


@pytest.mark.asyncio
async def test_obstruction_journal_keeps_order_within_a_second() -> None:
    start = datetime(2026, 11, 22, 17, 50, 22, tzinfo=UTC)
    opening = _alarm_item("hideStart", 2, "17:50:22.100")
    closing = _alarm_item("hideStop", 2, "17:50:22.800")

    def respond(request: httpx.Request) -> httpx.Response:
        assert (
            ElementTree.fromstring(request.content).findtext(
                "timeSpanList/timeSpan/endTime"
            )
            == "2026-11-22T17:50:23+00:00"
        )
        return httpx.Response(200, content=_alarm_result("OK", closing, opening))

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        client = HikvisionClient(http)
        with pytest.raises(ValueError, match="interval is reversed"):
            await client.obstruction_journal(
                start + timedelta(milliseconds=50), start, zone=UTC
            )
        journal = await client.obstruction_journal(
            start, start + timedelta(milliseconds=900), zone=UTC
        )

    assert journal.recovery_for(CameraEvent(2, start, EventKind.OBSTRUCTION)) == (
        ObstructionRecovery(
            start + timedelta(milliseconds=100), start + timedelta(milliseconds=800)
        )
    )
    assert (
        journal.recovery_for(
            CameraEvent(2, start + timedelta(milliseconds=900), EventKind.OBSTRUCTION)
        )
        is None
    )


@pytest.mark.asyncio
async def test_precise_stream_times_match_separate_episodes_in_the_same_second() -> (
    None
):
    start = datetime(2026, 11, 22, 17, 50, 22, tzinfo=UTC)
    page = _alarm_result(
        "OK",
        _alarm_item("hideStart", 2, "17:50:22.100"),
        _alarm_item("hideStop", 2, "17:50:22.300"),
        _alarm_item("hideStart", 2, "17:50:22.600"),
        _alarm_item("hideStop", 2, "17:50:22.800"),
    )
    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=page)),
    ) as http:
        journal = await HikvisionClient(http).obstruction_journal(
            start, start + timedelta(seconds=1), zone=UTC
        )

    for opening_ms, stop_ms in ((100, 300), (600, 800)):
        opening = start + timedelta(milliseconds=opening_ms)
        event = CameraEvent(2, opening, EventKind.OBSTRUCTION)
        assert journal.recovery_for(event) == ObstructionRecovery(
            opening, start + timedelta(milliseconds=stop_ms)
        )
    for event_ms in (0, 400):
        assert (
            journal.recovery_for(
                CameraEvent(
                    2, start + timedelta(milliseconds=event_ms), EventKind.OBSTRUCTION
                )
            )
            is None
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_time", ["03:00:00", None], ids=["repeated-hour", "date-only"]
)
async def test_obstruction_journal_keeps_other_cameras_with_valid_times(
    bad_time: str | None,
) -> None:
    zone = ZoneInfo("Europe/Kyiv")
    day = "2026-10-25"
    start = datetime(2026, 10, 25, 4, 0, 0, tzinfo=zone)
    stop = _alarm_item("hideStop", 3, bad_time or "04:00:05", date=day)
    if bad_time is None:
        stop = stop.replace("T04:00:05", "")

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_alarm_result(
                "OK",
                _alarm_item("hideStart", 3, "04:00:00", date=day),
                stop,
                _alarm_item("hideStart", 2, "04:00:00", date=day),
                _alarm_item("hideStop", 2, "04:00:05", date=day),
            ),
        )

    async with httpx.AsyncClient(
        base_url=_BASE_URL, transport=httpx.MockTransport(respond)
    ) as http:
        journal = await HikvisionClient(http).obstruction_journal(
            start - timedelta(hours=3), start + timedelta(minutes=1), zone=zone
        )

    assert journal.recovery_for(CameraEvent(3, start, EventKind.OBSTRUCTION)) is None
    assert journal.recovery_for(CameraEvent(2, start, EventKind.OBSTRUCTION)) == (
        ObstructionRecovery(
            start.astimezone(UTC), start.astimezone(UTC) + timedelta(seconds=5)
        )
    )


@pytest.mark.asyncio
async def test_obstruction_journal_does_not_turn_a_date_into_a_midnight_stop() -> None:
    start = datetime(2026, 11, 22, 23, 59, 55, tzinfo=UTC)
    opening = _alarm_item("hideStart", 2, "23:59:55")
    closing = _alarm_item("hideStop", 2, "00:00:00", date="2026-11-23").replace(
        "T00:00:00", ""
    )

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=_alarm_result("OK", opening, closing))
        ),
    ) as http:
        journal = await HikvisionClient(http).obstruction_journal(
            start, start + timedelta(minutes=1), zone=UTC
        )

    assert journal.recovery_for(CameraEvent(2, start, EventKind.OBSTRUCTION)) is None


@pytest.mark.asyncio
async def test_obstruction_journal_does_not_normalize_an_invalid_utc_offset() -> None:
    zone = timezone(timedelta(hours=2))
    start = datetime(2026, 11, 22, 17, 50, 22, tzinfo=zone)
    opening = _alarm_item("hideStart", 2, "17:50:22")
    closing = _alarm_item("hideStop", 2, "17:50:29").replace("29Z", "29+01:60")

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=_alarm_result("OK", opening, closing))
        ),
    ) as http:
        journal = await HikvisionClient(http).obstruction_journal(
            start, start + timedelta(minutes=1), zone=zone
        )

    assert journal.recovery_for(CameraEvent(2, start, EventKind.OBSTRUCTION)) is None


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
