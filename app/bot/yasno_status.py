"""
Render immutable monitor evidence without network or notification decisions.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from html import escape
from zoneinfo import ZoneInfo

from app.bot.yasno_formatting import (
    format_day_heading,
    format_intervals,
    format_schedule_time,
    message_text_length,
    split_schedule_day,
)
from app.i18n.messages import translate
from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

_TOMORROW_WAITING_HOUR = 19


@dataclass(frozen=True)
class StatusSnapshot:
    """
    Expose in-process evidence independently of durable notification history.
    """

    group: str | None = None
    days: tuple[DaySchedule, ...] = ()
    checked_at: datetime | None = None
    successful_at: datetime | None = None
    failed: bool = False
    emergency: bool = False
    unavailable: bool = False
    confirmed_today: date | None = None  # Local date validated in the latest check.
    confirmed_tomorrow: date | None = None


def _line(
    day: DaySchedule | None,
    *,
    expected: date,
    tomorrow: bool,
    source_zone: ZoneInfo,
    time_zone: ZoneInfo,
    stale: bool = False,
) -> str:
    if tomorrow and stale and day is not None and day.status is ScheduleStatus.WAITING:
        return ""
    today = expected - timedelta(days=int(tomorrow))
    prefix = (
        format_day_heading(expected, today=today if source_zone == time_zone else None)
        + "\n"
    )
    if day is None:
        return prefix + translate("status.unknown")
    key = {
        ScheduleStatus.EMERGENCY: "status.emergency",
        ScheduleStatus.NO_OUTAGES: "status.no_outages",
        ScheduleStatus.WAITING: "status.waiting_tomorrow"
        if tomorrow
        else "status.waiting",
    }.get(day.status)
    if key:
        if stale and day.status is ScheduleStatus.EMERGENCY and not tomorrow:
            return prefix + translate("overview.emergency_stale")
        if stale and day.status in (
            ScheduleStatus.NO_OUTAGES,
            ScheduleStatus.EMERGENCY,
        ):
            prefix += translate("schedule.stale") + "\n"
        return prefix + translate(key)
    if day.status is not ScheduleStatus.APPLIES:
        return prefix + translate("status.unknown")
    return (
        prefix
        + translate("schedule.stale" if stale else "schedule.basis")
        + "\n"
        + format_intervals(day, source_zone=source_zone, time_zone=time_zone)
    )


def _next_event(
    days: tuple[DaySchedule, ...], now: datetime, source_zone: ZoneInfo
) -> tuple[datetime, str] | None:
    known = {day.day: day for day in days}
    spans: list[Interval] = []
    for day in sorted(days, key=lambda item: item.day):
        if day.status is not ScheduleStatus.APPLIES:
            continue
        for span in day.outages:
            if spans and spans[-1].end == span.start:
                spans[-1] = Interval(spans[-1].start, span.end)
            else:
                spans.append(span)
    events = []
    for span in spans:
        for stamp, kind in ((span.start, "outage"), (span.end, "restoration")):
            local = stamp.astimezone(source_zone)
            if local.time() == time():
                neighbor = known.get(
                    local.date() - timedelta(days=1)
                    if kind == "outage"
                    else local.date()
                )
                if neighbor is None or neighbor.status not in (
                    ScheduleStatus.APPLIES,
                    ScheduleStatus.NO_OUTAGES,
                ):
                    continue
            if stamp.astimezone(UTC) > now.astimezone(UTC):
                events.append((stamp, kind))
    return min(events, key=lambda item: item[0].astimezone(UTC)) if events else None


def _usable_event(
    snapshot: StatusSnapshot,
    by_date: dict[date, DaySchedule],
    now: datetime,
    source_zone: ZoneInfo,
) -> tuple[datetime, str] | None:
    current = by_date.get(now.astimezone(source_zone).date())
    if (
        current is None
        or current.status not in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES)
        or snapshot.emergency
    ):
        return None
    return _next_event(tuple(by_date.values()), now, source_zone)


def _event_time(
    stamp: datetime, *, now: datetime, time_zone: ZoneInfo
) -> tuple[bool, str]:
    local = stamp.astimezone(time_zone)
    dated = local.date() != now.astimezone(time_zone).date()
    return dated, format_schedule_time(local, dated=dated)


def _display_days(snapshot: StatusSnapshot, today: date) -> dict[date, DaySchedule]:
    tomorrow = today + timedelta(days=1)
    return {
        day.day: day
        for day in snapshot.days
        if day.day in (today, tomorrow)
        and (
            day.day != today
            or day.status is not ScheduleStatus.EMERGENCY
            or snapshot.emergency
        )
    }


def _confirmed_days(
    snapshot: StatusSnapshot, days: dict[date, DaySchedule]
) -> dict[date, DaySchedule]:
    if snapshot.unavailable:
        return {}
    if not snapshot.failed:
        return days
    return {
        day: days[day]
        for day in (snapshot.confirmed_today, snapshot.confirmed_tomorrow)
        if day is not None and day in days
    }


def _emergency_is_current(snapshot: StatusSnapshot, today: date) -> bool:
    return (
        snapshot.emergency
        and snapshot.confirmed_today == today
        and not snapshot.unavailable
    )


def _check_failure_notice(snapshot: StatusSnapshot, source_zone: ZoneInfo) -> str:
    if not snapshot.unavailable and snapshot.checked_at is not None:
        today = snapshot.checked_at.astimezone(source_zone).date()
        tomorrow = today + timedelta(days=1)
        today_confirmed = snapshot.confirmed_today == today
        tomorrow_confirmed = snapshot.confirmed_tomorrow == tomorrow
        if today_confirmed != tomorrow_confirmed:
            failed = tomorrow if today_confirmed else today
            return translate("status.check_failed_date").format(date=f"{failed:%d.%m}")
    return translate("status.check_failed")


def format_schedule_overview(
    snapshot: StatusSnapshot,
    *,
    now: datetime,
    source_zone: ZoneInfo,
    time_zone: ZoneInfo | None = None,
) -> str:
    """
    Render a planned transition and any relevant YASNO warnings.

    :param snapshot: Cached schedule evidence.
    :param now: Aware command time.
    :param source_zone: Zone used for the schedule calendar and boundaries.
    :param time_zone: Display zone for the next event, defaulting to the source zone.
    :return: Compact Ukrainian schedule status.
    """
    lines = []
    if snapshot.unavailable:
        lines.append(translate("status.monitor_unavailable"))
    elif snapshot.failed:
        lines.append(_check_failure_notice(snapshot, source_zone))
    today = now.astimezone(source_zone).date()
    by_date = _display_days(snapshot, today)
    current = by_date.get(today)
    confirmed = _confirmed_days(snapshot, by_date)
    if current is not None and current.status is ScheduleStatus.EMERGENCY:
        active = _emergency_is_current(snapshot, today)
        key = "status.emergency" if active else "overview.emergency_stale"
        if not active and snapshot.group is not None:
            lines.insert(
                0, translate("status.location").format(group=escape(snapshot.group))
            )
        return "\n".join([*lines, translate(key)])
    if snapshot.emergency:
        return "\n".join([*lines, translate("overview.emergency_stale")])
    if snapshot.successful_at is None and not snapshot.days:
        return "\n".join(lines) or translate("status.fresh_waiting")
    event = _usable_event(snapshot, confirmed, now, source_zone)
    if event is None:
        return "\n".join(lines) or translate("overview.no_planned_event")
    stamp, kind = event
    dated, when = _event_time(stamp, now=now, time_zone=time_zone or source_zone)
    key = "overview.next_date." if dated else "overview.next."
    return "\n".join([*lines, translate(key + kind).format(time=when)])


def _status_sections(
    snapshot: StatusSnapshot, now: datetime, source_zone: ZoneInfo, time_zone: ZoneInfo
) -> tuple[str, str, str, str]:
    local = now.astimezone(source_zone)
    today = local.date()
    tomorrow = today + timedelta(days=1)
    by_date = _display_days(snapshot, today)
    current = by_date.get(today)
    confirmed = _confirmed_days(snapshot, by_date)
    current_emergency = (
        current is not None and current.status is ScheduleStatus.EMERGENCY
    )
    lines = [
        translate("status.location").format(
            group=escape(snapshot.group or translate("status.group_unknown"))
        ),
    ]
    if snapshot.failed:
        lines.append(_check_failure_notice(snapshot, source_zone))
    if snapshot.unavailable:
        lines.append(translate("status.monitor_unavailable"))
    if snapshot.successful_at is None and not snapshot.days:
        lines.append(translate("status.fresh_waiting"))
    if snapshot.emergency and not current_emergency:
        lines.append(translate("overview.emergency_stale"))
    if snapshot.failed:
        lines.append("")
    opening = "\n".join(lines) + "\n"
    today_text = _line(
        current,
        expected=today,
        tomorrow=False,
        source_zone=source_zone,
        time_zone=time_zone,
        stale=(
            not _emergency_is_current(snapshot, today)
            if current_emergency
            else today not in confirmed or snapshot.emergency
        ),
    )
    event = _usable_event(snapshot, confirmed, now, source_zone)
    if event is not None:
        stamp, kind = event
        dated, when = _event_time(stamp, now=now, time_zone=time_zone)
        key = "status.next_date." if dated else "status.next."
        today_text += "\n\n" + translate(key + kind).format(time=when)
    tomorrow_day = by_date.get(tomorrow)
    if (
        tomorrow_day is not None
        and tomorrow_day.status is ScheduleStatus.EMERGENCY
        and tomorrow not in confirmed
    ):
        tomorrow_day = None
    tomorrow_text = ""
    if local.hour >= _TOMORROW_WAITING_HOUR or (
        tomorrow_day is not None
        and tomorrow_day.status
        in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES, ScheduleStatus.EMERGENCY)
    ):
        tomorrow_text = _line(
            tomorrow_day,
            expected=tomorrow,
            tomorrow=True,
            source_zone=source_zone,
            time_zone=time_zone,
            stale=tomorrow not in confirmed,
        )
    if snapshot.successful_at:
        closing = translate(
            "status.checked_failed"
            if snapshot.failed or snapshot.unavailable
            else "status.checked"
        ).format(
            time=snapshot.successful_at.astimezone(time_zone).strftime(
                "%d.%m.%Y о %H:%M"
            )
        )
    else:
        closing = translate("status.never_checked")
    return opening, today_text, tomorrow_text, closing


def format_status(
    snapshot: StatusSnapshot,
    *,
    now: datetime,
    source_zone: ZoneInfo,
    time_zone: ZoneInfo | None = None,
) -> str:
    """
    Render current dated evidence with explicit uncertainty and outage labels.

    :param snapshot: One immutable monitor view, read once by the caller.
    :param now: Aware command time.
    :param source_zone: Zone used for the schedule calendar and boundaries.
    :param time_zone: Display zone for timestamps, defaulting to the source zone.
    :return: Ukrainian status text without performing I/O.
    """
    opening, today, tomorrow, closing = _status_sections(
        snapshot, now, source_zone, time_zone or source_zone
    )
    return "\n\n".join(filter(None, (opening + today, tomorrow, closing)))


def format_status_messages(
    snapshot: StatusSnapshot,
    *,
    now: datetime,
    max_text_length: int,
    source_zone: ZoneInfo,
    time_zone: ZoneInfo | None = None,
) -> tuple[str, ...]:
    """
    Format a schedule reply, splitting by date and then by complete rows.

    :param snapshot: Cached monitor evidence.
    :param now: Aware command time.
    :param max_text_length: Maximum visible characters per message.
    :param source_zone: Zone used for the schedule calendar and boundaries.
    :param time_zone: Display zone for timestamps, defaulting to the source zone.
    :return: Ordered, self-contained HTML messages.
    """
    opening, today, tomorrow, closing = _status_sections(
        snapshot, now, source_zone, time_zone or source_zone
    )
    text = "\n\n".join(filter(None, (opening + today, tomorrow, closing)))
    if message_text_length(text) <= max_text_length:
        return (text,)
    if tomorrow:
        return split_schedule_day(
            today, opening=opening, max_text_length=max_text_length
        ) + split_schedule_day(
            tomorrow, closing=closing, max_text_length=max_text_length
        )
    return split_schedule_day(
        today, opening=opening, closing=closing, max_text_length=max_text_length
    )
