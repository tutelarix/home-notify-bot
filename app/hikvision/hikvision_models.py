"""
Represent the recorder events used for camera notifications.
"""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from enum import Enum
from xml.etree import ElementTree

_LAST_MICROSECOND_OF_SECOND = 999_999


class EventKind(Enum):
    """
    Identify the supported active recorder event types.
    """

    INTRUSION = "fielddetection"
    LINE_CROSSING = "linedetection"
    OBSTRUCTION = "shelteralarm"


@dataclass(frozen=True, slots=True)
class CameraEvent:
    """
    Hold an active event and its recorder timestamp with a UTC offset.
    """

    channel_id: int
    occurred_at: datetime
    kind: EventKind
    channel_name: str | None = None


class ObstructionBoundary(Enum):
    """
    Identify the opening and closing records for a camera obstruction.
    """

    START = "hideStart"
    STOP = "hideStop"


@dataclass(frozen=True, slots=True)
class ObstructionRecord:
    """
    Hold an obstruction record with a confirmed time or its ambiguous UTC alternatives.
    """

    channel_id: int
    occurred_at: datetime | None
    boundary: ObstructionBoundary
    possible_times: tuple[datetime, ...] = ()


@dataclass(frozen=True, slots=True)
class ObstructionJournalCursor:
    """
    Identify the next page of a recorder-local alarm search.
    """

    search_id: str
    position: int
    start: datetime
    end: datetime
    zone: tzinfo
    owner: object = field(repr=False)
    row_digests: frozenset[bytes] = field(default_factory=frozenset, repr=False)


@dataclass(frozen=True, slots=True)
class ObstructionRecovery:
    """
    Hold the confirmed start and stop of one obstruction in UTC.
    """

    started_at: datetime
    stopped_at: datetime


@dataclass(frozen=True, slots=True)
class ObstructionMatch:
    """
    Hold a confirmed journal start and any confirmed recovery.
    """

    started_at: datetime
    recovery: ObstructionRecovery | None = None


@dataclass(frozen=True, slots=True)
class ObstructionJournal:
    """
    Hold the obstruction records collected for an alarm search.
    """

    records: tuple[ObstructionRecord, ...]
    next_cursor: ObstructionJournalCursor | None = None

    def recovery_for(self, event: CameraEvent) -> ObstructionRecovery | None:
        """
        Match an observed obstruction to a confirmed journal stop.

        :param event: Opening event from the recorder stream.
        :return: Confirmed journal pair, or None for incomplete or ambiguous evidence.
        """
        match = self.match(event)
        return match.recovery if match is not None else None

    def conflicts_with_recovery(
        self, channel_id: int, recovery: ObstructionRecovery
    ) -> bool:
        """
        Check for competing boundaries in a complete search covering a saved pair.

        :param channel_id: Camera whose recovery was reported.
        :param recovery: Previously reported journal pair.
        :return: Whether boundaries in the saved interval contradict the pair.
        """
        if self.next_cursor is not None:
            return False
        starts: list[datetime] = []
        stops: set[datetime] = set()
        for record in self.records:
            stamp = record.occurred_at
            if (
                record.channel_id != channel_id
                or stamp is None
                or stamp < recovery.started_at
            ):
                continue
            if record.boundary is ObstructionBoundary.START:
                starts.append(stamp)
            else:
                stops.add(stamp)
        if recovery.started_at not in starts:
            return False
        if starts.count(recovery.started_at) > 1:
            return True
        next_start = min(
            (stamp for stamp in starts if stamp > recovery.started_at), default=None
        )
        return any(
            stamp < recovery.stopped_at and (next_start is None or stamp <= next_start)
            for stamp in stops
        )

    def match(
        self,
        event: CameraEvent,
        *,
        allow_later_active: bool = False,
        allow_unclosed_predecessor: bool = False,
        exact_start: bool = False,
    ) -> ObstructionMatch | None:
        """
        Match an observed obstruction with its unambiguous journal start.

        :param event: Active event from the recorder stream.
        :param allow_later_active: Accept an active signal within a journal episode.
        :param allow_unclosed_predecessor: Treat a distinct start as separate even
            when an earlier episode has no confirmed stop.
        :param exact_start: The event timestamp identifies a specific journal start.
        :return: Confirmed start with optional recovery, or None if none can be paired.
        """
        if self.next_cursor is not None or event.kind is not EventKind.OBSTRUCTION:
            return None

        observed_at = event.occurred_at.astimezone(UTC)
        second = observed_at.replace(microsecond=0)
        observed_through = (
            observed_at
            if exact_start or observed_at.microsecond
            else observed_at.replace(microsecond=_LAST_MICROSECOND_OF_SECOND)
        )
        timeline: dict[datetime, list[ObstructionBoundary]] = {}
        previous_ambiguity: datetime | None = None
        next_ambiguity: datetime | None = None
        for record in self.records:
            if record.channel_id != event.channel_id:
                continue
            stamp = record.occurred_at
            if stamp is not None:
                timeline.setdefault(stamp, []).append(record.boundary)
            elif not record.possible_times:
                # An invalid timestamp cannot be assigned to any time window.
                return None
            else:
                earliest, latest = (
                    min(record.possible_times),
                    max(record.possible_times),
                )
                if latest < observed_at:
                    previous_ambiguity = max(previous_ambiguity or latest, latest)
                elif earliest > observed_through:
                    next_ambiguity = min(next_ambiguity or earliest, earliest)
                else:
                    return None
        # An ambiguous boundary cannot confirm or connect episodes across its window.
        timeline = {
            stamp: boundaries
            for stamp, boundaries in timeline.items()
            if (previous_ambiguity is None or stamp > previous_ambiguity)
            and (next_ambiguity is None or stamp < next_ambiguity)
        }

        starts = [
            stamp
            for stamp, boundaries in timeline.items()
            if stamp.replace(microsecond=0) == second
            and ObstructionBoundary.START in boundaries
        ]
        if exact_start or (observed_at.microsecond and allow_later_active):
            starts = [observed_at] if observed_at in starts else []
        elif observed_at.microsecond:
            # Use the available precision, falling back to a journal second.
            starts = (
                [observed_at]
                if observed_at in starts
                else [stamp for stamp in starts if stamp == second]
            )
        if allow_later_active and not exact_start and not starts:
            preceding = max(
                (stamp for stamp in timeline if stamp <= observed_at), default=None
            )
            if preceding == observed_at and timeline[preceding] == [
                ObstructionBoundary.STOP
            ]:
                preceding = max(
                    (stamp for stamp in timeline if stamp < observed_at), default=None
                )
            if preceding is not None and timeline[preceding] == [
                ObstructionBoundary.START
            ]:
                starts = [preceding]
        if len(starts) != 1:
            return None
        opening = starts[0]
        if timeline[opening] != [ObstructionBoundary.START]:
            return None

        pending_starts = 0
        recovered_at = None
        for stamp, boundaries in sorted(timeline.items()):
            has_stop = ObstructionBoundary.STOP in boundaries
            if stamp < opening:
                if not exact_start and not observed_at.microsecond and stamp >= second:
                    # The stream second also covers a preceding journal boundary.
                    return None
                # A stop can close at most one earlier start. At a shared
                # timestamp, any new start might still be open after that stop.
                if has_stop:
                    pending_starts = max(0, pending_starts - 1)
                pending_starts += boundaries.count(ObstructionBoundary.START)
                continue
            if stamp == opening:
                if pending_starts and not allow_unclosed_predecessor:
                    return None
                continue
            if recovered_at is not None:
                if has_stop:
                    return ObstructionMatch(opening)
                break
            if not has_stop or ObstructionBoundary.START in boundaries:
                return ObstructionMatch(opening)
            if stamp < observed_at:
                return None
            recovered_at = stamp
        return ObstructionMatch(
            opening,
            ObstructionRecovery(opening, recovered_at)
            if recovered_at is not None
            else None,
        )


_ALARM_META_PREFIX = "log.hikvision.com/Alarm/"
_RECORDER_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[.,]\d+)?"
    r"(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
    re.ASCII,
)


def decode_recorder_text(node: ElementTree.Element, tag: str) -> str | None:
    """
    Read a singleton text field in a recorder alarm document.

    :param node: XML parent element with namespace-free tags.
    :param tag: Name of the text field.
    :return: Trimmed text, or None if the field is absent.
    :raises ValueError: If the field is repeated or contains nested elements.
    """
    fields = node.findall(tag)
    if not fields:
        return None
    if len(fields) != 1 or len(fields[0]):
        raise ValueError("Ambiguous recorder alarm field.")
    return (fields[0].text or "").strip()


def decode_obstruction_record(
    descriptor: ElementTree.Element, zone: tzinfo
) -> ObstructionRecord | None:
    """
    Decode a journal descriptor using the recorder's local clock convention.

    :param descriptor: Log descriptor with namespace-free tags.
    :param zone: Recorder time zone for timestamps with a literal Z suffix.
    :return: A normalized obstruction record, or None for a different alarm type.
    :raises ValueError: If the type, channel or time field structure is invalid.
    """
    meta_id = decode_recorder_text(descriptor, "metaId")
    if not meta_id or meta_id == _ALARM_META_PREFIX.rstrip("/"):
        raise ValueError("Missing recorder alarm type.")
    if not meta_id.startswith(_ALARM_META_PREFIX):
        return None
    kind, _, source = meta_id.removeprefix(_ALARM_META_PREFIX).partition("/")
    if not kind or any(character.isspace() for character in kind):
        raise ValueError("Invalid recorder alarm type.")
    try:
        boundary = ObstructionBoundary(kind)
    except ValueError:
        return None
    local_id = decode_recorder_text(descriptor, "localId") or ""
    channel = decode_channel_id(source)
    if (
        channel is None
        or not local_id.startswith("D")
        or decode_channel_id(local_id[1:]) != channel
    ):
        raise ValueError("Inconsistent obstruction channel.")

    instants = _obstruction_instants(
        decode_recorder_text(descriptor, "StartDateTime") or "", zone
    )
    if len(instants) == 1:
        return ObstructionRecord(channel, instants[0], boundary)
    return ObstructionRecord(channel, None, boundary, possible_times=instants)


def _obstruction_instants(stamp: str, zone: tzinfo) -> tuple[datetime, ...]:
    if _RECORDER_TIMESTAMP.fullmatch(stamp) is None:
        return ()
    try:
        if stamp.endswith("Z"):
            local = datetime.fromisoformat(stamp[:-1])
            instants = {
                local.replace(tzinfo=zone, fold=fold).astimezone(UTC) for fold in (0, 1)
            }
            return tuple(
                instant
                for instant in sorted(instants)
                if instant.astimezone(zone).replace(tzinfo=None) == local
            )
        return (datetime.fromisoformat(stamp).astimezone(UTC),)
    except ValueError, OverflowError:
        return ()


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


def decode_event(
    data: bytes, *, include_obstructions: bool = False
) -> CameraEvent | None:
    """
    Decode an active intrusion, line crossing, or obstruction from the event stream.

    :param data: Complete XML part.
    :param include_obstructions: Decode active camera obstruction events as well.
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
        stamp = root.findtext("dateTime", "")
        if kind is EventKind.OBSTRUCTION:
            if not include_obstructions or _RECORDER_TIMESTAMP.fullmatch(stamp) is None:
                return None
            for tag in (
                "eventType",
                "eventState",
                "dateTime",
                "dynChannelID",
                "channelID",
                "channelName",
            ):
                decode_recorder_text(root, tag)
        channel = _channel(root)
        occurred_at = datetime.fromisoformat(stamp)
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
