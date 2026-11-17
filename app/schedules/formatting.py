"""
Format schedule evidence as compact, escaped Telegram HTML.
"""

from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from html import escape
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from app.i18n.messages import translate
from app.schedules.yasno_models import DaySchedule

if TYPE_CHECKING:
    from app.schedules.planner import Notification

_KYIV = ZoneInfo("Europe/Kyiv")
_MINUTES_PER_HOUR = 60
_SECONDS_PER_MINUTE = 60


def format_duration(start: datetime, end: datetime) -> str:
    """
    Format elapsed time independently of daylight-saving clock changes.

    :param start: Aware beginning of the period.
    :param end: Aware end of the period.
    :return: Localized hours and minutes.
    """
    minutes = (
        int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds())
        // _SECONDS_PER_MINUTE
    )
    hours, minutes = divmod(max(0, minutes), _MINUTES_PER_HOUR)
    parts = []
    if hours:
        parts.append(translate("schedule.hours").format(count=hours))
    if minutes or not parts:
        parts.append(translate("schedule.minutes").format(count=minutes))
    return " ".join(parts)


def format_day_heading(day: date, *, today: date) -> str:
    """
    Format a dated heading with its translated weekday on the same line.

    :param day: Schedule date in Kyiv.
    :param today: Current Kyiv date for relative labels.
    :return: Localized HTML heading for today, tomorrow or an explicit date.
    """
    key = (
        "status.today"
        if day == today
        else (
            "status.tomorrow" if day == today + timedelta(days=1) else "schedule.date"
        )
    )
    return translate(key).format(
        date=day.strftime("%d.%m.%Y"),
        weekday=translate("schedule.weekday." + str(day.weekday())),
    )


def _period(start: datetime, end: datetime, *, icon: str, indent: bool) -> str:
    start_local, end_local = start.astimezone(_KYIV), end.astimezone(_KYIV)
    finish = end_local.strftime("%H:%M")
    if end_local.date() > start_local.date():
        finish = (
            "00:00"
            if end_local.time() == time()
            else end_local.strftime("%d.%m.%Y о %H:%M")
        )
    return translate("schedule.period").format(
        indent="    " if indent else "",
        icon=icon,
        start=start_local.strftime("%H:%M"),
        end=finish,
        duration=format_duration(start, end),
    )


def format_intervals(day: DaySchedule, *, after: datetime | None = None) -> str:
    """
    List outages and planned electricity periods across a validated day.

    :param day: One validated dated schedule.
    :param after: Optional cutoff for completed periods, preserving their boundaries.
    :return: Indented localized rows based on validated full-day coverage.
    """
    if not day.outages:
        return translate("status.empty")
    start = datetime.combine(day.day, time(), tzinfo=_KYIV)
    finish = datetime.combine(day.day + timedelta(days=1), time(), tzinfo=_KYIV)
    periods = []
    for span in day.outages:
        if start < span.start:
            periods.append((start, span.start, "💡"))
        periods.append((span.start, span.end, "▪️"))
        start = span.end
    if start < finish:
        periods.append((start, finish, "💡"))
    rows = [
        _period(start, end, icon=icon, indent=True)
        for start, end, icon in periods
        if after is None or end > after
    ]
    return "\n".join(rows) or translate("status.empty")


def _event(values: Mapping[str, str]) -> str:
    kind = values["kind"]
    before = values["phase"] == "before"
    text = translate("schedule.before" if before else "schedule.at").format(
        kind=translate("schedule.label." + kind)
        if before
        else translate("schedule.label." + kind).lower(),
        minutes=values["minutes"],
        time=values["time"],
        icon="🔴" if kind == "outage" else "🟢",
    )
    if values.get("display_date"):
        text += "\n📅 " + values["display_date"]
    start = datetime.fromisoformat(values["event"])
    if values.get("end"):
        text += "\n" + _period(
            start,
            datetime.fromisoformat(values["end"]),
            icon="▪️" if kind == "outage" else "💡",
            indent=False,
        )
    elif before:
        text += "\n" + ("▪️" if kind == "outage" else "💡") + " " + values["time"]
    if not before and values.get("previous"):
        text += "\n" + translate("schedule.previous." + kind).format(
            duration=format_duration(datetime.fromisoformat(values["previous"]), start)
        )
    return text


def format_notification(message: Notification, *, location: bool = True) -> str:
    """
    Render a logical notification without changing delivery identities.

    :param message: Notification and its current-session presentation evidence.
    :param location: Whether to include the household header.
    :return: Telegram HTML with dynamic values escaped.
    """
    values = {key: escape(value) for key, value in message.values.items()}
    if message.key in ("schedule.before", "schedule.at"):
        text = _event(values)
    else:
        values["basis"] = translate("schedule.basis")
        for prefix, field in (("", "intervals"), ("tomorrow_", "tomorrow_intervals")):
            date_value = values.get(prefix + "date")
            day = next(
                (day for day in message.days if day.day.isoformat() == date_value), None
            )
            if day is not None:
                if day.status.value == "ScheduleApplies":
                    values[field] = format_intervals(
                        day,
                        after=datetime.fromisoformat(values["after"])
                        if "after" in values
                        else None,
                    )
                else:
                    key = {
                        "NoOutages": "status.no_outages",
                        "EmergencyShutdowns": "status.emergency",
                        "WaitingForSchedule": "status.waiting_tomorrow"
                        if prefix
                        else "status.waiting",
                    }.get(day.status.value, "status.unknown")
                    values[field] = translate(key)
            elif field in values:
                values[field] = translate("status.unknown")
            if date_value:
                day_date = date.fromisoformat(date_value)
                today = (
                    datetime.fromisoformat(values["after"]).astimezone(_KYIV).date()
                    if "after" in values
                    else day_date
                )
                values[prefix + "heading"] = format_day_heading(day_date, today=today)
                values[prefix + "date"] = day_date.strftime("%d.%m.%Y")
        text = translate(message.key).format(**values)
    for included in message.included:
        event_values = included.values
        period = (
            _period(
                datetime.fromisoformat(event_values["event"]),
                datetime.fromisoformat(event_values["end"]),
                icon="▪️" if event_values["kind"] == "outage" else "💡",
                indent=False,
            )
            if included.key == "schedule.before" and event_values.get("end")
            else None
        )
        if period is not None and period in text:
            text += "\n\n" + translate("schedule.before.compact").format(
                kind=translate("schedule.label." + event_values["kind"]),
                minutes=escape(event_values["minutes"]),
            )
        else:
            text += "\n\n" + format_notification(included, location=False)
    if location and (message.stale or any(item.stale for item in message.included)):
        text += "\n" + translate("schedule.stale")
    if location and "group" in values:
        text = translate("status.location").format(group=values["group"]) + "\n" + text
    return text
