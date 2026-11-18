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
    message_text_length,
    split_schedule_day,
)
from app.i18n.messages import translate
from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

_KYIV = ZoneInfo("Europe/Kyiv")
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
    day: DaySchedule | None, *, expected: date, tomorrow: bool, stale: bool = False
) -> str:
    prefix = (
        format_day_heading(
            expected, today=expected - timedelta(days=1) if tomorrow else expected
        )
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
        + format_intervals(day)
    )


def _next_event(
    days: tuple[DaySchedule, ...], now: datetime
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
            local = stamp.astimezone(_KYIV)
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
    snapshot: StatusSnapshot, by_date: dict[date, DaySchedule], now: datetime
) -> tuple[datetime, str] | None:
    current = by_date.get(now.astimezone(_KYIV).date())
    if (
        current is None
        or current.status not in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES)
        or snapshot.emergency
    ):
        return None
    return _next_event(tuple(by_date.values()), now)


def _event_time(stamp: datetime, *, now: datetime) -> tuple[bool, str]:
    local = stamp.astimezone(_KYIV)
    dated = local.date() != now.astimezone(_KYIV).date()
    return dated, local.strftime("%d.%m.%Y о %H:%M" if dated else "%H:%M")


def _display_days(snapshot: StatusSnapshot, today: date) -> dict[date, DaySchedule]:
    tomorrow = today + timedelta(days=1)
    return {day.day: day for day in snapshot.days if day.day in (today, tomorrow)}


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


def format_schedule_overview(snapshot: StatusSnapshot, *, now: datetime) -> str:
    """
    Render a planned transition and any relevant YASNO warnings.

    :param snapshot: Cached schedule evidence.
    :param now: Aware command time.
    :return: Compact Ukrainian schedule status.
    """
    lines = []
    if snapshot.unavailable:
        lines.append(translate("status.monitor_unavailable"))
    elif snapshot.failed:
        lines.append(translate("status.check_failed"))
    today = now.astimezone(_KYIV).date()
    by_date = _display_days(snapshot, today)
    current = by_date.get(today)
    confirmed = _confirmed_days(snapshot, by_date)
    if current is not None and current.status is ScheduleStatus.EMERGENCY:
        key = "status.emergency" if today in confirmed else "overview.emergency_stale"
        if today not in confirmed and snapshot.group is not None:
            lines.insert(
                0, translate("status.location").format(group=escape(snapshot.group))
            )
        return "\n".join([*lines, translate(key)])
    if snapshot.emergency:
        return "\n".join([*lines, translate("overview.emergency_stale")])
    if snapshot.successful_at is None and not snapshot.days:
        return "\n".join(lines) or translate("status.fresh_waiting")
    event = _usable_event(snapshot, confirmed, now)
    if event is None:
        return "\n".join(lines) or translate("overview.no_planned_event")
    stamp, kind = event
    dated, when = _event_time(stamp, now=now)
    key = "overview.next_date." if dated else "overview.next."
    return "\n".join([*lines, translate(key + kind).format(time=when)])


def _status_sections(
    snapshot: StatusSnapshot, now: datetime
) -> tuple[str, str, str, str]:
    local = now.astimezone(_KYIV)
    today = local.date()
    tomorrow = today + timedelta(days=1)
    by_date = _display_days(snapshot, today)
    current = by_date.get(today)
    confirmed = _confirmed_days(snapshot, by_date)
    lines = [
        translate("status.location").format(
            group=escape(snapshot.group or translate("status.group_unknown"))
        ),
    ]
    if snapshot.failed:
        lines.append(translate("status.check_failed"))
    if snapshot.unavailable:
        lines.append(translate("status.monitor_unavailable"))
    if snapshot.successful_at is None and not snapshot.days:
        lines.append(translate("status.fresh_waiting"))
    if snapshot.emergency and (
        current is None or current.status is not ScheduleStatus.EMERGENCY
    ):
        lines.append(translate("overview.emergency_stale"))
    if snapshot.failed:
        lines.append("")
    opening = "\n".join(lines) + "\n"
    today_text = _line(
        current,
        expected=today,
        tomorrow=False,
        stale=today not in confirmed
        or (
            snapshot.emergency
            and current is not None
            and current.status is not ScheduleStatus.EMERGENCY
        ),
    )
    event = _usable_event(snapshot, confirmed, now)
    if event is not None:
        stamp, kind = event
        dated, when = _event_time(stamp, now=now)
        key = "status.next_date." if dated else "status.next."
        today_text += "\n\n" + translate(key + kind).format(time=when)
    tomorrow_day = by_date.get(tomorrow)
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
            stale=tomorrow not in confirmed,
        )
    if snapshot.successful_at:
        closing = translate(
            "status.checked_failed"
            if snapshot.failed or snapshot.unavailable
            else "status.checked"
        ).format(
            time=snapshot.successful_at.astimezone(_KYIV).strftime("%d.%m.%Y о %H:%M")
        )
    else:
        closing = translate("status.never_checked")
    return opening, today_text, tomorrow_text, closing


def format_status(snapshot: StatusSnapshot, *, now: datetime) -> str:
    """
    Render current dated evidence with explicit uncertainty and outage labels.

    :param snapshot: One immutable monitor view, read once by the caller.
    :param now: Aware command time.
    :return: Ukrainian status text without performing I/O.
    """
    opening, today, tomorrow, closing = _status_sections(snapshot, now)
    return "\n\n".join(filter(None, (opening + today, tomorrow, closing)))


def format_status_messages(
    snapshot: StatusSnapshot, *, now: datetime, max_text_length: int
) -> tuple[str, ...]:
    """
    Format a schedule reply, splitting by date and then by complete rows.

    :param snapshot: Cached monitor evidence.
    :param now: Aware command time.
    :param max_text_length: Maximum visible characters per message.
    :return: Ordered, self-contained HTML messages.
    """
    opening, today, tomorrow, closing = _status_sections(snapshot, now)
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
