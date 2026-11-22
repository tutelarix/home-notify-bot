"""
Render immutable monitor evidence without network or notification decisions.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from html import escape
from zoneinfo import ZoneInfo

from app.bot.icons import OUTAGE_PERIOD_ICON, SUPPLY_PERIOD_ICON
from app.bot.yasno_formatting import (
    format_day_heading,
    format_intervals,
    format_schedule_period,
    format_schedule_time,
    message_text_length,
    split_schedule_day,
)
from app.i18n.messages import translate
from app.schedules.yasno_models import (
    DaySchedule,
    Interval,
    ScheduleStatus,
    schedule_periods,
)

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
    previous_day: DaySchedule | None = None


def _line(
    day: DaySchedule | None,
    *,
    expected: date,
    tomorrow: bool,
    source_zone: ZoneInfo,
    time_zone: ZoneInfo,
    stale: bool = False,
    partial_failure: bool = False,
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
            prefix += (
                translate(
                    "status.check_failed_section"
                    if partial_failure
                    else "schedule.stale"
                )
                + "\n"
            )
        return prefix + translate(key)
    if day.status is not ScheduleStatus.APPLIES:
        return prefix + translate("status.unknown")
    return (
        prefix
        + translate(
            "status.check_failed_section"
            if partial_failure
            else "status.prior_schedule"
            if stale
            else "schedule.basis"
        )
        + "\n"
        + format_intervals(day, source_zone=source_zone, time_zone=time_zone)
    )


def _boundary_is_known(
    stamp: datetime,
    known: dict[date, DaySchedule],
    source_zone: ZoneInfo,
    *,
    start: bool,
) -> bool:
    local = stamp.astimezone(source_zone)
    if local.time() != time():
        return True
    neighbor_date = local.date() - timedelta(days=1) if start else local.date()
    neighbor = known.get(neighbor_date)
    return neighbor is not None and neighbor.status in (
        ScheduleStatus.APPLIES,
        ScheduleStatus.NO_OUTAGES,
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
            if stamp.astimezone(UTC) > now.astimezone(UTC) and _boundary_is_known(
                stamp, known, source_zone, start=kind == "outage"
            ):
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


def _overview_event(
    event: tuple[datetime, str], *, now: datetime, time_zone: ZoneInfo
) -> str:
    stamp, kind = event
    dated, when = _event_time(stamp, now=now, time_zone=time_zone)
    key = "overview.next_date." if dated else "overview.next."
    return translate(key + kind).format(time=when)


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


def _failed_date(snapshot: StatusSnapshot, source_zone: ZoneInfo) -> date | None:
    if not snapshot.unavailable and snapshot.checked_at is not None:
        today = snapshot.checked_at.astimezone(source_zone).date()
        tomorrow = today + timedelta(days=1)
        today_confirmed = snapshot.confirmed_today == today
        tomorrow_confirmed = snapshot.confirmed_tomorrow == tomorrow
        if today_confirmed != tomorrow_confirmed:
            return tomorrow if today_confirmed else today
    return None


def _check_failure_notice(snapshot: StatusSnapshot, source_zone: ZoneInfo) -> str:
    failed = _failed_date(snapshot, source_zone)
    if failed is not None:
        return translate("status.check_failed_date").format(date=f"{failed:%d.%m}")
    return translate("status.check_failed")


def _overview_intervals(
    confirmed: dict[date, DaySchedule],
    *,
    now: datetime,
    event: tuple[datetime, str] | None,
    source_zone: ZoneInfo,
    time_zone: ZoneInfo,
) -> str:
    periods: list[tuple[Interval, bool]] = []
    for day in sorted(confirmed.values(), key=lambda item: item.day):
        for span, outage in schedule_periods(day, source_zone=source_zone):
            if periods:
                previous, previous_outage = periods[-1]
                if previous_outage == outage and previous.end.astimezone(
                    UTC
                ) == span.start.astimezone(UTC):
                    periods[-1] = (Interval(previous.start, span.end), outage)
                    continue
            periods.append((span, outage))

    now_utc = now.astimezone(UTC)
    next_utc = event[0].astimezone(UTC) if event is not None else None
    local_day = now.astimezone(time_zone).date()
    lines: list[str] = []
    for span, outage in periods:
        start_utc = span.start.astimezone(UTC)
        kind = "outage" if outage else "restoration"
        if start_utc <= now_utc < span.end.astimezone(UTC):
            if next_utc is None and not outage:
                break
            phase = "current"
        elif start_utc == next_utc:
            phase = "following"
        else:
            continue
        start_known = _boundary_is_known(span.start, confirmed, source_zone, start=True)
        end_known = _boundary_is_known(span.end, confirmed, source_zone, start=False)
        if phase == "following" and not (start_known and end_known):
            assert event is not None
            lines.append(_overview_event(event, now=now, time_zone=time_zone))
            continue
        lines.append(translate(f"overview.{phase}.{kind}"))
        if phase == "current" and next_utc is None:
            if start_known:
                _, when = _event_time(span.start, now=now, time_zone=time_zone)
                lines.append(translate("overview.outage_from").format(time=when))
            break
        if not (start_known and end_known):
            continue
        start_day = span.start.astimezone(time_zone).date()
        lines.append(
            format_schedule_period(
                span.start,
                span.end,
                time_zone=time_zone,
                icon=OUTAGE_PERIOD_ICON if outage else SUPPLY_PERIOD_ICON,
                indent=False,
                display_date=start_day.strftime("%d.%m.%Y")
                if start_day != local_day
                else "",
            )
        )
    return "\n".join(lines)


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
    if snapshot.emergency:
        active = (
            current is not None
            and current.status is ScheduleStatus.EMERGENCY
            and _emergency_is_current(snapshot, today)
        )
        key = "overview.emergency" if active else "overview.emergency_stale"
        return "\n".join([*lines, translate(key)])
    if snapshot.successful_at is None and not snapshot.days:
        return "\n".join(lines) or translate("status.fresh_waiting")
    event = _usable_event(snapshot, confirmed, now, source_zone)
    yesterday = today - timedelta(days=1)
    previous = snapshot.previous_day
    if snapshot.confirmed_today == yesterday:
        previous = next(
            (day for day in snapshot.days if day.day == yesterday), previous
        )
    periods = confirmed
    if today in confirmed and previous is not None and previous.day == yesterday:
        periods = {**confirmed, yesterday: previous}
    intervals = _overview_intervals(
        periods,
        now=now,
        event=event,
        source_zone=source_zone,
        time_zone=time_zone or source_zone,
    )
    if event is None:
        if intervals:
            lines.append(intervals)
        if snapshot.failed or snapshot.unavailable:
            return "\n".join(lines)
        if today in confirmed and confirmed[today].status is ScheduleStatus.NO_OUTAGES:
            return translate("overview.no_outages")
        tomorrow = confirmed.get(today + timedelta(days=1))
        if tomorrow is not None and tomorrow.status is ScheduleStatus.WAITING:
            lines.append(translate("overview.tomorrow_unpublished"))
        return "\n".join(lines) or translate("overview.no_planned_event")
    if intervals:
        return "\n".join([*lines, intervals])
    return "\n".join(
        [*lines, _overview_event(event, now=now, time_zone=time_zone or source_zone)]
    )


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
    failed_date = _failed_date(snapshot, source_zone) if snapshot.failed else None
    failed_schedule = by_date.get(failed_date) if failed_date is not None else None
    dated_warning = failed_schedule is not None and failed_schedule.status in (
        ScheduleStatus.APPLIES,
        ScheduleStatus.NO_OUTAGES,
    )
    if snapshot.failed and not dated_warning:
        lines.append(_check_failure_notice(snapshot, source_zone))
    if snapshot.unavailable:
        lines.append(translate("status.monitor_unavailable"))
    if (
        snapshot.successful_at is None
        and not snapshot.days
        and not snapshot.failed
        and not snapshot.unavailable
        and not snapshot.emergency
    ):
        heading = format_day_heading(
            today, today=today if source_zone == time_zone else None
        )
        return (
            "\n".join(lines) + "\n",
            heading + "\n⏳ " + translate("status.fresh_waiting"),
            "",
            "",
        )
    if snapshot.emergency and not current_emergency:
        lines.append(translate("overview.emergency_stale"))
    if snapshot.failed and not dated_warning:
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
        partial_failure=dated_warning and failed_date == today,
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
            partial_failure=dated_warning and failed_date == tomorrow,
        )
    if snapshot.successful_at:
        key = (
            "status.last_successful_check"
            if snapshot.failed or snapshot.unavailable
            else "status.checked"
        )
        closing = translate(key).format(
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
