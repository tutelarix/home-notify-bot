"""
Decide source health and confirm independent Deye signals.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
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

    Each state reflects the evidence at confirmation. A missing timestamp on a
    changed state means the transition time is unknown.
    """

    kind: Literal["unavailable", "recovered", "grid", "relay"]
    grid_available: bool | None = None
    relay_connected: bool | None = None
    grid_changed: bool = False
    relay_changed: bool = False
    grid_observed_at: datetime | None = None
    relay_observed_at: datetime | None = None
    confirmed_at: datetime | None = None
    previous_grid_period: GridPeriod | None = None
    active_fault_codes: tuple[int, ...] | None = None

    @property
    def has_transition(self) -> bool:
        """
        Identify a source notice that also carries a state change.

        :return: Whether at least one transition was confirmed this cycle.
        """
        return self.grid_changed or self.relay_changed


class _SignalConfirmation:
    """
    Confirm a boolean signal with consecutive observations.
    """

    def __init__(self) -> None:
        self._candidate: tuple[bool, datetime] | None = None
        self._confirmed: bool | None = None
        self._last_confirmed: bool | None = None

    @property
    def supported_state(self) -> bool | None:
        """
        Return the confirmed state when the latest sample agrees with it.

        :return: The supported signal state, or None if unknown or disputed.
        """
        return self._confirmed if self._candidate is None else None

    def observe(
        self, at: datetime, value: bool | None
    ) -> tuple[bool, datetime | None] | None:
        """
        Record a sample or interrupt the current confirmation.

        :param at: Observation time.
        :param value: Sampled state or None when unavailable.
        :return: Confirmed transition and its known time, if one occurred.
        """
        if value is None or self._confirmed is value:
            self._candidate = None
            self._confirmed = value
            return None
        if self._candidate is None or self._candidate[0] is not value:
            self._candidate = (value, at)
            return None

        _, first = self._candidate
        changed = self._last_confirmed is not None and self._last_confirmed is not value
        observed_at = first if self._confirmed is not None else None
        self._confirmed = self._last_confirmed = value
        self._candidate = None
        return (value, observed_at) if changed else None


@dataclass(frozen=True, slots=True)
class _GridTransition:
    observed_at: datetime | None
    previous_period: GridPeriod | None


class InverterPlanner:
    """
    Confirm the selected external-grid signal and the independent relay state.
    """

    def __init__(
        self, *, time_zone: ZoneInfo, physical_grid_configured: bool = False
    ) -> None:
        """
        Initialize confirmation and history for a monitoring run.

        :param time_zone: Zone used to determine retained coverage dates.
        :param physical_grid_configured: Whether a physical grid source is
            configured, including when it has yet to return a valid sample.
        """
        self._history = GridHistory(time_zone=time_zone)
        self._physical_grid_configured = physical_grid_configured
        self._last_supported_sample: datetime | None = None
        self._candidate: tuple[bool, datetime] | None = None
        self._last_confirmed: bool | None = None
        self._grid_state: bool | None = None
        self._grid_period_start: datetime | None = None
        self._relay = _SignalConfirmation()
        self._previous_fault_codes: tuple[int, ...] | None = None
        self._failure_since: float | None = None
        self._last_alert: float | None = None
        self._successes = 0

    @property
    def grid_present(self) -> bool | None:
        """
        Report confirmed grid evidence during the current observation run.

        :return: Confirmed physical grid presence, or None if unknown or disputed.
        """
        return self.confirmed_grid_available if self._physical_grid_configured else None

    @property
    def confirmed_grid_available(self) -> bool | None:
        """
        Return the grid state supported by the source used for Deye notices.

        :return: Confirmed availability or None during a gap or disagreement.
        """
        return self._grid_state if self._candidate is None else None

    @property
    def grid_disputed(self) -> bool:
        """
        Identify a sample that disagrees with the established grid state.

        :return: Whether a differing sample is waiting for confirmation.
        """
        return self._grid_state is not None and self._candidate is not None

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
        self._relay.observe(at, None)
        self._previous_fault_codes = None

    def _grid_gap(self, at: datetime) -> None:
        first_candidate = self._candidate[1] if self._candidate else None
        self._history.mark(self._last_supported_sample or first_candidate or at, None)
        self._history.mark(at, None)
        self._last_supported_sample = None
        self._candidate = None
        self._grid_state = None
        self._grid_period_start = None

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
        return self.due_unavailable(elapsed, at=at)

    def first_unavailable_deadline(self) -> float | None:
        """
        Find when the current interruption first warrants an unavailable notice.

        :return: Monotonic deadline, or None when readings are available.
        """
        if self._failure_since is None:
            return None
        return self._failure_since + _UNAVAILABLE_AFTER_SECONDS

    def unavailable_deadline(self) -> float | None:
        """
        Find the next deadline for the current run of failed reads.

        :return: Monotonic deadline, or None when there is no ongoing failure.
        """
        deadline = self.first_unavailable_deadline()
        if deadline is None:
            return None
        if self._last_alert is not None:
            deadline = max(deadline, self._last_alert + _UNAVAILABLE_REPEAT_SECONDS)
        return deadline

    def due_unavailable(
        self, elapsed: float, *, at: datetime
    ) -> tuple[InverterNotice, ...]:
        """
        Emit one unavailable notice when its deadline is reached.

        :param elapsed: Current monotonic time.
        :param at: Aware time of the alert decision.
        :return: An unavailable alert or reminder when due.
        """
        deadline = self.unavailable_deadline()
        if deadline is None or elapsed < deadline:
            return ()
        self._last_alert = elapsed
        return (InverterNotice("unavailable", confirmed_at=at),)

    def reading(
        self,
        at: datetime,
        *,
        grid_present: bool | None,
        relay_connected: bool | None = None,
        frequency_visible: bool | None = None,
        active_fault_codes: tuple[int, ...] | None = None,
    ) -> tuple[InverterNotice, ...]:
        """
        Record one valid read and decide which source or state events to announce.

        :param at: Aware observation time.
        :param grid_present: Verified physical presence only, or None if unavailable.
        :param relay_connected: Observed inverter relay connection, if available.
        :param frequency_visible: Whether the inverter sees grid frequency, if known.
        :param active_fault_codes: Codes in this sample, or None if unavailable.
        :return: Transition notices or one combined recovery notice.
        """
        self._failure_since = None
        self._successes = min(self._successes + 1, _RECOVERY_SAMPLES)
        # A confirmed transition uses this reading and the immediately preceding one.
        first_fault_codes = self._previous_fault_codes
        self._previous_fault_codes = active_fault_codes
        if grid_present is not None and not self._physical_grid_configured:
            # A caller introducing physical evidence starts a new grid baseline.
            self._grid_gap(at)
            self._last_confirmed = None
            self._physical_grid_configured = True
        selected_grid = (
            grid_present if self._physical_grid_configured else frequency_visible
        )
        observed_at = at.astimezone(UTC)
        grid_event = self._observe_grid(observed_at, selected_grid)
        relay_event = self._relay.observe(observed_at, relay_connected)
        recovering = (
            self._last_alert is not None and self._successes >= _RECOVERY_SAMPLES
        )
        if recovering:
            self._last_alert = None
        if relay_event is None and grid_event is None:
            return (InverterNotice("recovered", confirmed_at=at),) if recovering else ()
        grid_state = self.confirmed_grid_available
        relay_state = self._relay.supported_state
        disconnected = (
            grid_state is False
            if grid_event is not None
            else relay_state is False and grid_state is True
        )
        faults = None
        if disconnected and (
            first_fault_codes is not None or active_fault_codes is not None
        ):
            codes = set(first_fault_codes or ()).union(active_fault_codes or ())
            faults = tuple(sorted(codes))
        return (
            InverterNotice(
                kind=(
                    "recovered"
                    if recovering
                    else "grid"
                    if grid_event is not None
                    else "relay"
                ),
                grid_available=grid_state,
                relay_connected=relay_state,
                grid_changed=grid_event is not None,
                relay_changed=relay_event is not None,
                grid_observed_at=grid_event.observed_at if grid_event else None,
                relay_observed_at=relay_event[1] if relay_event is not None else None,
                confirmed_at=at if recovering else None,
                previous_grid_period=grid_event.previous_period if grid_event else None,
                active_fault_codes=faults,
            ),
        )

    def _observe_grid(
        self, at: datetime, present: bool | None
    ) -> _GridTransition | None:
        if present is None:
            self._grid_gap(at)
            return None

        if self._grid_state is present:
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
        previous_state = self._grid_state
        start = self._grid_period_start
        previous_period = (
            GridPeriod(start, first, previous_state)
            if previous_state is not None and start is not None and start < first
            else None
        )
        self._last_confirmed = self._grid_state = present
        self._grid_period_start = first
        self._last_supported_sample = at
        self._candidate = None
        self._history.mark(first, present)
        self._history.mark(at, present)
        if changed:
            return _GridTransition(
                first if previous_state is not None else None, previous_period
            )
        return None
