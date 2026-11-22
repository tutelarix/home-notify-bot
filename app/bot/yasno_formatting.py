"""
Format schedule evidence as compact, escaped HTML.
"""

import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from html import escape, unescape
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from app.bot.icons import OUTAGE_PERIOD_ICON, SUPPLY_PERIOD_ICON
from app.i18n.messages import translate
from app.schedules.yasno_models import DaySchedule, ScheduleStatus, schedule_periods
from app.utils.duration import format_duration

if TYPE_CHECKING:
    from app.schedules.yasno_planner import Notification

_OUTAGE_EVENT_ICON = "🔴"
_RESTORATION_EVENT_ICON = "🟢"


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
    first_line = body.partition("\n")[0]
    if first_line in (
        translate("status.prior_schedule"),
        translate("status.check_failed_section"),
    ):
        continuation += "\n" + first_line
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


def format_schedule_period(
    start: datetime,
    end: datetime,
    *,
    time_zone: ZoneInfo,
    icon: str,
    indent: bool,
    source_day: date | None = None,
    display_date: str = "",
) -> str:
    """
    Render one schedule interval with its local clock times and duration.

    :param start: Aware start time.
    :param end: Aware end time.
    :param time_zone: Zone used for visible times.
    :param icon: Supply or outage icon.
    :param indent: Whether to indent the row within a schedule block.
    :param source_day: Source schedule date, when it labels the enclosing block.
    :param display_date: Explicit date label for a standalone row.
    :return: Localized interval row.
    """
    start_local, end_local = start.astimezone(time_zone), end.astimezone(time_zone)
    start_label = format_schedule_time(
        start_local,
        dated=source_day is not None and start_local.date() != source_day,
    )
    return translate("schedule.period").format(
        indent="    " if indent else "",
        icon=icon,
        start=f"{display_date} · {start_label}" if display_date else start_label,
        end=format_schedule_time(
            end_local,
            dated=(end_local.date() > start_local.date() and end_local.time() != time())
            or end_local.date() > start_local.date() + timedelta(days=1),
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
    rows = [
        format_schedule_period(
            span.start,
            span.end,
            time_zone=time_zone,
            icon=OUTAGE_PERIOD_ICON if outage else SUPPLY_PERIOD_ICON,
            indent=True,
            source_day=day.day,
        )
        for span, outage in schedule_periods(day, source_zone=source_zone)
        if after is None or span.end.astimezone(UTC) > after.astimezone(UTC)
    ]
    return "\n".join(rows) or translate("status.empty")


def _event(
    values: Mapping[str, str], time_zone: ZoneInfo, *, evaluated_at: datetime | None
) -> str:
    kind = values["kind"]
    before = values["phase"] == "before"
    start = datetime.fromisoformat(values["event"])
    local_start = start.astimezone(time_zone)
    display_date = (
        local_start.strftime("%d.%m.%Y")
        if evaluated_at is not None
        and local_start.date() != evaluated_at.astimezone(time_zone).date()
        else ""
    )
    clock = format_schedule_time(local_start)
    has_end = bool(values.get("end"))
    label = translate("schedule.label." + kind)
    key = (
        "schedule.before"
        if before
        else "schedule.at"
        if has_end
        else "schedule.at.timed"
    )
    text = translate(key).format(
        kind=(label.lower() if before or not has_end else label),
        minutes=values["minutes"],
        time=f"{display_date} · {clock}" if display_date else clock,
        icon=_OUTAGE_EVENT_ICON if kind == "outage" else _RESTORATION_EVENT_ICON,
    )
    icon = OUTAGE_PERIOD_ICON if kind == "outage" else SUPPLY_PERIOD_ICON
    if has_end:
        text += "\n" + format_schedule_period(
            start,
            datetime.fromisoformat(values["end"]),
            time_zone=time_zone,
            icon=icon,
            indent=False,
            display_date=display_date,
        )
    elif before:
        time = f"{display_date} · {clock}" if display_date else clock
        text += f"\n{icon} {time}"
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
        text = _event(values, time_zone, evaluated_at=message.evaluated_at)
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
        for prefix, field in (("", "intervals"), ("tomorrow_", "tomorrow_intervals")):
            date_value = values.get(prefix + "date")
            day = next(
                (day for day in message.days if day.day.isoformat() == date_value), None
            )
            if day is not None:
                if day.status is ScheduleStatus.APPLIES:
                    values[field] = (
                        translate("schedule.basis")
                        + "\n"
                        + format_intervals(
                            day,
                            source_zone=source_zone,
                            time_zone=time_zone,
                            after=datetime.fromisoformat(values["after"])
                            if "after" in values
                            else None,
                        )
                    )
                else:
                    key = {
                        ScheduleStatus.NO_OUTAGES: "status.no_outages",
                        ScheduleStatus.EMERGENCY: "status.emergency",
                        ScheduleStatus.WAITING: "schedule.tomorrow_unpublished"
                        if prefix
                        else "status.waiting",
                    }.get(day.status, "status.unknown")
                    values[field] = translate(key)
            elif date_value:
                values[field] = translate("status.unknown")
            if date_value:
                day_date = date.fromisoformat(date_value)
                values[prefix + "heading"] = _summary_heading(
                    day_date, values, source_zone, time_zone
                )
                values[prefix + "date"] = day_date.strftime("%d.%m.%Y")
        key = message.key
        if key == "schedule.group_changed" and not values.get("previous_group"):
            key = "schedule.group_changed_unknown"
        text = translate(key).format(**values)
    for included in message.included:
        event_values = included.values
        period = (
            format_schedule_period(
                datetime.fromisoformat(event_values["event"]),
                datetime.fromisoformat(event_values["end"]),
                time_zone=time_zone,
                icon=(
                    OUTAGE_PERIOD_ICON
                    if event_values["kind"] == "outage"
                    else SUPPLY_PERIOD_ICON
                ),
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
