"""
Render recorder events as localized Telegram HTML.
"""

from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from html import escape, unescape
from zoneinfo import ZoneInfo

from telegram.constants import MessageLimit

from app.hikvision.hikvision_models import CameraEvent, EventKind
from app.i18n.messages import translate

_EVENT_KEYS = {
    EventKind.INTRUSION: "hikvision.intrusion",
    EventKind.LINE_CROSSING: "hikvision.line_crossing",
}


def format_camera_message(
    camera: str,
    events: Sequence[CameraEvent],
    *,
    time_zone: ZoneInfo,
    frame_times: Sequence[datetime] = (),
) -> str:
    """
    Render a camera heading and the events in one notification window.

    :param camera: Recorder camera name or channel label.
    :param events: Events in the notification window.
    :param time_zone: Display time zone.
    :param frame_times: Times of the attached archive frames, in display order.
    :return: Escaped Telegram HTML.
    """
    counts = Counter(
        (event.occurred_at.astimezone(UTC).replace(microsecond=0), event.kind)
        for event in sorted(events, key=lambda item: item.occurred_at.astimezone(UTC))
    )
    lines = []
    for (second, kind), count in counts.items():
        clock_time = second.astimezone(time_zone).strftime("%H:%M:%S")
        row = translate(_EVENT_KEYS[kind]).format(time=clock_time)
        lines.append(f"{row} ×{count}" if count > 1 else row)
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
