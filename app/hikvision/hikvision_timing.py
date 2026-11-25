"""
Read camera wall time from the tested Hikvision program-stream format.
"""

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from itertools import pairwise

_CLOCK_MAP = re.compile(rb"\x00\x00\x01\xbc..\xe0\xff..\x40\x0eHK\x01\x00", re.DOTALL)
_VIDEO_PACKET = b"\x00\x00\x01\xe0"
VIDEO_CLOCK_TICKS_PER_SECOND = 90_000
VIDEO_PTS_MODULUS = 1 << 33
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
    if (
        len(packet) != 14
        or not packet.startswith(_VIDEO_PACKET)
        or packet[7] & 0x80 == 0
        or packet[8] < 5
    ):
        return None
    a, b, c, d, e = packet[9:14]
    if a >> 4 not in (2, 3) or not (a & c & e & 1):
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
