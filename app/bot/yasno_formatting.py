"""
Format schedule evidence as compact, escaped HTML.
"""

import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from html import escape, unescape
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from app.i18n.messages import translate
from app.schedules.yasno_models import DaySchedule, ScheduleStatus
from app.utils.duration import format_duration

if TYPE_CHECKING:
    from app.schedules.yasno_planner import Notification


def message_text_length(text: str) -> int:
    """
    Count visible characters in a rendered HTML message.

    :param text: Schedule text rendered with escaped dynamic content.
    :return: Character count after tags and entities are processed.
    """
    return len(unescape(re.sub(r"<[^>]+>", "", text)))


def format_day_heading(day: date, *, today: date | None) -> str:
    """
    Format a dated heading with its translated weekday on the same line.

    :param day: Schedule date in Kyiv.
    :param today: Current source date for relative labels, or None for a dated label.
    :return: Localized HTML heading for today, tomorrow or an explicit date.
    """
    key = (
        "status.today"
        if day == today
        else (
            "status.tomorrow"
            if today is not None and day == today + timedelta(days=1)
            else "schedule.date"
        )
    )
    return translate(key).format(
        date=day.strftime("%d.%m.%Y"),
        weekday=translate("schedule.weekday." + str(day.weekday())),
    )


def split_schedule_day(
    day: str,
    *,
    max_text_length: int,
    opening: str = "",
    closing: str = "",
    continuation_prefix: str = "",
) -> tuple[str, ...]:
    """
    Split a dated schedule on whole lines, repeating its heading on continuations.

    :param day: Rendered HTML starting with the date heading.
    :param max_text_length: Maximum visible characters per message.
    :param opening: Text before the first heading, including its line breaks.
    :param closing: Optional text to append after the intervals.
    :param continuation_prefix: Text before repeated headings, including line breaks.
    :return: Ordered messages with a date heading on each page.
    """
    heading, _, body = day.partition("\n")
    continuation = continuation_prefix + heading
    stale = translate("schedule.stale")
    if body.startswith(stale):
        continuation += "\n" + stale
    pages = []
    page = [opening + heading]
    length = message_text_length(page[0])
    rows = body.splitlines()
    if closing:
        rows.extend(("", closing))
    for row in rows:
        size = 1 + message_text_length(row)
        if length + size > max_text_length:
            pages.append("\n".join(page).rstrip("\n"))
            page = [continuation]
            length = message_text_length(continuation)
        page.append(row)
        length += size
    pages.append("\n".join(page))
    return tuple(pages)


def format_schedule_time(local: datetime, *, dated: bool = False) -> str:
    """
    Format a local schedule time with its offset during a repeated hour.

    :param local: Aware timestamp already converted to the display zone.
    :param dated: Whether to include the local calendar date.
    :return: Local time with an offset only when the clock time is ambiguous.
    """
    label = local.strftime("%d.%m.%Y о %H:%M" if dated else "%H:%M")
    if local.utcoffset() != local.replace(fold=1 - local.fold).utcoffset():
        offset = local.strftime("%z")
        label += f" (UTC{offset[:3]}:{offset[3:5]})"
    return label


def _period(
    start: datetime,
    end: datetime,
    *,
    time_zone: ZoneInfo,
    icon: str,
    indent: bool,
    source_day: date | None = None,
) -> str:
    start_local, end_local = start.astimezone(time_zone), end.astimezone(time_zone)
    return translate("schedule.period").format(
        indent="    " if indent else "",
        icon=icon,
        start=format_schedule_time(
            start_local,
            dated=source_day is not None and start_local.date() != source_day,
        ),
        end=format_schedule_time(
            end_local,
            dated=end_local.date() > start_local.date() and end_local.time() != time(),
        ),
        duration=format_duration(start, end),
    )


def format_intervals(
    day: DaySchedule,
    *,
    source_zone: ZoneInfo,
    time_zone: ZoneInfo | None = None,
    after: datetime | None = None,
) -> str:
    """
    List outages and planned electricity periods across a validated day.

    :param day: One validated dated schedule.
    :param source_zone: Zone used to establish the source day's boundaries.
    :param time_zone: Display zone for interval times, defaulting to the source zone.
    :param after: Optional cutoff for completed periods, preserving their boundaries.
    :return: Indented localized rows based on validated full-day coverage.
    """
    if not day.outages:
        return translate("status.empty")
    if time_zone is None:
        time_zone = source_zone
    start = datetime.combine(day.day, time(), tzinfo=source_zone)
    finish = datetime.combine(day.day + timedelta(days=1), time(), tzinfo=source_zone)
    periods = []
    for span in day.outages:
        if start < span.start:
            periods.append((start, span.start, "💡"))
        periods.append((span.start, span.end, "▪️"))
        start = span.end
    if start < finish:
        periods.append((start, finish, "💡"))
    rows = [
        _period(
            start, end, time_zone=time_zone, icon=icon, indent=True, source_day=day.day
        )
        for start, end, icon in periods
        if after is None or end > after
    ]
    return "\n".join(rows) or translate("status.empty")


def _event(values: Mapping[str, str], time_zone: ZoneInfo) -> str:
    kind = values["kind"]
    before = values["phase"] == "before"
    start = datetime.fromisoformat(values["event"])
    clock = format_schedule_time(start.astimezone(time_zone))
    text = translate("schedule.before" if before else "schedule.at").format(
        kind=translate("schedule.label." + kind)
        if before
        else translate("schedule.label." + kind).lower(),
        minutes=values["minutes"],
        time=clock,
        icon="🔴" if kind == "outage" else "🟢",
    )
    if values.get("display_date"):
        text += "\n📅 " + values["display_date"]
    if values.get("end"):
        text += "\n" + _period(
            start,
            datetime.fromisoformat(values["end"]),
            time_zone=time_zone,
            icon="▪️" if kind == "outage" else "💡",
            indent=False,
        )
    elif before:
        text += "\n" + ("▪️" if kind == "outage" else "💡") + " " + clock
    if not before and values.get("previous"):
        text += "\n" + translate("schedule.previous." + kind).format(
            duration=format_duration(datetime.fromisoformat(values["previous"]), start)
        )
    return text


def _summary_heading(
    day: date, values: Mapping[str, str], source_zone: ZoneInfo, time_zone: ZoneInfo
) -> str:
    after = values.get("after")
    today = (
        datetime.fromisoformat(after).astimezone(source_zone).date() if after else day
    )
    return format_day_heading(day, today=today if source_zone == time_zone else None)


def format_notification(
    message: Notification,
    *,
    source_zone: ZoneInfo,
    time_zone: ZoneInfo | None = None,
    location: bool = True,
) -> str:
    """
    Render a logical notification without changing delivery identities.

    :param message: Notification and its current-session presentation evidence.
    :param source_zone: Zone of the source schedule calendar.
    :param time_zone: Display zone for timestamps, defaulting to the source zone.
    :param location: Whether to include the household header.
    :return: Telegram HTML with dynamic values escaped.
    """
    if time_zone is None:
        time_zone = source_zone
    values = {key: escape(value) for key, value in message.values.items()}
    if message.key in ("schedule.before", "schedule.at"):
        text = _event(values, time_zone)
    elif message.key == "schedule.resumed":
        blocks = [translate(message.key)]
        if message.days:
            today = message.days[0].day if source_zone == time_zone else None
            for scheduled_day in message.days:
                heading = format_day_heading(scheduled_day.day, today=today)
                detail = (
                    translate("status.no_outages")
                    if scheduled_day.status is ScheduleStatus.NO_OUTAGES
                    else translate("schedule.basis")
                    + "\n"
                    + format_intervals(
                        scheduled_day, source_zone=source_zone, time_zone=time_zone
                    )
                )
                blocks.append(heading + "\n" + detail)
        text = "\n\n".join(blocks)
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
                        source_zone=source_zone,
                        time_zone=time_zone,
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
                values[prefix + "heading"] = _summary_heading(
                    day_date, values, source_zone, time_zone
                )
                values[prefix + "date"] = day_date.strftime("%d.%m.%Y")
        text = translate(message.key).format(**values)
    for included in message.included:
        event_values = included.values
        period = (
            _period(
                datetime.fromisoformat(event_values["event"]),
                datetime.fromisoformat(event_values["end"]),
                time_zone=time_zone,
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
            text += "\n\n" + format_notification(
                included, source_zone=source_zone, time_zone=time_zone, location=False
            )
    if location and (message.stale or any(item.stale for item in message.included)):
        text += "\n" + translate("schedule.stale")
    if location and "group" in values:
        text = translate("status.location").format(group=values["group"]) + "\n" + text
    return text


def format_schedule_change_pages(
    message: Notification,
    *,
    max_text_length: int,
    source_zone: ZoneInfo,
    time_zone: ZoneInfo,
) -> tuple[str, ...]:
    """
    Split a publication or revision into dated pages of complete intervals.

    :param message: Single-day schedule publication or revision.
    :param max_text_length: Maximum visible characters per message.
    :param source_zone: Zone of the source schedule calendar.
    :param time_zone: Display zone for timestamps.
    :return: Ordered pages with the group and schedule date on each page.
    """
    text = format_notification(
        replace(message, included=()), source_zone=source_zone, time_zone=time_zone
    )
    day = date.fromisoformat(message.values["date"])
    heading = _summary_heading(day, message.values, source_zone, time_zone)
    opening, _, body = text.partition(heading + "\n")
    location = translate("status.location").format(
        group=escape(message.values["group"])
    )
    return split_schedule_day(
        heading + "\n" + body,
        max_text_length=max_text_length,
        opening=opening,
        continuation_prefix=location + "\n",
    )


def format_group_change_pages(
    message: Notification,
    *,
    max_text_length: int,
    source_zone: ZoneInfo,
    time_zone: ZoneInfo | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """
    Split an oversized group change into separate dated schedule pages.

    :param message: Group transition with both dated schedule sections.
    :param max_text_length: Maximum visible characters per message.
    :param source_zone: Zone of the source schedule calendar.
    :param time_zone: Display zone for timestamps, defaulting to the source zone.
    :return: Today's pages followed by tomorrow's pages in separate tuples.
    """
    if time_zone is None:
        time_zone = source_zone
    # Pending reminders retain their own deliveries when the summary is split.
    text = format_notification(
        replace(message, included=()), source_zone=source_zone, time_zone=time_zone
    )
    today = (
        datetime.fromisoformat(message.values["after"]).astimezone(source_zone).date()
        if source_zone == time_zone
        else None
    )
    today_heading = format_day_heading(
        date.fromisoformat(message.values["date"]), today=today
    )
    tomorrow_heading = format_day_heading(
        date.fromisoformat(message.values["tomorrow_date"]), today=today
    )
    opening, _, sections = text.partition(today_heading + "\n")
    today_body, _, tomorrow_body = sections.partition(tomorrow_heading + "\n")
    location = (
        translate("status.location").format(group=escape(message.values["group"]))
        + "\n"
    )
    return (
        split_schedule_day(
            today_heading + "\n" + today_body.rstrip("\n"),
            max_text_length=max_text_length,
            opening=opening,
            continuation_prefix=location,
        ),
        split_schedule_day(
            tomorrow_heading + "\n" + tomorrow_body,
            max_text_length=max_text_length,
            opening=location,
            continuation_prefix=location,
        ),
    )
