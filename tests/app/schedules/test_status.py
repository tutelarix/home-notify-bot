from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.i18n.messages import translate
from app.schedules.status import StatusSnapshot, format_status
from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

_KYIV = ZoneInfo("Europe/Kyiv")
_NOW = datetime(2026, 11, 16, 14, tzinfo=_KYIV)


def _assert_no_next_event(text: str) -> None:
    for key in (
        "status.next.outage",
        "status.next.restoration",
        "status.next_date.outage",
        "status.next_date.restoration",
    ):
        assert translate(key).partition("{time}")[0] not in text


def test_next_outage_and_no_past_event() -> None:
    span = Interval(_NOW.replace(hour=15), _NOW.replace(hour=20))
    day = DaySchedule(_NOW.date(), ScheduleStatus.APPLIES, (span,))
    snapshot = StatusSnapshot("2.1", (day,), _NOW, _NOW)
    text = format_status(snapshot, now=_NOW)
    lines = text.splitlines()
    assert lines[0] == translate("status.location").format(group="2.1")
    assert lines[1] == translate("status.today").format(date="16.11") + "15:00–20:00"
    assert len(lines) == 5
    assert translate("status.next.outage").format(time="15:00") in text
    _assert_no_next_event(format_status(snapshot, now=_NOW.replace(hour=21)))


def test_today_unknown_does_not_hide_tomorrow() -> None:
    tomorrow = _NOW + timedelta(days=1)
    day = DaySchedule(tomorrow.date(), ScheduleStatus.APPLIES, ())
    text = format_status(StatusSnapshot("2.1", (day,), failed=True), now=_NOW)
    assert (
        translate("status.today").format(date="16.11") + translate("status.unknown")
        in text
    )
    assert (
        translate("status.tomorrow").format(date="17.11") + translate("status.empty")
        in text
    )
    _assert_no_next_event(text)


def test_emergency_is_not_duplicated_or_resumed_by_waiting() -> None:
    day = DaySchedule(_NOW.date(), ScheduleStatus.EMERGENCY, ())
    text = format_status(StatusSnapshot("2.1", (day,), emergency=True), now=_NOW)
    assert text.count(translate("status.emergency")) == 1
    waiting = DaySchedule(_NOW.date(), ScheduleStatus.WAITING, ())
    text = format_status(
        StatusSnapshot("2.1", (waiting,), emergency=True, failed=True), now=_NOW
    )
    assert translate("status.suspended") in text
    _assert_no_next_event(text)
