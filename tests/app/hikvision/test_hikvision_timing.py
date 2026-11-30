from datetime import datetime

import pytest

from app.hikvision.hikvision_timing import (
    VIDEO_CLOCK_TICKS_PER_SECOND,
    VIDEO_PTS_MODULUS,
    AmbiguousFrameTime,
    VideoFrameWindow,
    archive_audio_offset,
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


def _timestamp(ticks: int, prefix: int) -> bytes:
    return bytes(
        (
            (prefix << 4) | 1 | ((ticks >> 29) & 0x0E),
            (ticks >> 22) & 0xFF,
            1 | ((ticks >> 14) & 0xFE),
            (ticks >> 7) & 0xFF,
            1 | ((ticks << 1) & 0xFE),
        )
    )


def _timed_packet(stream: int, pts: int, payload: bytes) -> bytes:
    body = b"\x80\x80\x05" + _timestamp(pts, 2) + payload
    return b"\0\0\x01" + bytes([stream]) + len(body).to_bytes(2, "big") + body


def _with_dts_header(packet: bytes, dts: int | None) -> bytes:
    pts = bytes([packet[9] | 0x10]) + packet[10:14]
    fields = pts + (_timestamp(dts, 1) if dts is not None else b"")
    body = b"\x80\xc0" + bytes([len(fields)]) + fields + packet[14:]
    return packet[:4] + len(body).to_bytes(2, "big") + body


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("offset", 1_439_280),
        ("normal", 0),
        ("late audio", 0),
        ("late shifted audio", 0),
        ("offset changes", 0),
        ("audio gap", 0),
        ("sparse samples", 0),
        ("many short sample gaps", 0),
        ("invalid PES header", 0),
        ("missing DTS", 0),
        ("missing video DTS", 0),
        ("audio DTS after PTS", 0),
        ("video DTS after PTS", 0),
        ("valid DTS", 1_439_280),
        ("valid DTS across rollover", 1_439_280),
        ("late program map", 0),
        ("future program map", 0),
        ("unexpected stream", 0),
    ],
)
def test_archive_audio_offset_requires_consistent_interleaving(
    kind: str, expected: int
) -> None:
    program = bytes.fromhex("000001bc0012e0ff0000000824e0000091c0000000000000")
    step = 3_600
    first = 2_000_000
    if kind == "valid DTS across rollover":
        first = VIDEO_PTS_MODULUS - 20 * step + 1
    parts = [b"IMKH"]
    if kind != "late program map":
        parts.append(
            program[:6] + b"\x60" + program[7:]
            if kind == "future program map"
            else program
        )
    for index in range(750):
        if kind == "late program map" and index == 25:
            parts.append(program)
        pts = first + index * step
        video = _timed_packet(0xE0, pts, bytes(256))
        if index == 20:
            if kind == "missing video DTS":
                video = _with_dts_header(video, None)
            elif kind == "video DTS after PTS":
                video = _with_dts_header(video, pts + VIDEO_CLOCK_TICKS_PER_SECOND)
            elif kind == "valid DTS across rollover":
                video = _with_dts_header(video, pts - step)
        parts.append(video)
        if kind == "unexpected stream" and index == 60:
            parts.append(_timed_packet(0xC1, pts, bytes(320)))
        if (
            kind in {"late audio", "late shifted audio"}
            and index < 200
            or kind == "audio gap"
            and 250 < index < 270
        ):
            continue
        offset = 0 if kind in {"normal", "late audio"} else 1_439_280
        if kind == "offset changes" and index >= 375:
            offset -= 45_000
        if kind == "many short sample gaps":
            parts.extend(
                _timed_packet(0xC0, pts - offset + slot * (step // 10), b"\xff")
                for slot in range(10)
            )
            continue
        audio = _timed_packet(
            0xC0, pts - offset, bytes(1 if kind == "sparse samples" else 320)
        )
        if kind == "invalid PES header" and index == 20:
            audio = audio[:8] + b"\xff" + audio[9:14]
            audio = audio[:4] + (len(audio) - 6).to_bytes(2, "big") + audio[6:]
        if index == 20:
            if kind == "missing DTS":
                audio = _with_dts_header(audio, None)
            elif kind == "audio DTS after PTS":
                audio = _with_dts_header(
                    audio, pts - offset + VIDEO_CLOCK_TICKS_PER_SECOND
                )
            elif kind == "valid DTS":
                audio = _with_dts_header(audio, pts - offset)
        parts.append(audio)

    if kind == "many short sample gaps":
        parts.append(_timed_packet(0xE0, pts + step, bytes(256)))
    bounds = first + 90_000, first + 16 * 90_000
    assert archive_audio_offset(b"".join(parts), bounds) == expected


def test_long_audio_track_is_continuous_after_pts_rounding() -> None:
    first = 2_000_000
    offset = 1_439_280
    samples = 162
    program = bytes.fromhex("000001bc0012e0ff0000000824e0000091c0000000000000")
    padding = b"\0\0\x01\xbe\x01\x00" + b"\xff" * 256
    parts = [b"IMKH", program]
    for index in range(15_000):
        pts = first + round(index * samples * 90_000 / 8_000)
        parts.append(_timed_packet(0xE0, pts, bytes(256)))
        parts.append(_timed_packet(0xC0, pts - offset, bytes(samples)))
        parts.append(padding)

    bounds = first + 90_000, first + 16 * 90_000
    assert archive_audio_offset(b"".join(parts), bounds) == offset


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
