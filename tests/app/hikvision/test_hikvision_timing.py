from datetime import datetime

import pytest

from app.hikvision.hikvision_timing import (
    AmbiguousFrameTime,
    VideoFrameWindow,
    frame_windows,
)

_BEFORE_WRAP = bytes.fromhex(
    "000001bc001ee0ff0010400e484b01001abb4724a00000000000"
    "000402e0000000000000000001e000108080052ffffb40e1"
)
_AFTER_WRAP = bytes.fromhex(
    "000001bc001ee0ff0010400e484b01001abb4725200000000000"
    "000402e0000000000000000001e00010808005210005bf21"
)


def test_offsets_use_clock_anchors_on_both_sides_of_video_pts_wrap() -> None:
    times = tuple(datetime(2026, 11, 22, 17, 50, sec) for sec in range(17, 22))
    recording = b"IMKH" + _BEFORE_WRAP + _AFTER_WRAP
    before, first, middle, last, after = frame_windows(recording, times)
    assert before is after is None
    assert first is not None and first.start == (1 << 33) - 90_000
    assert middle is not None and 0 < middle.start < middle.end < 90_000
    assert last == VideoFrameWindow(90_000, 90_000, 90_001)


def test_later_anchor_does_not_become_a_relative_zero() -> None:
    recording = b"IMKH" + _BEFORE_WRAP.replace(b"HK\x01", b"XX\x01") + _AFTER_WRAP
    assert frame_windows(recording, (datetime(2026, 11, 22, 17, 50, 20),)) == (
        VideoFrameWindow(90_000, 90_000, 90_001),
    )


def test_exact_frame_at_the_start_of_the_second_is_included() -> None:
    recording = b"IMKH" + _BEFORE_WRAP + _AFTER_WRAP
    (window,) = frame_windows(recording, (datetime(2026, 11, 22, 17, 50, 18, 990_000),))
    assert window is not None
    assert window.start == (1 << 33) - 90_000
    assert window.start < window.preferred < window.end


def test_clock_step_only_uses_the_directly_stamped_frame() -> None:
    # These anchors are two wall seconds apart but only 1.6 video seconds.
    later = _AFTER_WRAP[:-5] + bytes.fromhex("210003a5e1")
    recording = b"IMKH" + _BEFORE_WRAP + later
    targets = tuple(datetime(2026, 11, 22, 17, 50, sec) for sec in (18, 19))
    pts = (1 << 33) - 90_000
    assert frame_windows(recording, targets) == (
        VideoFrameWindow(pts, pts, pts + 1),
        None,
    )


def test_small_clock_step_uses_the_earliest_plausible_end_of_the_second() -> None:
    # The second clock anchor is 80 ms early by video PTS. The adjustment
    # could be just before the end of the second we are trying to capture.
    later = _AFTER_WRAP[:-5] + bytes.fromhex("21000586e1")
    recording = b"IMKH" + _BEFORE_WRAP + later
    (window,) = frame_windows(recording, (datetime(2026, 11, 22, 17, 50, 18, 990_000),))
    assert window is not None
    assert window.start == (1 << 33) - 90_000
    assert window.end - window.start == 79_988


def test_exact_frame_at_the_final_camera_tick_is_included() -> None:
    last_tick = _BEFORE_WRAP[:-5].replace(b"\x24\xa0", b"\x24\xbf") + bytes.fromhex(
        "2fffffea09"
    )
    recording = b"IMKH" + _BEFORE_WRAP + last_tick + _AFTER_WRAP
    (window,) = frame_windows(recording, (datetime(2026, 11, 22, 17, 50, 18),))
    assert window is not None
    assert window.end == (1 << 33) - 2_811


def test_rollback_preserves_unique_stamps_and_rejects_repeated_seconds() -> None:
    rewound = _AFTER_WRAP.replace(b"\x25\x20", b"\x24\x60")
    later = _AFTER_WRAP[:-5] + bytes.fromhex("21000b7e41")
    recording = b"IMKH" + _BEFORE_WRAP + rewound + later
    with pytest.raises(AmbiguousFrameTime):
        frame_windows(recording, (datetime(2026, 11, 22, 17, 50, 18),))
    assert frame_windows(recording, (datetime(2026, 11, 22, 17, 50, 20),)) == (
        VideoFrameWindow(180_000, 180_000, 180_001),
    )


def test_consecutive_identical_ticks_after_a_clock_step_are_ambiguous() -> None:
    repeated = _AFTER_WRAP.replace(b"\x25\x20", b"\x24\xa0")
    recording = b"IMKH" + _BEFORE_WRAP + repeated
    with pytest.raises(AmbiguousFrameTime):
        frame_windows(recording, (datetime(2026, 11, 22, 17, 50, 18),))


def test_frames_within_one_clock_tick_can_share_a_timestamp() -> None:
    # The next frame comes 20 ms later, within the same 1/32-second clock tick.
    duplicate = _BEFORE_WRAP[:-5] + bytes.fromhex("2ffffb4ef1")
    recording = b"IMKH" + _BEFORE_WRAP + duplicate + _AFTER_WRAP
    targets = (datetime(2026, 11, 22, 17, 50, 18),)
    assert frame_windows(recording, targets) == frame_windows(
        b"IMKH" + _BEFORE_WRAP + _AFTER_WRAP, targets
    )
