"""
Represent the recorder events used for camera notifications.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from xml.etree import ElementTree


class EventKind(Enum):
    """
    Identify the supported active recorder event types.
    """

    INTRUSION = "fielddetection"
    LINE_CROSSING = "linedetection"


@dataclass(frozen=True, slots=True)
class CameraEvent:
    """
    Hold an active event and its recorder timestamp with a UTC offset.
    """

    channel_id: int
    occurred_at: datetime
    kind: EventKind
    channel_name: str | None = None


def decode_xml(data: bytes) -> ElementTree.Element:
    """
    Parse a recorder document without accepting a document type or expanding entities.

    :param data: Complete, size-limited XML document.
    :return: Root with local tag names.
    :raises ValueError: If the recorder document is invalid.
    """
    if b"<!DOCTYPE" in data or b"\0" in data:
        raise ValueError("Unsupported recorder XML.")
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError, LookupError, ValueError:
        raise ValueError("Invalid recorder XML.") from None
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    return root


def decode_event(data: bytes) -> CameraEvent | None:
    """
    Decode an active intrusion or line crossing from the event stream.

    :param data: Complete XML part.
    :return: Supported event or None for an unrelated or malformed part.
    """
    try:
        root = decode_xml(data)
        if (
            root.tag != "EventNotificationAlert"
            or root.findtext("eventState") != "active"
        ):
            return None
        kind = EventKind(root.findtext("eventType"))
        channel = _channel(root)
        occurred_at = datetime.fromisoformat(root.findtext("dateTime", ""))
        if channel < 1 or occurred_at.utcoffset() is None:
            return None
        occurred_at.astimezone(UTC)
    except ValueError, OverflowError:
        return None
    name = decode_camera_name(root.findtext("channelName", ""))
    return CameraEvent(channel, occurred_at, kind, name)


def _channel(root: ElementTree.Element) -> int:
    for tag in ("dynChannelID", "channelID"):
        if (number := decode_channel_id(root.findtext(tag, ""))) is not None:
            return number
    return 0


def decode_channel_id(value: str) -> int | None:
    """
    Decode a positive decimal recorder channel identifier.

    :param value: Text from a channel or event document.
    :return: Positive channel number, or None for invalid input.
    """
    value = value.strip()
    if value.isascii() and value.isdecimal():
        try:
            return int(value) or None
        except ValueError:
            pass
    return None


def decode_camera_name(value: str) -> str | None:
    """
    Validate a single-line camera name without control or direction characters.

    :param value: Text from a channel or event document.
    :return: A valid camera name or None.
    """
    name = value.strip()
    return name if name and name.isprintable() else None
