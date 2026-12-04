"""
Read Hikvision recorder events and channel data over an authenticated HTTP session.
"""

import asyncio
import re
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
)
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, tzinfo
from email.message import Message
from functools import partial
from hashlib import sha256
from uuid import UUID, uuid4
from xml.etree.ElementTree import (
    Element,
    ParseError,
    SubElement,
    canonicalize,
    tostring,
)

import httpx

from app.hikvision.hikvision_models import (
    CameraEvent,
    ObstructionJournal,
    ObstructionJournalCursor,
    decode_camera_name,
    decode_channel_id,
    decode_event,
    decode_obstruction_record,
    decode_recorder_text,
    decode_xml,
)

_EVENT_PATH = "/ISAPI/Event/notification/alertStream"
_ALARM_JOURNAL_PATH = "/ISAPI/ContentMgmt/logSearch"
_ALARM_JOURNAL_PAGE_SIZE = 50
_ALARM_JOURNAL_PAGES_PER_READ = 4
_CHANNELS_PATH = "/ISAPI/ContentMgmt/InputProxy/channels"
_CHANNEL_STATUS_PATH = f"{_CHANNELS_PATH}/status"
_ONLINE_VALUES = {"true": True, "1": True, "false": False, "0": False}
_STREAM_READ_TIMEOUT_SECONDS = 45
_REQUEST_TIMEOUT_SECONDS = 5
# The availability snapshot reads the channel list, then the status list.
CAMERA_AVAILABILITY_BUDGET_SECONDS = 2 * _REQUEST_TIMEOUT_SECONDS
_INITIAL_RECONNECT_DELAY_SECONDS = 2
_MAX_RECONNECT_DELAY_SECONDS = 60
_XML_MAX_BYTES = 256 * 1024
_MEDIA_MAX_BYTES = 16 * 1024 * 1024
_HEADER_LIMIT_BYTES = 8 * 1024
_PREAMBLE_LIMIT_BYTES = 8 * 1024
_MAX_BOUNDARY_BYTES = 70
_STREAM_CHUNK_BYTES = 8 * 1024
_DELIMITER_SUFFIX = re.compile(rb"(--)?[ \t]*(?:\r?\n)?")


class RecorderAuthenticationError(httpx.ProtocolError):
    """
    Report an unsupported recorder authentication challenge.
    """


class RecorderAuth(httpx.Auth):
    """
    Reuse Digest authentication while discarding unsupported cached challenges.
    """

    def __init__(self, username: str, password: str) -> None:
        self._new_digest = partial(httpx.DigestAuth, username, password)
        self._digest = self._new_digest()

    def auth_flow(
        self, request: httpx.Request
    ) -> Generator[httpx.Request, httpx.Response]:
        """
        Authenticate with Digest and clear the cached challenge on failure.

        :param request: Request to the recorder.
        :return: Requests required by the Digest exchange.
        :raises RecorderAuthenticationError: If the Digest challenge is unsupported.
        """
        digest = self._digest
        try:
            yield from digest.auth_flow(request)
        except Exception as error:
            if self._digest is digest:
                self._digest = self._new_digest()
            if isinstance(error, (KeyError, NotImplementedError, httpx.ProtocolError)):
                raise RecorderAuthenticationError(
                    "Recorder authentication is unsupported.", request=request
                ) from None
            raise


class _AuthChallenge(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        size = 0
        async for chunk in self._stream:
            size += len(chunk)
            if size > _XML_MAX_BYTES:
                raise httpx.ReadError("Recorder authentication response is too large.")
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


class RecorderTransport(httpx.AsyncHTTPTransport):
    """
    Require identity encoding and limit Digest challenge bodies.
    """

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """
        Send a recorder request and validate the response before HTTPX reads it.

        :param request: Request to the configured recorder.
        :return: Original response with a limited stream for a 401 challenge.
        :raises httpx.ReadError: If the response uses non-identity encoding.
        """
        response = await super().handle_async_request(request)
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            await response.aclose()
            raise httpx.ReadError("Encoded recorder response.")
        if response.status_code == 401 and isinstance(
            response.stream, httpx.AsyncByteStream
        ):
            response.stream = _AuthChallenge(response.stream)
        return response


class HikvisionError(Exception):
    """
    Report a source failure without including a recorder URL or raw response.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self._status_code = status_code

    @property
    def status_code(self) -> int | None:
        """
        Get the HTTP status when the recorder rejected the request.

        :return: HTTP status or None for a transport or format failure.
        """
        return self._status_code


def _closing_delimiter(data: bytes | bytearray, start: int, end: int) -> bool | None:
    match = _DELIMITER_SUFFIX.fullmatch(data, start, end)
    if match is None:
        return None
    if match[1] is not None:
        return True
    return False if data.endswith(b"\n", start, end) else None


class _Parts:
    def __init__(self, chunks: AsyncIterator[bytes]) -> None:
        self._chunks = chunks
        self._buffer = bytearray()

    async def _receive(self) -> bool:
        chunk = await anext(self._chunks, None)
        if chunk is None:
            return False
        self._buffer.extend(chunk)
        return True

    async def _line_end(self, start: int, limit: int) -> int:
        while True:
            index = self._buffer.find(b"\n", start)
            if index >= 0:
                return index + 1
            start = len(self._buffer)
            if start > limit or not await self._receive():
                return start

    async def _line(self, *, allow_eof: bool = False) -> bytes | None:
        size = await self._line_end(0, _HEADER_LIMIT_BYTES)
        if size > _HEADER_LIMIT_BYTES:
            raise HikvisionError("Recorder event stream headers are too large.")
        if not size or (not allow_eof and not self._buffer.endswith(b"\n", 0, size)):
            return None
        value = bytes(self._buffer[:size])
        del self._buffer[:size]
        return value

    async def xml_parts(
        self, boundary: bytes, alternate: bytes | None
    ) -> AsyncIterator[bytes]:
        delimiter: re.Pattern[bytes] | None = None
        preamble_size = 0
        while (line := await self._line(allow_eof=True)) is not None:
            closing = (
                _closing_delimiter(line, len(boundary), len(line))
                if line.startswith(boundary)
                else None
            )
            if delimiter is None:
                # Some recorder firmware advertises a placeholder but writes
                # the other delimiter consistently from the first part onward.
                if (
                    closing is None
                    and alternate is not None
                    and line.startswith(alternate)
                ):
                    closing = _closing_delimiter(line, len(alternate), len(line))
                    if closing is not None:
                        boundary = alternate
                if closing is None:
                    preamble_size += len(line)
                    if preamble_size > _PREAMBLE_LIMIT_BYTES:
                        raise HikvisionError(
                            "Recorder event stream preamble is too large."
                        )
                    continue
                delimiter = re.compile(
                    rb"\r?\n(?=(?P<marker>" + re.escape(boundary) + rb"))"
                )
            elif not line.rstrip(b"\r\n"):
                continue
            if closing:
                break
            if closing is None:
                raise HikvisionError("Invalid recorder event stream boundary.")
            headers: dict[bytes, bytes] = {}
            size = 0
            while (line := await self._line()) and (header := line.rstrip(b"\r\n")):
                size += len(header)
                key, separator, value = header.partition(b":")
                if not separator or size > _HEADER_LIMIT_BYTES:
                    raise HikvisionError("Invalid recorder event stream headers.")
                headers[key.strip().lower()] = value.strip().lower()
            mime = headers.get(b"content-type", b"").partition(b";")[0].strip()
            keep = mime in (b"application/xml", b"text/xml")
            maximum = _XML_MAX_BYTES if keep else _MEDIA_MAX_BYTES
            if b"content-length" not in headers:
                data = await self._read_to_boundary(delimiter, maximum, keep)
                if keep:
                    yield data
                continue
            try:
                length = int(headers[b"content-length"])
            except ValueError:
                raise HikvisionError("Invalid recorder event part length.") from None
            if not 0 <= length <= maximum:
                raise HikvisionError("Recorder event part exceeds its size limit.")
            while len(self._buffer) < length:
                if not await self._receive():
                    raise HikvisionError("Incomplete recorder event part.")
            if keep:
                data = bytes(self._buffer[:length])
                del self._buffer[:length]
                yield data
            else:
                del self._buffer[:length]
        if delimiter is None and preamble_size:
            raise HikvisionError("Invalid recorder event stream boundary.")

    async def _read_to_boundary(
        self, delimiter: re.Pattern[bytes], maximum: int, keep: bool
    ) -> bytes:
        # Keep a partial newline and boundary marker between reads. Once the
        # marker is found, scan its suffix without rescanning fragmented padding.
        overlap = _MAX_BOUNDARY_BYTES + len(b"--\r")
        limit = maximum + _HEADER_LIMIT_BYTES + len(b"\r\n")
        start = 0
        while True:
            match = delimiter.search(self._buffer, start)
            if match is None:
                start = max(start, len(self._buffer) - overlap)
                if start > maximum:
                    raise HikvisionError("Recorder event part exceeds its size limit.")
                if not await self._receive():
                    raise HikvisionError("Incomplete recorder event part.")
                continue
            start = match.end("marker")
            end = await self._line_end(start, limit)
            if match.start() > maximum or end > limit:
                raise HikvisionError("Recorder event part exceeds its size limit.")
            if _closing_delimiter(self._buffer, start, end) is not None:
                if end - match.end() > _HEADER_LIMIT_BYTES:
                    raise HikvisionError("Recorder event stream headers are too large.")
                data = bytes(self._buffer[: match.start()]) if keep else b""
                del self._buffer[: match.end()]
                return data


def _boundary(response: httpx.Response) -> tuple[bytes, bytes | None]:
    content_type = Message()
    content_type["Content-Type"] = response.headers.get("Content-Type", "")
    boundary = content_type.get_boundary()
    if content_type.get_content_maintype() != "multipart" or not boundary:
        raise HikvisionError("Recorder did not return a multipart event stream.")
    if (
        not boundary.isascii()
        or not boundary.isprintable()
        or len(boundary) > _MAX_BOUNDARY_BYTES
    ):
        raise HikvisionError("Invalid recorder event stream boundary.")
    alternate = (
        b"--boundary"
        if boundary == "myboundary"
        and content_type.get_content_type() == "multipart/mixed"
        else None
    )
    return b"--" + boundary.encode("ascii"), alternate


def _check_response(response: httpx.Response) -> None:
    if not response.is_success:
        raise HikvisionError(
            "Recorder rejected the request.", status_code=response.status_code
        )


def _alarm_search_request(search: ObstructionJournalCursor) -> bytes:
    root = Element("CMSearchDescription")
    SubElement(root, "searchID").text = search.search_id
    span = SubElement(SubElement(root, "timeSpanList"), "timeSpan")
    end = search.end
    if end.microsecond:
        end = end.replace(microsecond=0) + timedelta(seconds=1)
    SubElement(span, "startTime").text = search.start.astimezone(search.zone).isoformat(
        timespec="seconds"
    )
    SubElement(span, "endTime").text = end.astimezone(search.zone).isoformat(
        timespec="seconds"
    )
    SubElement(root, "maxResults").text = str(_ALARM_JOURNAL_PAGE_SIZE)
    SubElement(root, "searchResultPostion").text = str(search.position)
    SubElement(root, "metaId").text = "log.hikvision.com/Alarm"
    return tostring(root)


def _alarm_page_items(
    page: Element, cursor: ObstructionJournalCursor
) -> tuple[list[Element], bool]:
    try:
        status = decode_recorder_text(page, "responseStatusStrg")
        success = decode_recorder_text(page, "responseStatus")
        reported_count = decode_recorder_text(page, "numOfMatches")
        echoed_id = decode_recorder_text(page, "searchID")
        match_lists = page.findall("matchList")
        if len(match_lists) > 1:
            raise ValueError("Multiple alarm result lists.")
        items = list(match_lists[0]) if match_lists else []
        if any(item.tag != "searchMatchItem" for item in items):
            raise ValueError("Invalid alarm result item.")
        if echoed_id is not None and UUID(echoed_id) != UUID(cursor.search_id):
            raise ValueError("Mismatched search ID.")
        if reported_count is not None and int(reported_count) != len(items):
            raise ValueError("Mismatched match count.")
    except ValueError:
        raise HikvisionError("Inconsistent recorder alarm journal page.") from None
    if (
        status == "NO MATCHES"
        and cursor.position == 0
        and not items
        and success in {"true", "false"}
    ):
        return [], False
    if (
        success != "true"
        or status not in {"OK", "MORE"}
        or not items
        or len(items) > _ALARM_JOURNAL_PAGE_SIZE
    ):
        raise HikvisionError("Invalid recorder alarm journal page.")
    return items, status == "MORE"


def _alarm_row_digests(items: list[Element]) -> set[bytes]:
    digests = set()
    for item in items:
        item.tail = None
        row = canonicalize(tostring(item, encoding="unicode"), strip_text=True)
        digests.add(sha256(row.encode()).digest())
    return digests


@dataclass(frozen=True, slots=True)
class CameraSource:
    """
    Describe the available source details for a recorder channel.
    """

    serial: str | None
    port: int | None
    name: str | None = None


@dataclass(frozen=True, slots=True)
class ChannelAvailability:
    """
    Hold a configured channel and its confirmed or unknown online state.
    """

    channel_id: int
    name: str | None
    online: bool | None


@dataclass(frozen=True, slots=True)
class CameraAvailability:
    """
    Pair the configured recorder channels with their current online states.
    """

    channels: tuple[ChannelAvailability, ...]

    @property
    def online_cameras(self) -> dict[int, str]:
        """
        Select named channels explicitly marked online.

        :return: Camera names by channel ID in recorder order.
        """
        return {
            channel.channel_id: channel.name
            for channel in self.channels
            if channel.online is True and channel.name is not None
        }

    @property
    def all_offline(self) -> bool:
        """
        Distinguish a confirmed empty selection from unknown availability.

        :return: True when no channels are configured or every channel is offline.
        """
        return all(channel.online is False for channel in self.channels)


class HikvisionClient:
    """
    Use the caller's HTTP session to read a single recorder.
    """

    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http
        self._journal_owner = object()

    async def camera_names(self) -> dict[int, str]:
        """
        Fetch names for digital recorder channels.

        :return: Available camera names by recorder channel ID.
        :raises HikvisionError: If the recorder request or XML document is invalid.
        """
        root = await self._channels()
        names: dict[int, str] = {}
        for channel in root.findall("InputProxyChannel"):
            number = decode_channel_id(channel.findtext("id", ""))
            name = decode_camera_name(channel.findtext("name", ""))
            if number is not None and name is not None:
                names[number] = name
        return names

    async def camera_sources(self) -> dict[int, CameraSource]:
        """
        Read recorder channels and their available camera details.

        :return: Camera inputs by recorder channel.
        :raises HikvisionError: If the recorder request or XML document is invalid.
        """
        root = await self._channels()
        sources: dict[int, CameraSource] = {}
        seen: set[int] = set()
        for channel in root.findall("InputProxyChannel"):
            number = decode_channel_id(channel.findtext("id", ""))
            if number is None:
                continue
            if number in seen:
                sources.pop(number, None)
                continue
            seen.add(number)
            serial = channel.findtext(
                "sourceInputPortDescriptor/serialNumber", ""
            ).strip()
            port = decode_channel_id(
                channel.findtext("sourceInputPortDescriptor/srcInputPort", "")
            )
            sources[number] = CameraSource(
                serial if serial and serial.isprintable() else None,
                port,
                decode_camera_name(channel.findtext("name", "")),
            )
        return sources

    async def camera_availability(self) -> CameraAvailability:
        """
        Read the configured channels and their fresh recorder statuses by ID.

        :return: Named and unnamed channels with optional online evidence.
        :raises HikvisionError: If either channel document cannot be read or used.
        """
        root = await self._channels()
        names: dict[int, str | None] = {}
        for channel in root.findall("InputProxyChannel"):
            number = decode_channel_id(channel.findtext("id", ""))
            if number is None or number in names:
                raise HikvisionError("Invalid recorder channel ID in channel list.")
            names[number] = decode_camera_name(channel.findtext("name", ""))
        status_root = await self._read_xml(
            _CHANNEL_STATUS_PATH, "InputProxyChannelStatusList", "channel status list"
        )
        statuses: dict[int | None, bool | None] = {}
        for status in status_root.findall("InputProxyChannelStatus"):
            number = decode_channel_id(status.findtext("id", ""))
            flags = status.findall("online") + status.findall(
                "sourceInputPortDescriptor/online"
            )
            values = {
                _ONLINE_VALUES.get((flag.text or "").strip())
                if len(flag) == 0
                else None
                for flag in flags
            }
            statuses[number] = (
                values.pop() if number not in statuses and len(values) == 1 else None
            )
        availability = CameraAvailability(
            tuple(
                ChannelAvailability(number, name, statuses.get(number))
                for number, name in names.items()
            )
        )
        if availability.all_offline and any(
            online is not False and number not in names
            for number, online in statuses.items()
        ):
            raise HikvisionError(
                "Recorder status could not be matched to the configured channel list."
            )
        return availability

    async def _channels(self) -> Element:
        return await self._read_xml(
            _CHANNELS_PATH, "InputProxyChannelList", "channel list"
        )

    async def _read_xml(
        self, path: str, root_tag: str, label: str, *, body: bytes | None = None
    ) -> Element:
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT_SECONDS):
                async with self._http.stream(
                    "GET" if body is None else "POST",
                    path,
                    content=body,
                    headers={"Content-Type": "application/xml"} if body else None,
                ) as response:
                    _check_response(response)
                    data = bytearray()
                    async for chunk in response.aiter_bytes(_STREAM_CHUNK_BYTES):
                        data.extend(chunk)
                        if len(data) > _XML_MAX_BYTES:
                            raise HikvisionError(
                                f"Recorder {label} exceeds its size limit."
                            )
            root = decode_xml(bytes(data))
        except ValueError, httpx.HTTPError, TimeoutError, NotImplementedError:
            raise HikvisionError(f"Unable to read the recorder {label}.") from None
        if root.tag != root_tag:
            raise HikvisionError(f"Invalid recorder {label}.")
        return root

    async def obstruction_journal(
        self,
        start: datetime,
        end: datetime,
        *,
        zone: tzinfo,
        previous: ObstructionJournal | None = None,
    ) -> ObstructionJournal:
        """
        Read a bounded batch of obstruction records from the recorder journal.

        :param start: Aware lower bound of the recorder search, inclusive.
        :param end: Aware upper bound of the recorder search, inclusive.
        :param zone: Recorder zone used in the request and for local journal records.
        :param previous: Incomplete result from this client with the same search bounds.
        :return: Accumulated records and a cursor if more pages must be read.
        :raises ValueError: If the requested interval or continuation is invalid.
        :raises HikvisionError: If the recorder journal is unavailable or unusable.
        """
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("Recorder alarm search requires aware times.")
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        if start > end:
            raise ValueError("Recorder alarm search interval is reversed.")
        if previous is None:
            cursor = ObstructionJournalCursor(
                str(uuid4()), 0, start, end, zone, self._journal_owner
            )
            records = []
        else:
            continuation = previous.next_cursor
            if (
                continuation is None
                or continuation.owner is not self._journal_owner
                or (continuation.start, continuation.end, continuation.zone)
                != (start, end, zone)
            ):
                raise ValueError("Recorder alarm search continuation does not match.")
            cursor = continuation
            records = list(previous.records)

        seen_rows = set(cursor.row_digests)
        for _ in range(_ALARM_JOURNAL_PAGES_PER_READ):
            page = await self._read_xml(
                _ALARM_JOURNAL_PATH,
                "CMSearchResult",
                "alarm journal",
                body=_alarm_search_request(cursor),
            )
            items, more = _alarm_page_items(page, cursor)
            try:
                rows = _alarm_row_digests(items)
            except ParseError, RecursionError:
                raise HikvisionError("Invalid recorder alarm journal page.") from None
            if not seen_rows.isdisjoint(rows):
                raise HikvisionError(
                    "Repeated records across recorder alarm journal pages."
                )
            seen_rows.update(rows)
            try:
                for item in items:
                    descriptors = item.findall("logDescriptor")
                    if len(descriptors) != 1:
                        raise ValueError("Missing or ambiguous alarm descriptor.")
                    record = decode_obstruction_record(descriptors[0], zone)
                    if record is not None and (
                        record.occurred_at is None or start <= record.occurred_at <= end
                    ):
                        records.append(record)
            except ValueError:
                raise HikvisionError("Invalid recorder alarm journal record.") from None
            if not more:
                return ObstructionJournal(tuple(records))
            cursor = replace(cursor, position=cursor.position + len(items))
        return ObstructionJournal(
            tuple(records), replace(cursor, row_digests=frozenset(seen_rows))
        )

    async def read_events(
        self, *, include_obstructions: bool = False
    ) -> AsyncGenerator[CameraEvent]:
        """
        Read events from one connection, closing it on exit or cancellation.

        :param include_obstructions: Deliver active camera obstruction events as well.
        :yields: Decoded active events in recorder stream order.
        :raises HikvisionError: If the connection or stream framing fails.
        """
        try:
            timeout = httpx.Timeout(
                _REQUEST_TIMEOUT_SECONDS, read=_STREAM_READ_TIMEOUT_SECONDS
            )
            async with self._http.stream(
                "GET", _EVENT_PATH, timeout=timeout
            ) as response:
                _check_response(response)
                parts = _Parts(response.aiter_bytes())
                async for data in parts.xml_parts(*_boundary(response)):
                    event = decode_event(
                        data, include_obstructions=include_obstructions
                    )
                    if event is not None:
                        yield event
        except NotImplementedError, RecorderAuthenticationError:
            raise HikvisionError(
                "Recorder authentication is unsupported.", status_code=401
            ) from None
        except ValueError:
            raise HikvisionError("Invalid recorder event response.") from None
        except httpx.HTTPError:
            raise HikvisionError("Recorder event stream connection failed.") from None

    async def watch(
        self,
        *,
        on_failure: Callable[[HikvisionError], None],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        include_obstructions: bool = False,
    ) -> AsyncGenerator[CameraEvent]:
        """
        Reopen the event stream with a bounded wait after disconnects.

        :param on_failure: Report sanitized recorder failures.
        :param sleep: Cancellable delay implementation.
        :param include_obstructions: Deliver active camera obstruction events as well.
        :yields: Active events until the caller stops reading.
        """
        delay = _INITIAL_RECONNECT_DELAY_SECONDS
        while True:
            try:
                async with aclosing(
                    self.read_events(include_obstructions=include_obstructions)
                ) as events:
                    async for event in events:
                        delay = _INITIAL_RECONNECT_DELAY_SECONDS
                        yield event
                raise HikvisionError("Recorder event stream closed.")
            except HikvisionError as error:
                on_failure(error)
                await sleep(
                    _MAX_RECONNECT_DELAY_SECONDS
                    if error.status_code in (401, 403)
                    else delay
                )
                delay = min(delay * 2, _MAX_RECONNECT_DELAY_SECONDS)
