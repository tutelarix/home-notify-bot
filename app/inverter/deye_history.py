"""
Keep bounded, in-memory coverage of confirmed grid observations and gaps.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.inverter.deye_models import Reading


@dataclass(frozen=True, slots=True)
class GridPeriod:
    """
    Describe a UTC span of observed grid state, with None for unknown coverage.
    """

    start: datetime
    end: datetime
    present: bool | None


class GridHistory:
    """
    Retain coverage from this run for the latest two local calendar dates.
    """

    def __init__(self, *, time_zone: ZoneInfo) -> None:
        """
        Initialize an empty history for the configured calendar.

        :param time_zone: Zone used to determine retained calendar dates.
        """
        self._time_zone = time_zone
        self._periods: list[GridPeriod] = []
        self._last: datetime | None = None
        self._present: bool | None = None

    @property
    def periods(self) -> tuple[GridPeriod, ...]:
        """
        Return closed coverage spans through the last processed observation.

        :return: Immutable, time-ordered UTC spans.
        """
        return tuple(self._periods)

    def mark(self, at: datetime, present: bool | None) -> None:
        """
        Close coverage at a validated boundary and set the state from there onward.

        :param at: Aware timestamp of the observation or gap boundary.
        :param present: Confirmed grid state, or None for unknown coverage.
        """
        stamp = at.astimezone(UTC)
        cutoff_day = stamp.astimezone(self._time_zone).date() - timedelta(days=1)
        cutoff = datetime.combine(cutoff_day, time(), self._time_zone).astimezone(UTC)
        if self._last is not None:
            if stamp < self._last:
                # Discard coverage that overlaps the corrected timeline.
                self._periods = [
                    GridPeriod(period.start, min(period.end, stamp), period.present)
                    for period in self._periods
                    if period.start < stamp
                ]
                self._last, self._present = stamp, present
                return
            start = max(self._last, cutoff)
            if start < stamp:
                if (
                    self._periods
                    and self._periods[-1].end == start
                    and self._periods[-1].present is self._present
                ):
                    start = self._periods.pop().start
                self._periods.append(GridPeriod(start, stamp, self._present))
        self._last, self._present = stamp, present
        self._periods = [
            GridPeriod(max(period.start, cutoff), period.end, period.present)
            for period in self._periods
            if period.end > cutoff
        ]


_SNAPSHOT_TIME = time(23, 59)


def _snapshot_deadline(day: date, time_zone: ZoneInfo) -> datetime:
    local = datetime.combine(day, _SNAPSHOT_TIME, time_zone)
    # When the last hour repeats, the snapshot belongs to its second occurrence.
    return max(local.astimezone(UTC), local.replace(fold=1).astimezone(UTC))


@dataclass(frozen=True, slots=True)
class DailyStatistics:
    """
    Keep daily energy and observed grid coverage separate.
    """

    day: date
    reading: Reading | None
    incomplete: bool
    periods: tuple[GridPeriod, ...]

    @property
    def grid_durations(self) -> tuple[timedelta, timedelta] | None:
        """
        Sum confirmed elapsed coverage for the selected local day.

        :return: Available and unavailable durations, or None without coverage.
        """
        available = unavailable = timedelta()
        for period in self.periods:
            if period.present is True:
                available += period.end - period.start
            elif period.present is False:
                unavailable += period.end - period.start
        return (available, unavailable) if available or unavailable else None


class DailyHistory:
    """
    Retain inverter counters and snapshot attempts from the current run only.
    """

    def __init__(self, *, time_zone: ZoneInfo) -> None:
        """
        Initialize daily counters and snapshot attempts for the current run.

        :param time_zone: Zone used for calendar dates and the snapshot deadline.
        """
        self._time_zone = time_zone
        self._latest: dict[date, Reading] = {}
        self._snapshots: dict[date, Reading | None] = {}

    def observe_clock(self, now: datetime) -> None:
        """
        Drop snapshot attempts outside retained dates or ahead of the corrected clock.

        :param now: Aware current time.
        """
        stamp = now.astimezone(UTC)
        day = stamp.astimezone(self._time_zone).date()
        cutoff = day - timedelta(days=1)
        self._snapshots = {
            key: reading
            for key, reading in self._snapshots.items()
            if key >= cutoff and _snapshot_deadline(key, self._time_zone) <= stamp
        }

    def seconds_until_snapshot(self, now: datetime) -> float | None:
        """
        Find the next snapshot deadline on the current local date.

        :param now: Aware current time.
        :return: Seconds until the read, or None if today's cycle was attempted.
        """
        stamp = now.astimezone(UTC)
        day = stamp.astimezone(self._time_zone).date()
        if day in self._snapshots:
            return None
        return max(
            0.0, (_snapshot_deadline(day, self._time_zone) - stamp).total_seconds()
        )

    def begin_check(self, now: datetime) -> bool:
        """
        Reserve a single daily snapshot attempt when today's deadline is due.

        :param now: Aware read start time.
        :return: Whether this check is the chosen daily snapshot.
        """
        self.observe_clock(now)
        day = now.astimezone(self._time_zone).date()
        cutoff = day - timedelta(days=1)
        ceiling = day + timedelta(days=1)
        self._latest = {
            key: value
            for key, value in self._latest.items()
            if cutoff <= key <= ceiling
        }
        if self.seconds_until_snapshot(now) != 0:
            return False
        self._snapshots[day] = None
        return True

    def record(self, reading: Reading, *, started_at: datetime, final: bool) -> bool:
        """
        Store validated same-date inverter counters from a completed read.

        :param reading: Successful Deye observation.
        :param started_at: Aware start time of its read cycle.
        :param final: Whether the cycle was reserved for the daily snapshot.
        :return: Whether the reading belongs to the date when its cycle began.
        """
        day = started_at.astimezone(self._time_zone).date()
        if reading.observed_at.astimezone(self._time_zone).date() != day:
            return False
        # Serial reads arrive in acquisition order even after a clock correction.
        self._latest[day] = reading
        if final and reading.observed_at.astimezone(UTC) >= _snapshot_deadline(
            day, self._time_zone
        ):
            self._snapshots[day] = reading
        return True

    def statistics(
        self, now: datetime, *, yesterday: bool, periods: tuple[GridPeriod, ...]
    ) -> DailyStatistics:
        """
        Select a local day and clip observed periods to its boundaries.

        :param now: Aware request time.
        :param yesterday: Select the previous local calendar date.
        :param periods: Current-run observed grid periods and gaps.
        :return: Available counters and independent grid coverage.
        """
        local_now = now.astimezone(self._time_zone)
        day = local_now.date() - timedelta(days=int(yesterday))
        start = datetime.combine(day, time(), self._time_zone).astimezone(UTC)
        end = min(
            datetime.combine(
                day + timedelta(days=1), time(), self._time_zone
            ).astimezone(UTC),
            now.astimezone(UTC),
        )
        final = self._snapshots.get(day)
        if final is not None and final.observed_at.astimezone(UTC) > end:
            final = None
        reading = final or self._latest.get(day)
        if reading is not None and reading.observed_at.astimezone(UTC) > end:
            reading = None
        return DailyStatistics(
            day,
            reading,
            incomplete=final is None and (yesterday or day in self._snapshots),
            periods=tuple(
                GridPeriod(
                    max(start, period.start), min(end, period.end), period.present
                )
                for period in periods
                if max(start, period.start) < min(end, period.end)
            ),
        )
