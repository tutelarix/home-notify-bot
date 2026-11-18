"""
Decide source health, relay transitions, and physical grid events.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from app.inverter.deye_history import GridHistory, GridPeriod

_UNAVAILABLE_AFTER_SECONDS = 120
_UNAVAILABLE_REPEAT_SECONDS = 3600
_RECOVERY_SAMPLES = 2


@dataclass(frozen=True, slots=True)
class InverterNotice:
    """
    Describe one event without assuming anything about Telegram delivery.

    A missing observed_at on a transition means its time is unknown.
    """

    kind: Literal["unavailable", "recovered", "grid", "relay"]
    grid_present: bool | None = None
    observed_at: datetime | None = None
    relay_connected: bool | None = None


class InverterPlanner:
    """
    Confirm relay connection and physical grid evidence independently.
    """

    def __init__(self, *, time_zone: ZoneInfo) -> None:
        """
        Initialize confirmation and history for a monitoring run.

        :param time_zone: Zone used to determine retained coverage dates.
        """
        self._history = GridHistory(time_zone=time_zone)
        self._last_supported_sample: datetime | None = None
        self._candidate: tuple[bool, datetime] | None = None
        self._last_confirmed: bool | None = None
        self._grid_present: bool | None = None
        self._after_gap = False
        self._relay_candidate: tuple[bool, datetime] | None = None
        self._relay_connected: bool | None = None
        self._last_relay_connection: bool | None = None
        self._failure_since: float | None = None
        self._last_alert: float | None = None
        self._successes = 0

    @property
    def grid_present(self) -> bool | None:
        """
        Report confirmed grid evidence during the current observation run.

        :return: Confirmed physical grid presence, or None if unknown.
        """
        return self._grid_present

    @property
    def periods(self) -> tuple[GridPeriod, ...]:
        """
        Return current-run grid evidence for later reporting.

        :return: Immutable observed periods and unknown gaps.
        """
        return self._history.periods

    def gap(self, at: datetime) -> None:
        """
        End continuity when an observation is missing or overdue.

        :param at: Aware check time.
        """
        self._successes = 0
        self._grid_gap(at)
        self._relay_candidate = None
        self._relay_connected = None

    def _grid_gap(self, at: datetime) -> None:
        first_candidate = self._candidate[1] if self._candidate else None
        self._history.mark(self._last_supported_sample or first_candidate or at, None)
        self._history.mark(at, None)
        self._last_supported_sample = None
        self._candidate = None
        self._grid_present = None
        self._after_gap = True

    def failure(self, at: datetime, *, elapsed: float) -> tuple[InverterNotice, ...]:
        """
        Record a failed read and decide whether a source alert is due.

        :param at: Aware time of the failed check.
        :param elapsed: Monotonic time used for deadlines.
        :return: An unavailable alert or reminder when due.
        """
        self.gap(at)
        if self._failure_since is None:
            self._failure_since = elapsed
        return self.due_unavailable(elapsed)

    def unavailable_deadline(self) -> float | None:
        """
        Find the next deadline for the current run of failed reads.

        :return: Monotonic deadline, or None when there is no ongoing failure.
        """
        if self._failure_since is None:
            return None
        deadline = self._failure_since + _UNAVAILABLE_AFTER_SECONDS
        if self._last_alert is not None:
            deadline = max(deadline, self._last_alert + _UNAVAILABLE_REPEAT_SECONDS)
        return deadline

    def due_unavailable(self, elapsed: float) -> tuple[InverterNotice, ...]:
        """
        Emit one unavailable notice when its deadline is reached.

        :param elapsed: Current monotonic time.
        :return: An unavailable alert or reminder when due.
        """
        deadline = self.unavailable_deadline()
        if deadline is None or elapsed < deadline:
            return ()
        self._last_alert = elapsed
        return (InverterNotice("unavailable"),)

    def reading(
        self,
        at: datetime,
        *,
        grid_present: bool | None,
        relay_connected: bool | None = None,
    ) -> tuple[InverterNotice, ...]:
        """
        Record one valid read and decide which source or state events to announce.

        :param at: Aware observation time.
        :param grid_present: Verified physical presence only, or None if unavailable.
        :param relay_connected: Observed inverter relay connection, if available.
        :return: Transition notices or one combined recovery notice.
        """
        self._failure_since = None
        self._successes = min(self._successes + 1, _RECOVERY_SAMPLES)
        grid_event = self._observe_grid(at, grid_present)
        relay_event = self._observe_relay(at, relay_connected)
        if self._last_alert is not None and self._successes >= _RECOVERY_SAMPLES:
            self._last_alert = None
            return (
                InverterNotice(
                    "recovered",
                    grid_present=grid_event.grid_present if grid_event else None,
                    relay_connected=relay_event.relay_connected
                    if relay_event
                    else None,
                ),
            )
        return tuple(event for event in (grid_event, relay_event) if event is not None)

    def _observe_relay(
        self, at: datetime, connected: bool | None
    ) -> InverterNotice | None:
        if connected is None or self._relay_connected is connected:
            self._relay_candidate = None
            self._relay_connected = connected
            return None
        if self._relay_candidate is None or self._relay_candidate[0] is not connected:
            self._relay_candidate = (connected, at)
            return None
        _, first = self._relay_candidate
        changed = (
            self._last_relay_connection is not None
            and self._last_relay_connection is not connected
        )
        observed_at = first if self._relay_connected is not None else None
        self._relay_connected = self._last_relay_connection = connected
        self._relay_candidate = None
        return (
            InverterNotice("relay", observed_at=observed_at, relay_connected=connected)
            if changed
            else None
        )

    def _observe_grid(
        self, at: datetime, present: bool | None
    ) -> InverterNotice | None:
        if present is None:
            self._grid_gap(at)
            return None

        if self._grid_present is present:
            self._candidate = None
            self._last_supported_sample = at
            self._history.mark(at, present)
            return None
        if self._candidate is None or self._candidate[0] is not present:
            self._candidate = (present, at)
            return None

        _, first = self._candidate
        changed = (
            self._last_confirmed is not None and self._last_confirmed is not present
        )
        event_at = None if self._after_gap else first
        self._last_confirmed = self._grid_present = present
        self._last_supported_sample = at
        self._candidate = None
        self._after_gap = False
        self._history.mark(first, present)
        self._history.mark(at, present)
        return InverterNotice("grid", present, event_at) if changed else None
