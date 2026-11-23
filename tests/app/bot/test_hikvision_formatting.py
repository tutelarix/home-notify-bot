from datetime import UTC, datetime, timedelta
from html import unescape
from zoneinfo import ZoneInfo

from telegram.constants import MessageLimit

from app.bot.hikvision_formatting import format_camera_message
from app.hikvision.hikvision_models import CameraEvent, EventKind
from app.i18n.messages import translate


def test_dense_window_fits_photo_caption_with_counts_and_escaped_name() -> None:
    opening = datetime(2026, 11, 22, 17, 50, 22, 900000, tzinfo=UTC)
    last = opening + timedelta(seconds=9, microseconds=999999)
    instants = [
        opening,
        *(opening + timedelta(seconds=i, microseconds=100000) for i in range(9)),
        last,
    ]
    events = [
        CameraEvent(3, instant, kind)
        for instant in instants
        for kind in EventKind
        for _ in range(151)
    ]
    text = format_camera_message(
        "Hall & lift",
        events,
        time_zone=ZoneInfo("UTC"),
        frame_times=tuple(opening + timedelta(seconds=offset) for offset in (-1, 1, 6)),
    )
    lines = text.splitlines()
    assert lines[0] == translate("hikvision.heading").format(camera="Hall &amp; lift")
    assert len(lines) == 24
    assert all(line.endswith(" ×151") for line in lines[1:-1])
    assert lines[1].startswith(translate("hikvision.intrusion").format(time="17:50:22"))
    assert lines[-2].startswith(
        translate("hikvision.line_crossing").format(time="17:50:32")
    )
    assert lines[-1] == translate("hikvision.frames").format(
        times="17:50:21 · 17:50:23 · 17:50:28"
    )
    visible = unescape(text.replace("<b>", "").replace("</b>", ""))
    assert len(visible.encode("utf-16-le")) // 2 <= MessageLimit.CAPTION_LENGTH
