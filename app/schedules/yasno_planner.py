"""
Decide dated notifications without HTTP, storage or Telegram operations.
"""

import hashlib
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.schedules.yasno import Snapshot
from app.schedules.yasno_models import DaySchedule, Interval, ScheduleStatus

_REFRESH_SECONDS = 600
_FAILURE_SECONDS = 1200
_REMINDER_MINUTES = 30
_EVENT_GRACE_SECONDS = 5


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class Notification:
    """
    Describe a logical localized message independent of delivery.
    """

    identity: str
    key: str
    values: dict[str, str]
    stale: bool = False
    covers: tuple[str, ...] = ()
    included: tuple[Notification, ...] = ()
    days: tuple[DaySchedule, ...] = ()


@dataclass(frozen=True)
class _Reminder:
    identity: str
    when: datetime
    event: datetime
    kind: str
    group: str
    known_at: datetime


def _midnight(day: date, source_zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time(), source_zone)


def _signature(day: DaySchedule, now: datetime) -> str:
    return repr(
        (
            day.day,
            day.status.value,
            tuple(
                (span.start.isoformat(), span.end.isoformat())
                for span in day.outages
                if span.end > now
            ),
        )
    )


class Planner:
    """
    Keep only current-session schedule evidence and deterministic decisions.
    """

    def __init__(
        self,
        namespace: str,
        *,
        source_zone: ZoneInfo,
        time_zone: ZoneInfo | None = None,
        emergency: bool = False,
    ) -> None:
        """
        Initialize without restoring a schedule.

        :param namespace: Stable household namespace without raw address text.
        :param source_zone: YASNO calendar zone for comparing dated evidence.
        :param time_zone: Display zone, defaulting to the source zone.
        :param emergency: Last known emergency latch from transition metadata.
        """
        self._namespace = namespace
        self._source_zone = source_zone
        self._time_zone = time_zone if time_zone is not None else source_zone
        self._emergency = emergency
        self._group: str | None = None
        self._pending_group_change = False
        self._days: dict[date, DaySchedule] = {}
        self._reminders: tuple[_Reminder, ...] = ()
        self._emitted: set[str] = set()
        self._stale = False
        self._failure_start: float | None = None
        self._failure_identity = ""
        self._warned = False
        self._updated: datetime | None = None
        self._tomorrow_seen: set[date] = set()

    @property
    def emergency(self) -> bool:
        """
        Report the emergency latch for durable transition metadata.

        :return: Whether positive evidence is required before reminders resume.
        """
        return self._emergency

    @property
    def next_refresh_seconds(self) -> int:
        """
        Return the normal source refresh interval.

        :return: Refresh interval in seconds, excluding rate-limit backoff.
        """
        return _REFRESH_SECONDS

    def _notification(
        self, key: str, discriminator: str, **values: str
    ) -> Notification:
        return Notification(
            _digest(f"{self._namespace}:{key}:{discriminator}"), key, values
        )

    def resolve_group(self, group: str) -> None:
        """
        Invalidate obsolete reminders as soon as a new group is confirmed.

        :param group: Address-resolved group, independent of schedule availability.
        """
        if self._group != group:
            self._pending_group_change = (
                self._pending_group_change or self._group is not None
            )
            self._group = group
            self._days.clear()
            self._reminders = ()
            self._updated = None

    def failed(self, *, now: datetime, elapsed: float) -> None:
        """
        Start or continue a source failure without discarding valid dated data.

        :param now: Aware wall time identifying this failure episode.
        :param elapsed: Monotonic clock reading in seconds.
        """
        self._stale = True
        if self._failure_start is None:
            self._failure_start = elapsed
            self._failure_identity = now.isoformat()

    def health(self, *, elapsed: float) -> tuple[Notification, ...]:
        """
        Emit one warning after the continuous failure threshold.

        :param elapsed: Monotonic clock reading in seconds.
        :return: Newly due source warning, if any.
        """
        if (
            self._failure_start is not None
            and not self._warned
            and elapsed - self._failure_start >= _FAILURE_SECONDS
        ):
            self._warned = True
            return (
                self._notification("schedule.source_failed", self._failure_identity),
            )
        return ()

    def _events(self) -> list[tuple[datetime, str]]:
        spans: list[Interval] = []
        for day in sorted(self._days.values(), key=lambda item: item.day):
            if day.status is ScheduleStatus.APPLIES:
                for span in day.outages:
                    if spans and spans[-1].end == span.start:
                        spans[-1] = Interval(spans[-1].start, span.end)
                    else:
                        spans.append(span)
        events = []
        for span in spans:
            start_day = span.start.astimezone(self._source_zone).date()
            end_day = span.end.astimezone(self._source_zone).date()
            previous = self._days.get(start_day - timedelta(days=1))
            following = self._days.get(end_day)
            if span.start != _midnight(start_day, self._source_zone) or (
                previous
                and previous.status
                in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES)
            ):
                events.append((span.start, "outage"))
            if span.end != _midnight(end_day, self._source_zone) or (
                following
                and following.status
                in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES)
            ):
                events.append((span.end, "restoration"))
        return events

    def _rebuild(self, *, now: datetime) -> None:
        known_at = {item.identity: item.known_at for item in self._reminders}
        reminders = []
        if not self._emergency and self._group:
            for event, kind in self._events():
                for phase, when in (
                    (
                        "before",
                        event.astimezone(UTC) - timedelta(minutes=_REMINDER_MINUTES),
                    ),
                    ("at", event),
                ):
                    identity = _digest(
                        f"{self._namespace}:{self._group}:{kind}:{event.isoformat()}:{phase}"
                    )
                    reminders.append(
                        _Reminder(
                            identity,
                            when,
                            event,
                            kind,
                            self._group,
                            known_at.get(identity, now),
                        )
                    )
        self._reminders = tuple(sorted(reminders, key=lambda item: item.when))

    def update(self, snapshot: Snapshot, *, now: datetime) -> tuple[Notification, ...]:
        """
        Apply explicit current evidence and replace obsolete future reminders.

        :param snapshot: Address-resolved source evidence.
        :param now: Aware decision time.
        :return: Immediate transition/change/publication notifications.
        """
        today = now.astimezone(self._source_zone).date()
        if (
            self._group == snapshot.group
            and self._updated is not None
            and snapshot.updated_at < self._updated
        ):
            return ()
        current = snapshot.today
        if current is None or current.day != today:
            self.resolve_group(snapshot.group)
            messages = self._update_tomorrow(
                snapshot.tomorrow, today=today, now=now, group_changed=False
            )
            return self._finish_update(messages, now=now)
        messages = []
        if not snapshot.issues:
            if self._warned:
                messages.append(
                    self._notification(
                        "schedule.source_recovered", self._failure_identity
                    )
                )
            self._failure_start = None
            self._warned = False
            self._stale = False
        old_group = self._group
        old_day = self._days.get(today)
        old_signatures = {
            day: _signature(value, now) for day, value in self._days.items()
        }
        if old_group != snapshot.group:
            self._days.clear()
        self._group = snapshot.group
        self._updated = snapshot.updated_at
        self._days = {
            day: value
            for day, value in self._days.items()
            if day >= today
            or (
                day == today - timedelta(days=1)
                and any(
                    0
                    <= (now.astimezone(UTC) - span.end.astimezone(UTC)).total_seconds()
                    <= _EVENT_GRACE_SECONDS
                    for span in value.outages
                )
            )
        }
        self._days[today] = current
        tomorrow = snapshot.tomorrow
        group_changed = self._pending_group_change or (
            old_group is not None and old_group != snapshot.group
        )
        transition: str | None = None
        if current.status is ScheduleStatus.EMERGENCY:
            if not self._emergency or old_group != snapshot.group:
                transition = "schedule.emergency"
            self._emergency = True
        elif self._emergency and current.status in (
            ScheduleStatus.APPLIES,
            ScheduleStatus.NO_OUTAGES,
        ):
            self._emergency = False
            transition = (
                "schedule.resumed"
                if current.status is ScheduleStatus.APPLIES
                else "schedule.no_outages"
            )
        if group_changed:
            messages.append(self._group_summary(current, tomorrow, now, snapshot.group))
        elif transition:
            message = self._notification(
                transition,
                f"{snapshot.group}:{today}:{snapshot.updated_at.isoformat()}",
                group=snapshot.group,
            )
            if transition == "schedule.resumed":
                message = replace(message, days=(current,))
                if (
                    tomorrow is not None
                    and tomorrow.day == today + timedelta(days=1)
                    and tomorrow.status
                    in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES)
                ):
                    published = self._summary(
                        "schedule.tomorrow", tomorrow, now, snapshot.group
                    )
                    message = replace(
                        message,
                        days=(current, tomorrow),
                        values={
                            **message.values,
                            "tomorrow_date": published.values["date"],
                            "tomorrow_revision": published.values["revision"],
                            "tomorrow_status": tomorrow.status.value,
                        },
                    )
            messages.append(message)
        elif (
            old_day is not None
            and old_signatures.get(today) != _signature(current, now)
            and current.status in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES)
        ):
            messages.append(
                self._summary("schedule.changed", current, now, snapshot.group)
            )
        messages.extend(
            self._update_tomorrow(
                tomorrow, today=today, now=now, group_changed=group_changed
            )
        )
        self._pending_group_change = False
        return self._finish_update(messages, now=now)

    def _update_tomorrow(
        self,
        tomorrow: DaySchedule | None,
        *,
        today: date,
        now: datetime,
        group_changed: bool,
    ) -> list[Notification]:
        if tomorrow is None or tomorrow.day != today + timedelta(days=1):
            return []
        previous = self._days.get(tomorrow.day)
        self._days[tomorrow.day] = tomorrow
        if tomorrow.status not in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES):
            return []
        first = tomorrow.day not in self._tomorrow_seen
        self._tomorrow_seen.add(tomorrow.day)
        if group_changed:
            return []
        if first:
            return [
                self._summary("schedule.tomorrow", tomorrow, now, self._group or "")
            ]
        if previous is None or _signature(previous, now) != _signature(tomorrow, now):
            return [self._summary("schedule.changed", tomorrow, now, self._group or "")]
        return []

    def _finish_update(
        self, messages: list[Notification], *, now: datetime
    ) -> tuple[Notification, ...]:
        self._rebuild(now=now)
        due = self._due_messages(now=now)
        combined = []
        for message in messages:
            if message.key in (
                "schedule.changed",
                "schedule.group_changed",
                "schedule.tomorrow",
            ):
                dates = (
                    message.values.get("date"),
                    message.values.get("tomorrow_date"),
                )
                included = tuple(item for item in due if item.values["date"] in dates)
                message = replace(
                    message,
                    covers=tuple(item.identity for item in included),
                    included=included,
                )
            combined.append(message)
        return tuple(combined)

    def _summary(
        self, key: str, day: DaySchedule, now: datetime, group: str
    ) -> Notification:
        intervals = (
            ", ".join(
                f"{span.start:%H:%M}–{span.end:%H:%M}"
                for span in day.outages
                if span.end > now
            )
            or "—"
        )
        message = self._notification(
            key,
            f"{group}:{_signature(day, now)}",
            group=group,
            date=day.day.isoformat(),
            intervals=intervals,
            revision=_digest(f"{group}:{_signature(day, now)}"),
            after=now.isoformat(),
        )
        return replace(message, days=(day,))

    def _group_summary(
        self,
        current: DaySchedule,
        tomorrow: DaySchedule | None,
        now: datetime,
        group: str,
    ) -> Notification:
        today_message = self._summary("schedule.changed", current, now, group)
        tomorrow_date = current.day + timedelta(days=1)
        if tomorrow is not None and tomorrow.day != tomorrow_date:
            tomorrow = None
        tomorrow_message = (
            self._summary("schedule.changed", tomorrow, now, group)
            if tomorrow is not None
            else None
        )
        values = dict(today_message.values)
        values.update(
            today_status=current.status.value,
            tomorrow_date=tomorrow_date.isoformat(),
            tomorrow_status=tomorrow.status.value
            if tomorrow is not None
            else "unknown",
            tomorrow_intervals=tomorrow_message.values["intervals"]
            if tomorrow_message
            else "—",
            tomorrow_revision=tomorrow_message.values["revision"]
            if tomorrow_message
            else "unknown",
        )
        message = self._notification(
            "schedule.group_changed",
            f"{values['revision']}:{values['tomorrow_revision']}",
            **values,
        )
        return replace(message, days=(current,) + ((tomorrow,) if tomorrow else ()))

    def due(self, *, now: datetime) -> tuple[Notification, ...]:
        """
        Consume due reminders while retaining bounded timer-delay tolerance.

        :param now: Aware decision time.
        :return: Newly eligible reminders, never replaying past startup events.
        """
        messages = self._due_messages(now=now)
        self._emitted.update(message.identity for message in messages)
        return messages

    def _due_messages(self, *, now: datetime) -> tuple[Notification, ...]:
        """
        Emit due reminders with bounded tolerance for known event deadlines.

        :param now: Aware decision time.
        :return: Newly eligible reminders with current-session staleness labels.
            At-event reminders tolerate up to five seconds of timer delay only
            when the event was known by its deadline in this process.
        """
        if self._emergency:
            return ()
        messages = []
        for reminder in self._reminders:
            if reminder.identity in self._emitted or reminder.when > now:
                continue
            at_event = reminder.when == reminder.event
            if at_event:
                late_seconds = (
                    now.astimezone(UTC) - reminder.event.astimezone(UTC)
                ).total_seconds()
                if (
                    reminder.known_at.astimezone(UTC) > reminder.event.astimezone(UTC)
                    or not 0 <= late_seconds <= _EVENT_GRACE_SECONDS
                ):
                    continue
            elif now >= reminder.event:
                continue
            messages.append(
                Notification(
                    reminder.identity,
                    "schedule.at"
                    if reminder.when == reminder.event
                    else "schedule.before",
                    {
                        **self._event_context(reminder, now),
                        "group": reminder.group,
                        "date": reminder.event.astimezone(self._source_zone)
                        .date()
                        .isoformat(),
                        "time": reminder.event.astimezone(self._time_zone).strftime(
                            "%H:%M"
                        ),
                        "kind": reminder.kind,
                        "minutes": str(
                            max(
                                0,
                                int(
                                    (
                                        reminder.event.astimezone(UTC)
                                        - now.astimezone(UTC)
                                    ).total_seconds()
                                    // 60
                                ),
                            )
                        ),
                    },
                    self._stale,
                )
            )
        return tuple(messages)

    def _event_context(self, reminder: _Reminder, now: datetime) -> dict[str, str]:
        events = sorted(self._events(), key=lambda item: item[0])
        event = reminder.event
        earlier = [
            stamp for stamp, kind in events if stamp < event and kind != reminder.kind
        ]
        later = [
            stamp for stamp, kind in events if stamp > event and kind != reminder.kind
        ]
        values = {
            "event": event.isoformat(),
            "phase": "at" if reminder.when == event else "before",
            "display_date": event.astimezone(self._time_zone).strftime("%d.%m.%Y")
            if event.astimezone(self._time_zone).date()
            != now.astimezone(self._time_zone).date()
            else "",
        }
        for field, stamp in (
            ("previous", max(earlier) if earlier else None),
            ("end", min(later) if later else None),
        ):
            if stamp is None:
                continue
            start, end = sorted((stamp, event))
            day = start.astimezone(self._source_zone).date()
            last = (
                (end.astimezone(UTC) - timedelta(microseconds=1))
                .astimezone(self._source_zone)
                .date()
            )
            while day <= last:
                known = self._days.get(day)
                if known is None or known.status not in (
                    ScheduleStatus.APPLIES,
                    ScheduleStatus.NO_OUTAGES,
                ):
                    break
                day += timedelta(days=1)
            else:
                values[field] = stamp.isoformat()
        return values

    def next_due(self, *, now: datetime) -> datetime | None:
        """
        Find the next reminder deadline without driving a polling loop.

        :param now: Aware decision time.
        :return: Next future reminder time, if available.
        """
        return min(
            (
                item.when
                for item in self._reminders
                if item.identity not in self._emitted and item.when > now
            ),
            default=None,
        )
