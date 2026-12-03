"""
Estimate battery time from recent current measurements and the configured SOC limits.
"""

from collections import deque
from datetime import timedelta
from decimal import Decimal

from app.inverter.deye_models import Reading

_CURRENT_SAMPLES = 3
_FULL_CHARGE_PERCENT = 100
_SECONDS_PER_HOUR = 3600
_MINIMUM_ESTIMATE = timedelta(minutes=1)


class BatteryEstimatePlanner:
    """
    Track valid current readings for the latest observed direction.
    """

    def __init__(self) -> None:
        self._charging: bool | None = None
        self._currents: deque[Decimal] = deque(maxlen=_CURRENT_SAMPLES)

    def gap(self) -> None:
        """
        Drop the averaging window after an interruption.
        """
        self._charging = None
        self._currents.clear()

    def observe(self, reading: Reading, *, allow_charge: bool) -> timedelta | None:
        """
        Update the current window and estimate the time at the observed rate.

        :param reading: Latest fresh measurement from the battery bank.
        :param allow_charge: Whether the cycle detector permits a charging estimate.
        :return: Estimated time to full charge or the shutdown SOC, when supported.
        """
        charging = reading.battery_charging
        if charging is None:
            return None
        if self._charging is not charging:
            self._currents.clear()
            self._charging = charging

        current = reading.battery_current_a
        if not current:
            return None
        self._currents.append(abs(current))

        capacity = reading.battery_capacity_ah
        soc = reading.battery_soc_percent
        if charging:
            if not allow_charge:
                return None
            remaining_percent = _FULL_CHARGE_PERCENT - soc
        else:
            shutdown = reading.battery_shutdown_percent
            if shutdown is None:
                return None
            remaining_percent = soc - shutdown
        if capacity is None or remaining_percent <= 0:
            return None

        # Divide by the mean current without rounding it before the estimate.
        seconds = Decimal(
            capacity * remaining_percent * len(self._currents) * _SECONDS_PER_HOUR
        ) / (_FULL_CHARGE_PERCENT * sum(self._currents))
        estimate = timedelta(seconds=int(seconds))
        return estimate if estimate >= _MINIMUM_ESTIMATE else None
