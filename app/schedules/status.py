"""
Render immutable monitor evidence without network or notification decisions.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from html import escape
from zoneinfo import ZoneInfo

from app.i18n.messages import translate
from app.schedules.formatting import format_day_heading, format_intervals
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
        if stale and day.status is ScheduleStatus.NO_OUTAGES:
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


def format_status(snapshot: StatusSnapshot, *, now: datetime) -> str:
    """
    Render current dated evidence with explicit uncertainty and outage labels.

    :param snapshot: One immutable monitor view, read once by the caller.
    :param now: Aware command time.
    :return: Ukrainian status text without performing I/O.
    """
    local = now.astimezone(_KYIV)
    today = local.date()
    tomorrow = today + timedelta(days=1)
    by_date = {day.day: day for day in snapshot.days if day.day in (today, tomorrow)}
    current = by_date.get(today)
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
        current is None
        or current.status
        not in (
            ScheduleStatus.APPLIES,
            ScheduleStatus.NO_OUTAGES,
            ScheduleStatus.EMERGENCY,
        )
    ):
        lines.append(translate("status.suspended"))
    if snapshot.failed:
        lines.append("")
    lines.append(_line(current, expected=today, tomorrow=False, stale=snapshot.failed))
    usable = (
        current is not None
        and current.status in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES)
        and not snapshot.emergency
    )
    if usable:
        event = _next_event(tuple(by_date.values()), now)
        if event:
            stamp, kind = event
            event_local = stamp.astimezone(_KYIV)
            when = (
                event_local.strftime("%H:%M")
                if event_local.date() == today
                else event_local.strftime("%d.%m.%Y о %H:%M")
            )
            lines.append("")
            lines.append(
                translate(
                    (
                        "status.next."
                        if event_local.date() == today
                        else "status.next_date."
                    )
                    + kind
                ).format(time=when)
            )
    tomorrow_day = by_date.get(tomorrow)
    if local.hour >= _TOMORROW_WAITING_HOUR or (
        tomorrow_day is not None
        and tomorrow_day.status
        in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES, ScheduleStatus.EMERGENCY)
    ):
        lines.append("")
        lines.append(
            _line(tomorrow_day, expected=tomorrow, tomorrow=True, stale=snapshot.failed)
        )
    lines.append("")
    if snapshot.successful_at:
        lines.append(
            translate(
                "status.checked_failed" if snapshot.failed else "status.checked"
            ).format(
                time=snapshot.successful_at.astimezone(_KYIV).strftime(
                    "%d.%m.%Y о %H:%M"
                )
            )
        )
    else:
        lines.append(translate("status.never_checked"))
    return "\n".join(lines)
