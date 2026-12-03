"""
Detect completion of a confirmed battery charging cycle.
"""

from dataclasses import dataclass

from app.inverter.deye_models import Reading

_ACTIVE_CHARGE_WATTS = 200
_ACTIVE_CHARGE_SAMPLES = 2
_LOW_CHARGE_WATTS = 100
_LOW_CHARGE_SAMPLES = 3
_LOW_CHARGE_SECONDS = 60


@dataclass(frozen=True, slots=True)
class ChargeCompleteNotice:
    """
    Retain the observation that confirmed the end of a charge cycle.
    """

    reading: Reading


class BatteryChargePlanner:
    """
    Track charging within one uninterrupted sequence of Deye observations.
    """

    def __init__(self) -> None:
        """
        Start without evidence of active charging.
        """
        self._active_samples = 0
        self._completed = False
        self._low_started_at: float | None = None
        self._low_samples = 0

    def gap(self) -> None:
        """
        Discard the cycle after a failed or missed observation.
        """
        self._active_samples = 0
        self._low_started_at = None
        self._low_samples = 0

    def allows_charge_estimate(self, reading: Reading) -> bool:
        """
        Check if the current charging cycle supports a time estimate.

        :param reading: The latest observation after cycle confirmation.
        :return: Whether charging has enough evidence and has not completed.
        """
        charge_watts = -reading.battery_power_w
        return not self._completed and (
            self._active_samples >= _ACTIVE_CHARGE_SAMPLES
            or charge_watts >= _LOW_CHARGE_WATTS
        )

    def observe(
        self, reading: Reading, *, elapsed: float
    ) -> ChargeCompleteNotice | None:
        """
        Record the next sample in the current sequence.

        :param reading: Successful Deye observation following any reported gaps.
        :param elapsed: Monotonic time when the required measurements arrived.
        :return: The event and supporting measurement when the cycle completes.
        """
        charge_watts = -reading.battery_power_w
        if reading.grid_relay_connected is not True or charge_watts < 0:
            self.gap()
            if reading.battery_charging is False:
                self._completed = False
            return None

        if self._active_samples < _ACTIVE_CHARGE_SAMPLES:
            if charge_watts > _ACTIVE_CHARGE_WATTS:
                self._active_samples += 1
                if self._active_samples == _ACTIVE_CHARGE_SAMPLES:
                    self._completed = False
            else:
                self._active_samples = 0
            return None

        if charge_watts >= _LOW_CHARGE_WATTS:
            self._low_started_at = None
            self._low_samples = 0
            return None

        if self._low_started_at is None:
            self._low_started_at = elapsed
        self._low_samples += 1
        low_seconds = elapsed - self._low_started_at
        if self._low_samples < _LOW_CHARGE_SAMPLES or low_seconds < _LOW_CHARGE_SECONDS:
            return None

        self.gap()
        self._completed = True
        return ChargeCompleteNotice(reading)
