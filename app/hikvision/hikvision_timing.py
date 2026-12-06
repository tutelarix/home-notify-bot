"""
Read camera wall time from the tested Hikvision program-stream format.
"""

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from itertools import pairwise
from math import ceil
from statistics import median_low

_CLOCK_MAP = re.compile(rb"\x00\x00\x01\xbc..\xe0\xff..\x40\x0eHK\x01\x00", re.DOTALL)
_VIDEO_PACKET = b"\x00\x00\x01\xe0"
VIDEO_CLOCK_TICKS_PER_SECOND = 90_000
VIDEO_PTS_MODULUS = 1 << 33
_PACKET_PREFIX = re.compile(rb"\x00\x00\x01[\xb9-\xff]")
_HEVC_MULAW_MAP = {(0x24, 0xE0), (0x91, 0xC0)}
_MIN_SYNC_PACKETS_PER_THIRD = 12
_MAX_SYNC_PACKETS_PER_TRACK = 50_000
_MAX_EDGE_AUDIO_PACKETS = 3
# Limit correction to the recorder clock discrepancy confirmed against playback.
_MIN_AUDIO_SHIFT_TICKS = 15 * VIDEO_CLOCK_TICKS_PER_SECOND
_MAX_AUDIO_SHIFT_TICKS = 17 * VIDEO_CLOCK_TICKS_PER_SECOND
_MAX_SYNC_VARIATION_TICKS = VIDEO_CLOCK_TICKS_PER_SECOND // 5
_MAX_SYNC_DRIFT_TICKS = VIDEO_CLOCK_TICKS_PER_SECOND * 8 // 100
_MULAW_SAMPLE_RATE_HZ = 8_000
_MAX_AUDIO_SAMPLE_GAP_SAMPLES = _MULAW_SAMPLE_RATE_HZ // 100
_MAX_AUDIO_TRACK_ERROR_SAMPLES = _MULAW_SAMPLE_RATE_HZ * 8 // 100
_MAX_CLOCK_GAP_SECONDS = 4
_MAX_CLOCK_DRIFT_SECONDS = 0.1
_SUBSECOND_TICKS = 32
_CLOCK_TICK = timedelta(seconds=1 / _SUBSECOND_TICKS)
_CLOCK_TICK_PTS = VIDEO_CLOCK_TICKS_PER_SECOND / _SUBSECOND_TICKS
_SECOND = timedelta(seconds=1)
_HALL_SAMPLE_MICROSECONDS = 875_000
_LATEST_SAMPLE_MICROSECONDS = 900_000


@dataclass(frozen=True, slots=True)
class VideoFrameWindow:
    """
    MPEG presentation timestamps delimiting a frame search in one camera second.
    """

    start: int
    preferred: int
    end: int
    seekable: bool = field(default=False, compare=False, repr=False)


class AmbiguousFrameTime(ValueError):
    """
    A requested camera second can refer to multiple moments in a recording.
    """


_Timeline = tuple[list[datetime], dict[datetime, int]]
_PacketTimes = list[tuple[int, int]]
_AudioPacketTimes = list[tuple[int, int, int]]


@dataclass(frozen=True, slots=True)
class RecordingTiming:
    """
    Verified trim bounds in MPEG ticks and possible event ticks relative to the trim.

    Camera clock uncertainty can extend the event range beyond the trim bounds.
    """

    bounds: tuple[int, int]
    event_pts: tuple[int, int] | None


def recording_span(recording: bytes) -> tuple[datetime, datetime] | None:
    """
    Read the first and last camera timestamps of an unambiguous recording.

    :param recording: Hikvision program-stream download.
    :return: Observed camera time span, or None if it could not be established.
    """
    timelines = _clock_timelines(recording)
    if len(timelines) != 1:
        return None
    stamps, _ = timelines[0]
    return stamps[0], stamps[-1]


def recording_bounds(
    recording: bytes,
    start: datetime,
    end: datetime,
) -> tuple[int, int] | None:
    """
    Find the verified MPEG presentation timestamps for a continuous interval.

    :param recording: Hikvision program-stream download.
    :param start: Inclusive start on the camera's local clock.
    :param end: Exclusive end on the camera's local clock.
    :return: The latest plausible start and earliest plausible end, if confirmed.
    :raises AmbiguousFrameTime: If the interval intersects a repeated clock time.
    """
    timing = recording_timing(recording, start, end)
    return timing.bounds if timing is not None else None


def recording_timing(
    recording: bytes,
    start: datetime,
    end: datetime,
    *,
    event_at: datetime | None = None,
) -> RecordingTiming | None:
    """
    Map clip boundaries and an optional event to one verified video timeline.

    :param recording: Hikvision program-stream download.
    :param start: Inclusive start on the camera's local clock.
    :param end: Exclusive end on the camera's local clock.
    :param event_at: Optional event time on the same clock.
    :return: Verified trim bounds and the event's possible positions after trimming.
    :raises AmbiguousFrameTime: If the interval intersects a repeated clock time.
    """
    timelines = _clock_timelines(recording)
    available = [
        (stamps, anchors)
        for stamps, anchors in timelines
        if stamps[0] < end and stamps[-1] >= start
    ]
    if any(
        later[0][0] < end and earlier[0][-1] >= start
        for earlier, later in pairwise(timelines)
    ):
        raise AmbiguousFrameTime("The requested recording interval may repeat.")
    if len(available) != 1:
        return None
    stamps, anchors = available[0]
    if not stamps[0] <= start < end <= stamps[-1]:
        return None
    first = max(0, bisect_right(stamps, start) - 1)
    last = bisect_left(stamps, end) + 1
    if not all(_continuous(a, b, anchors) for a, b in pairwise(stamps[first:last])):
        return None
    opening = _boundary(start, stamps, anchors)
    closing = _boundary(end, stamps, anchors)
    if opening is None or closing is None:
        return None
    # FFmpeg's modulo MPEG clock is monotonic throughout this interval.
    lower, upper = opening[1], closing[0]
    if lower >= upper or lower // VIDEO_PTS_MODULUS != upper // VIDEO_PTS_MODULUS:
        return None
    event_pts = None
    if event_at is not None and start <= event_at < end:
        event = _boundary(event_at, stamps, anchors)
        if event is not None and lower <= event[0] <= event[1] < upper:
            # The first timestamp still supplies the origin for an event at the
            # file boundary. Later timestamps can round to the event by chance.
            uncertainty = 0 if event_at == stamps[0] else ceil(_CLOCK_TICK_PTS)
            event_pts = event[0] - lower - uncertainty, event[1] - lower + uncertainty
    return RecordingTiming(
        (lower % VIDEO_PTS_MODULUS, upper % VIDEO_PTS_MODULUS), event_pts
    )


def archive_audio_offset(recording: bytes, bounds: tuple[int, int]) -> int:
    """
    Estimate a stable audio clock offset in the supported recorder stream.

    :param recording: Hikvision program-stream download.
    :param bounds: Verified video timestamps bounding the event clip.
    :return: Audio adjustment in MPEG ticks, or zero without reliable evidence.
    """
    video, audio = _sync_packet_times(recording)
    if not video or len(audio) < 3 * _MIN_SYNC_PACKETS_PER_THIRD:
        return 0

    positions = [position for position, _ in video]
    offsets = []
    for position, pts, _ in audio:
        if positions[0] <= position <= positions[-1]:
            right = bisect_left(positions, position)
            left = right - 1
            nearest = (
                left
                if position - positions[left] < positions[right] - position
                else right
            )
            offsets.append(_pts_difference(video[nearest][1], pts))
    if (
        len(audio) - len(offsets) > _MAX_EDGE_AUDIO_PACKETS
        or len(offsets) < 3 * _MIN_SYNC_PACKETS_PER_THIRD
        or max(offsets) - min(offsets) > _MAX_SYNC_VARIATION_TICKS
    ):
        return 0
    estimates = [
        median_low(offsets[index * len(offsets) // 3 : (index + 1) * len(offsets) // 3])
        for index in range(3)
    ]
    if max(estimates) - min(estimates) > _MAX_SYNC_DRIFT_TICKS:
        return 0
    offset = median_low(estimates)
    if not _MIN_AUDIO_SHIFT_TICKS <= offset <= _MAX_AUDIO_SHIFT_TICKS:
        return 0

    origin = video[0][1]
    video_pts = [_pts_difference(pts, origin) for _, pts in video]
    audio_pts = [
        (_pts_difference(pts + offset, origin), samples) for _, pts, samples in audio
    ]
    audio_start = audio_pts[0][0]
    # Use the sample clock so rounding the duration of each packet cannot add drift.
    sample_positions = (
        (
            round(
                (pts - audio_start)
                * _MULAW_SAMPLE_RATE_HZ
                / VIDEO_CLOCK_TICKS_PER_SECOND
            ),
            samples,
        )
        for pts, samples in audio_pts
    )
    timing_error = 0
    for (earlier, samples), (later, _) in pairwise(sample_positions):
        gap = abs(later - earlier - samples)
        timing_error += gap
        if (
            later <= earlier
            or gap > _MAX_AUDIO_SAMPLE_GAP_SAMPLES
            or timing_error > _MAX_AUDIO_TRACK_ERROR_SAMPLES
        ):
            return 0
    lower, upper = (_pts_difference(pts, origin) for pts in bounds)
    audio_last, last_samples = audio_pts[-1]
    last_duration = round(
        last_samples * VIDEO_CLOCK_TICKS_PER_SECOND / _MULAW_SAMPLE_RATE_HZ
    )
    if (
        abs(audio_start - min(video_pts)) > _MAX_SYNC_VARIATION_TICKS
        or abs(audio_last - max(video_pts)) > _MAX_SYNC_VARIATION_TICKS
        or audio_start > lower + _MAX_SYNC_DRIFT_TICKS
        or audio_last + last_duration < upper - _MAX_SYNC_DRIFT_TICKS
    ):
        return 0
    return offset


def _pts_difference(left: int, right: int) -> int:
    half = VIDEO_PTS_MODULUS // 2
    return (left - right + half) % VIDEO_PTS_MODULUS - half


def _sync_packet_times(recording: bytes) -> tuple[_PacketTimes, _AudioPacketTimes]:
    if not recording.startswith(b"IMKH"):
        return [], []
    video: _PacketTimes = []
    audio: _AudioPacketTimes = []
    mapped = False
    position = 4
    while marker := _PACKET_PREFIX.search(recording, position):
        start = marker.start()
        code = recording[start + 3]
        if code in {0xB9, 0xBA}:
            position = start + 4
            continue
        if start + 6 > len(recording):
            return [], []
        size = int.from_bytes(recording[start + 4 : start + 6], "big")
        position = start + 6 + size
        if position > len(recording):
            return [], []
        if code == 0xBC:
            if not _sync_program_map(recording, start, position):
                return [], []
            mapped = True
            continue
        if not 0xC0 <= code <= 0xEF:
            continue
        if code not in {0xC0, 0xE0} or not mapped or start + 9 > position:
            return [], []
        payload = start + 9 + recording[start + 8]
        if payload >= position or recording[start + 6] & 0xC0 != 0x80:
            return [], []
        pts = _pes_pts(recording[start : min(start + 14, position)])
        if pts is None:
            if code == 0xC0 or recording[start + 7] >> 6:
                return [], []
            continue
        if not _sync_timestamp_header(recording, start, payload, pts):
            return [], []
        if code == 0xC0:
            # Mono µ-law stores one sample per payload byte.
            audio.append((start, pts, position - payload))
        else:
            video.append((start, pts))
        if max(len(audio), len(video)) > _MAX_SYNC_PACKETS_PER_TRACK:
            return [], []
    return (video, audio) if mapped else ([], [])


def _sync_timestamp_header(
    recording: bytes, start: int, payload: int, pts: int
) -> bool:
    flags = recording[start + 7] >> 6
    if payload < start + 14 or recording[start + 9] >> 4 != flags:
        return False
    if flags == 2:
        return True
    if flags != 3 or payload < start + 19:
        return False
    timestamp = recording[start + 14 : start + 19]
    if timestamp[0] >> 4 != 1:
        return False
    dts = _pes_timestamp(timestamp)
    return dts is not None and _pts_difference(pts, dts) >= 0


def _sync_program_map(recording: bytes, start: int, end: int) -> bool:
    if end - start < 16 or not recording[start + 6] & 0x80:
        return False
    cursor = start + 10 + int.from_bytes(recording[start + 8 : start + 10], "big")
    if cursor + 2 > end - 4:
        return False
    stream_end = cursor + 2 + int.from_bytes(recording[cursor : cursor + 2], "big")
    if stream_end != end - 4:
        return False
    cursor += 2
    entries = []
    while cursor + 4 <= stream_end:
        entries.append((recording[cursor], recording[cursor + 1]))
        cursor += 4 + int.from_bytes(recording[cursor + 2 : cursor + 4], "big")
    return (
        cursor == stream_end and len(entries) == 2 and set(entries) == _HEVC_MULAW_MAP
    )


def frame_windows(
    recording: bytes, targets: tuple[datetime, ...]
) -> tuple[VideoFrameWindow | None, ...]:
    """
    Resolve frame searches to a clock-confirmed range or a directly stamped frame.

    :param recording: Hikvision program-stream download.
    :param targets: Naive datetimes on the recorder's local clock.
    :return: Search window for each requested second, or None without usable timing.
    :raises AmbiguousFrameTime: If a requested second may have repeated.
    """
    timelines = _clock_timelines(recording)
    # Absolute input seeks require a single timeline without a PTS wrap.
    seekable = (
        len(timelines) == 1
        and next(reversed(timelines[0][1].values())) < VIDEO_PTS_MODULUS
    )
    windows = []
    for target in targets:
        timeline = _find_timeline(target, timelines)
        window = _frame_window(target, *timeline) if timeline is not None else None
        if seekable and window is not None and window.start < window.end:
            window = replace(window, seekable=True)
        windows.append(window)
    return tuple(windows)


def _find_timeline(
    target: datetime, timelines: tuple[_Timeline, ...]
) -> _Timeline | None:
    second = target.replace(microsecond=0)
    end = second + _SECOND
    # Even if the clip ends before the clock reaches this second again,
    # the event could refer to either occurrence of a rewound second.
    if any(
        later[0][0] < end and earlier[0][-1] >= second
        for earlier, later in pairwise(timelines)
    ):
        raise AmbiguousFrameTime("Requested camera second may have repeated.")
    matches = [
        (seconds, anchors)
        for seconds, anchors in timelines
        if seconds[0] < end and seconds[-1] >= second
    ]
    # A backward clock step can repeat a camera second. The recorder's
    # wall-clock descriptor cannot identify which occurrence to attach.
    if len(matches) > 1:
        raise AmbiguousFrameTime("Requested camera second appears more than once.")
    return matches[0] if matches else None


def _frame_window(
    target: datetime, seconds: list[datetime], anchors: dict[datetime, int]
) -> VideoFrameWindow | None:
    second = target.replace(microsecond=0)
    next_second = second + _SECOND
    # Sample whole-second alerts after its on-screen clock has updated.
    sample = target.replace(
        microsecond=min(
            target.microsecond or _HALL_SAMPLE_MICROSECONDS,
            _LATEST_SAMPLE_MICROSECONDS,
        )
    )
    first = second if second in anchors else second + _CLOCK_TICK
    sample = max(sample, first)
    last = next_second - _CLOCK_TICK
    left = max(0, bisect_right(seconds, first) - 1)
    right = bisect_left(seconds, last) + 1
    adjacent = seconds[left:right]
    if all(_continuous(a, b, anchors) for a, b in pairwise(adjacent)):
        start_range = _boundary(first, seconds, anchors)
        end_range = _boundary(last, seconds, anchors)
        if start_range is not None and end_range is not None:
            # An observed clock adjustment may have occurred anywhere between
            # its anchors. Use the latest possible start and earliest possible
            # end, instead of spreading that adjustment over the video.
            start, end = start_range[1], end_range[0]
            if last in anchors:
                end += 1  # Include the directly stamped frame at the final clock tick.
            if start < end:
                sample_range = _boundary(sample, seconds, anchors)
                preferred = (sum(sample_range) // 2) if sample_range else start
                preferred = min(max(preferred, start), end - 1)
                return VideoFrameWindow(
                    start % VIDEO_PTS_MODULUS,
                    preferred % VIDEO_PTS_MODULUS,
                    end % VIDEO_PTS_MODULUS,
                )

    # Near clock steps or gaps, an exact descriptor still identifies its
    # own frame. Do not extend it to any unconfirmed neighboring frame.
    confirmed = seconds[
        bisect_left(seconds, second) : bisect_left(seconds, next_second)
    ]
    if not confirmed:
        return None
    closest = min(confirmed, key=lambda stamp: abs(stamp - sample))
    pts = anchors[closest] % VIDEO_PTS_MODULUS
    return VideoFrameWindow(pts, pts, (pts + 1) % VIDEO_PTS_MODULUS)


def _clock_timelines(recording: bytes) -> tuple[_Timeline, ...]:
    if not recording.startswith(b"IMKH"):
        return ()
    first_pts = None
    previous_time = None
    previous_pts = None
    anchors: dict[datetime, int] = {}
    timelines = [anchors]
    for match in _CLOCK_MAP.finditer(recording):
        pos = match.start()
        map_end = pos + 6 + int.from_bytes(recording[pos + 4 : pos + 6], "big")
        info_size = int.from_bytes(recording[pos + 8 : pos + 10], "big")
        time = _wall_clock(recording[pos + 16 : pos + 21])
        pts = _video_pts(recording[map_end : map_end + 14])
        if (
            info_size < 16
            or pos + 16 + info_size > map_end
            or time is None
            or pts is None
        ):
            return ()
        if first_pts is None:
            first_pts = pts
        elapsed = (pts - first_pts) % VIDEO_PTS_MODULUS
        if previous_pts is not None and elapsed <= previous_pts:
            return ()
        absolute_pts = first_pts + elapsed
        # A shared timestamp can be ordinary quantization only within one tick.
        # Keep a later occurrence in a new timeline so it cannot be mistaken
        # for the frame from the first occurrence.
        repeated_tick = (
            time == previous_time and absolute_pts - anchors[time] > _CLOCK_TICK_PTS
        )
        if repeated_tick or (previous_time is not None and time < previous_time):
            anchors = {}
            timelines.append(anchors)
        anchors.setdefault(time, absolute_pts)
        previous_time, previous_pts = time, elapsed
    return tuple((list(timeline), timeline) for timeline in timelines if timeline)


def _wall_clock(field: bytes) -> datetime | None:
    if len(field) != 5:
        return None
    # The HK program descriptor stores year since 2000, month, day, hour,
    # minute, and second in 8, 4, 5, 5, 6, and 6 bits. In the tested
    # format the final six bits are a set marker and 1/32-second ticks.
    if not field[-1] & _SUBSECOND_TICKS:
        return None
    encoded = int.from_bytes(field, "big") >> 6
    try:
        return datetime(
            2000 + (encoded >> 26),
            (encoded >> 22) & 0xF,
            (encoded >> 17) & 0x1F,
            (encoded >> 12) & 0x1F,
            (encoded >> 6) & 0x3F,
            encoded & 0x3F,
        ) + timedelta(seconds=(field[-1] % _SUBSECOND_TICKS) / _SUBSECOND_TICKS)
    except ValueError:
        return None


def _video_pts(packet: bytes) -> int | None:
    return _pes_pts(packet) if packet.startswith(_VIDEO_PACKET) else None


def _pes_pts(packet: bytes) -> int | None:
    if len(packet) != 14 or packet[7] & 0x80 == 0 or packet[8] < 5:
        return None
    if packet[9] >> 4 not in (2, 3):
        return None
    return _pes_timestamp(packet[9:14])


def _pes_timestamp(timestamp: bytes) -> int | None:
    a, b, c, d, e = timestamp
    if not (a & c & e & 1):
        return None
    return ((a & 14) << 29) | (b << 22) | ((c & 254) << 14) | (d << 7) | (e >> 1)


def _boundary(
    target: datetime, seconds: list[datetime], anchors: dict[datetime, int]
) -> tuple[int, int] | None:
    if target in anchors:
        pts = anchors[target]
        return pts, pts
    right = bisect_left(seconds, target)
    if not 0 < right < len(seconds):
        return None
    before, after = seconds[right - 1 : right + 1]
    if not _continuous(before, after, anchors):
        return None
    from_before = anchors[before] + round(
        (target - before).total_seconds() * VIDEO_CLOCK_TICKS_PER_SECOND
    )
    from_after = anchors[after] - round(
        (after - target).total_seconds() * VIDEO_CLOCK_TICKS_PER_SECOND
    )
    return min(from_before, from_after), max(from_before, from_after)


def _continuous(
    before: datetime, after: datetime, anchors: dict[datetime, int]
) -> bool:
    wall_gap = (after - before).total_seconds()
    video_gap = (anchors[after] - anchors[before]) / VIDEO_CLOCK_TICKS_PER_SECOND
    return (
        wall_gap <= _MAX_CLOCK_GAP_SECONDS
        and abs(video_gap - wall_gap) <= _MAX_CLOCK_DRIFT_SECONDS
    )
