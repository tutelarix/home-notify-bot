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
        self._summary_days: dict[date, DaySchedule] = {}
        self._day_versions: dict[tuple[str, date], datetime] = {}
        self._emergency_forecast_versions: dict[tuple[str, date], datetime] = {}
        self._state_versions: dict[str, datetime] = {}
        self._midnight_missing_days: dict[date, dict[date, datetime]] = {}
        self._unconfirmed_schedule_days: dict[date, datetime | None] = {}
        self._reminders: tuple[_Reminder, ...] = ()
        self._emitted: set[str] = set()
        self._stale = False
        self._failure_start: float | None = None
        self._failure_identity = ""
        self._warned = False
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
            self._summary_days.clear()
            self._midnight_missing_days.clear()
            self._unconfirmed_schedule_days.clear()
            self._reminders = ()

    def failed(self, *, now: datetime, elapsed: float) -> None:
        """
        Start or continue a source failure without discarding valid dated data.

        :param now: Aware wall time identifying this failure episode.
        :param elapsed: Monotonic clock reading in seconds.
        """
        self._unconfirmed_schedule_days.setdefault(
            now.astimezone(self._source_zone).date(), None
        )
        self._mark_stale(now=now, elapsed=elapsed)

    def _mark_stale(self, *, now: datetime, elapsed: float) -> None:
        self._stale = True
        if self._failure_start is None:
            self._failure_start = elapsed
            self._failure_identity = now.isoformat()

    def _record_schedule_check(
        self, day: date, version: datetime, confirmed: bool
    ) -> None:
        unconfirmed_at = self._unconfirmed_schedule_days.get(day)
        if unconfirmed_at is not None and version < unconfirmed_at:
            return
        if confirmed:
            self._unconfirmed_schedule_days.pop(day, None)
        else:
            self._unconfirmed_schedule_days[day] = version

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

    def _is_unconfirmed_midnight(self, event: datetime) -> bool:
        day = event.astimezone(self._source_zone).date()
        return day in self._midnight_missing_days and event == _midnight(
            day, self._source_zone
        )

    def _rebuild(self, *, now: datetime) -> None:
        known_at = {item.identity: item.known_at for item in self._reminders}
        reminders = []
        if not self._emergency and self._group:
            for event, kind in self._events():
                unconfirmed = self._is_unconfirmed_midnight(event)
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
                    if unconfirmed and identity not in known_at:
                        continue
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

    def _forecast_version(self, key: tuple[str, date], fallback: datetime) -> datetime:
        return max(
            self._day_versions.get(key, fallback),
            self._emergency_forecast_versions.get(key, fallback),
        )

    def _accept_snapshot(
        self, snapshot: Snapshot, today: date, *, include_yesterday: bool
    ) -> tuple[Snapshot, set[date]]:
        yesterday = today - timedelta(days=1)
        self._day_versions = {
            key: version
            for key, version in self._day_versions.items()
            if key[1] >= yesterday
        }
        self._emergency_forecast_versions = {
            key: version
            for key, version in self._emergency_forecast_versions.items()
            if key[1] >= today
        }
        version = snapshot.updated_at.astimezone(UTC)
        # Only dated schedules can carry evidence across an older rollover response.
        ignored_dates = (
            {
                day
                for day in (yesterday, today)
                if version < self._day_versions.get((snapshot.group, day), version)
            }
            if include_yesterday
            else set()
        )
        current_dates = (today, yesterday) if include_yesterday else (today,)
        issues = list(snapshot.issues)
        accepted: list[DaySchedule | None] = []
        for name, day, valid_dates in (
            ("today", snapshot.today, current_dates),
            # A request started yesterday can supply a dated fallback for today.
            ("tomorrow", snapshot.tomorrow, (today, today + timedelta(days=1))),
        ):
            if day is not None and day.day in valid_dates and name not in issues:
                key = snapshot.group, day.day
                current_emergency = (
                    day.day == today and day.status is ScheduleStatus.EMERGENCY
                )
                dated_version = (
                    self._forecast_version(key, version)
                    if name == "tomorrow"
                    else self._day_versions.get(key, version)
                )
                if current_emergency:
                    # Only a current observation can change the emergency state.
                    # Its freshness is checked against the group's state below.
                    if name == "today":
                        accepted.append(day)
                        continue
                elif version >= dated_version:
                    accepted.append(day)
                    continue
                elif name == "today" and day.day == today:
                    issues.append("regressing_today")
            accepted.append(None)
            if name not in issues:
                issues.append(name)
        current, tomorrow = accepted
        if current is not None and current.day == today:
            # A new calendar date does not reset the group's current-state version.
            if version < self._state_versions.get(snapshot.group, version):
                issues.append("regressing_state")
                if current.status is ScheduleStatus.EMERGENCY:
                    current = None
            else:
                self._state_versions[snapshot.group] = version
        for day in (current, tomorrow):
            if day is not None:
                key = snapshot.group, day.day
                # Emergency forecasts order later forecasts for that date only.
                versions = (
                    self._emergency_forecast_versions
                    if day.day > today and day.status is ScheduleStatus.EMERGENCY
                    else self._day_versions
                )
                versions[key] = max(version, versions.get(key, version))
        return (
            replace(snapshot, today=current, tomorrow=tomorrow, issues=tuple(issues)),
            ignored_dates,
        )

    def _reconcile_midnight(
        self, snapshot: Snapshot, today: date, ignored_dates: set[date]
    ) -> None:
        yesterday = today - timedelta(days=1)
        left, right = snapshot.today, snapshot.tomorrow
        if left is not None and left.day == yesterday:
            self._days[yesterday] = left
        missing = self._midnight_missing_days.get(today, {})
        version = snapshot.updated_at.astimezone(UTC)
        for day, schedule in ((yesterday, left), (today, right)):
            if day in ignored_dates or version < missing.get(day, version):
                continue
            if (
                schedule is not None
                and schedule.day == day
                and schedule.status
                in (ScheduleStatus.APPLIES, ScheduleStatus.NO_OUTAGES)
            ):
                missing.pop(day, None)
                if day == yesterday:
                    self._record_schedule_check(day, version, confirmed=True)
            else:
                missing[day] = version
        if missing:
            self._midnight_missing_days[today] = missing
        else:
            self._midnight_missing_days.pop(today, None)

    def update(self, snapshot: Snapshot, *, now: datetime) -> tuple[Notification, ...]:
        """
        Apply explicit current evidence and replace obsolete future reminders.

        :param snapshot: Address-resolved source evidence.
        :param now: Aware decision time.
        :return: Immediate transition/change/publication notifications.
        """
        _, messages = self.reconcile(snapshot, now=now)
        return messages

    def reconcile(
        self, snapshot: Snapshot, *, now: datetime, elapsed: float | None = None
    ) -> tuple[Snapshot, tuple[Notification, ...]]:
        """
        Apply the snapshot and return the evidence accepted for each date.

        :param snapshot: Address-resolved source evidence.
        :param now: Aware decision time.
        :param elapsed: Optional monotonic clock time to track partial failures.
        :return: Accepted evidence and immediate notifications.
        """
        today = now.astimezone(self._source_zone).date()
        yesterday = today - timedelta(days=1)
        # A rollover response may already use the new day's slot labels.
        has_new_day_slots = (
            snapshot.today is not None and snapshot.today.day == today
        ) or (
            snapshot.tomorrow is not None
            and snapshot.tomorrow.day == today + timedelta(days=1)
        )
        uses_previous_day = (
            snapshot.retrieved_at.astimezone(self._source_zone).date() == yesterday
            and not has_new_day_slots
        )
        snapshot, ignored_dates = self._accept_snapshot(
            snapshot, today, include_yesterday=uses_previous_day
        )
        version = snapshot.updated_at.astimezone(UTC)
        current = snapshot.today
        current_valid = current is not None and current.day == today
        if elapsed is not None and (snapshot.issues or not current_valid):
            self._mark_stale(now=now, elapsed=elapsed)
        self._days = {
            day: value for day, value in self._days.items() if day >= yesterday
        }
        self._summary_days = {
            day: value for day, value in self._summary_days.items() if day >= today
        }
        self._midnight_missing_days = {
            day: missing
            for day, missing in self._midnight_missing_days.items()
            if day >= yesterday
        }
        self._unconfirmed_schedule_days = {
            day: version
            for day, version in self._unconfirmed_schedule_days.items()
            if day >= yesterday
        }
        if (
            current is None
            or current.day != today
            or "regressing_state" in snapshot.issues
        ):
            self.resolve_group(snapshot.group)
            if (
                not uses_previous_day
                and not current_valid
                and version >= self._day_versions.get((snapshot.group, today), version)
            ):
                self._record_schedule_check(today, version, confirmed=False)
            tomorrow = snapshot.tomorrow
            dated_today = current if current_valid else tomorrow
            if dated_today is not None and dated_today.day == today:
                # Update dated reminders without confirming the current state.
                self._days[today] = dated_today
            if uses_previous_day:
                self._reconcile_midnight(snapshot, today, ignored_dates)
            messages = self._update_tomorrow(
                tomorrow, today=today, now=now, group_changed=False
            )
            if not current_valid:
                snapshot = replace(snapshot, today=None)
            return snapshot, self._finish_update(messages, now=now)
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
        old_day = self._summary_days.get(today)
        if old_group != snapshot.group:
            self._days.clear()
            self._summary_days.clear()
            self._midnight_missing_days.clear()
            self._unconfirmed_schedule_days.clear()
        self._group = snapshot.group
        if version >= self._day_versions[snapshot.group, today]:
            self._days[today] = current
            self._summary_days[today] = current
            applicable = current.status in (
                ScheduleStatus.APPLIES,
                ScheduleStatus.NO_OUTAGES,
            )
            self._record_schedule_check(today, version, confirmed=applicable)
            missing = self._midnight_missing_days.get(today)
            if (
                missing is not None
                and version >= missing.get(today, version)
                and applicable
            ):
                missing.pop(today, None)
                if not missing:
                    del self._midnight_missing_days[today]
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
            and _signature(old_day, now) != _signature(current, now)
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
        return snapshot, self._finish_update(messages, now=now)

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
        previous = self._summary_days.get(tomorrow.day)
        self._days[tomorrow.day] = tomorrow
        self._summary_days[tomorrow.day] = tomorrow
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
            if (
                reminder.identity in self._emitted
                or reminder.when > now
                or self._is_unconfirmed_midnight(reminder.event)
            ):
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
        uncertain_midnights = self._midnight_missing_days.keys() | {
            day + timedelta(days=1) for day in self._unconfirmed_schedule_days
        }
        for field, stamp in (
            ("previous", max(earlier) if earlier else None),
            ("end", min(later) if later else None),
        ):
            if stamp is None:
                continue
            start, end = sorted((stamp.astimezone(UTC), event.astimezone(UTC)))
            # The paired transitions must have confirmed coverage across midnight.
            if any(
                start <= _midnight(day, self._source_zone).astimezone(UTC) <= end
                for day in uncertain_midnights
            ):
                continue
            day = start.astimezone(self._source_zone).date()
            last = (
                (end - timedelta(microseconds=1)).astimezone(self._source_zone).date()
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
                if item.identity not in self._emitted
                and item.when > now
                and not self._is_unconfirmed_midnight(item.event)
            ),
            default=None,
        )
