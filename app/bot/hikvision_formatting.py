"""
Render recorder events as localized Telegram HTML.
"""

from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from html import escape, unescape
from zoneinfo import ZoneInfo

from telegram.constants import MessageLimit

from app.hikvision.hikvision_models import CameraEvent, EventKind, ObstructionRecovery
from app.i18n.messages import translate
from app.utils.duration import format_elapsed_duration

_EVENT_KEYS = {
    EventKind.INTRUSION: "hikvision.intrusion",
    EventKind.LINE_CROSSING: "hikvision.line_crossing",
    EventKind.OBSTRUCTION: "hikvision.obstruction",
}
_ONE_MINUTE = timedelta(minutes=1)
_ONE_SECOND = timedelta(seconds=1)


def format_camera_message(
    camera: str,
    events: Sequence[CameraEvent],
    *,
    time_zone: ZoneInfo,
    frame_times: Sequence[datetime] = (),
    recovery: ObstructionRecovery | None = None,
) -> str:
    """
    Render a camera heading and the events in one notification window.

    :param camera: Recorder camera name or channel label.
    :param events: Events in the notification window.
    :param time_zone: Display time zone.
    :param frame_times: Times of the attached archive frames, in display order.
    :param recovery: Confirmed recovery for an obstruction episode, if available.
    :return: Escaped Telegram HTML.
    """
    counts = Counter(
        (event.occurred_at.astimezone(UTC).replace(microsecond=0), event.kind)
        for event in sorted(events, key=lambda item: item.occurred_at.astimezone(UTC))
    )
    lines = []
    for (second, kind), count in counts.items():
        if kind is EventKind.OBSTRUCTION and recovery is not None:
            second = recovery.started_at
        clock_time = second.astimezone(time_zone).strftime("%H:%M:%S")
        row = translate(_EVENT_KEYS[kind]).format(time=clock_time)
        lines.append(f"{row} ×{count}" if count > 1 else row)
    if recovery is not None:
        elapsed = recovery.stopped_at.astimezone(UTC) - recovery.started_at.astimezone(
            UTC
        )
        minutes, remainder = divmod(elapsed, _ONE_MINUTE)
        seconds = remainder // _ONE_SECOND
        parts = [format_elapsed_duration(elapsed)] if minutes else []
        if seconds or not parts:
            parts.append(translate("hikvision.seconds").format(count=seconds))
        lines.append(
            translate("hikvision.obstruction_recovered").format(
                time=recovery.stopped_at.astimezone(time_zone).strftime("%H:%M:%S"),
                duration=" ".join(parts),
            )
        )
    if frame_times:
        lines.append(
            translate("hikvision.frames").format(
                times=" · ".join(
                    time.astimezone(time_zone).strftime("%H:%M:%S")
                    for time in frame_times
                )
            )
        )
    heading = translate("hikvision.heading")
    used = camera_message_length("\n".join((heading.format(camera=""), *lines)))
    available = MessageLimit.CAPTION_LENGTH - used
    if _length(camera) > available:
        # Reserve one character for the ellipsis and keep complete Unicode characters.
        camera = (
            camera.encode("utf-16-le")[: max(0, available - 1) * 2].decode(
                "utf-16-le", errors="ignore"
            )
            + "…"
        )
    return "\n".join((heading.format(camera=escape(camera)), *lines))


def camera_message_length(text: str) -> int:
    """
    Measure the visible text conservatively in UTF-16 units.

    :param text: Camera HTML with at most the heading's bold markup.
    :return: Length after markup and HTML entities have been interpreted.
    """
    return _length(unescape(text.replace("<b>", "").replace("</b>", "")))


def _length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2
