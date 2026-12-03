"""
Decode validated local Deye register evidence without inferring grid presence.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

BATTERY_SOC_REGISTERS = (10047, 10085)
_GRID_VOLTAGE_REGISTER = 150
_LOAD_VOLTAGE_REGISTER = 157
AC_VOLTAGE_REGISTERS = (_GRID_VOLTAGE_REGISTER, _LOAD_VOLTAGE_REGISTER)
_BATTERY_CAPACITY_REGISTER = 204
_BATTERY_SHUTDOWN_REGISTER = 217
BATTERY_ESTIMATE_REGISTERS = (_BATTERY_CAPACITY_REGISTER, _BATTERY_SHUTDOWN_REGISTER)
FAULT_WORD_REGISTERS = (103, 104, 105, 106)

_REGISTER_BITS = 16
_REGISTER_MAX = 65535
_SIGN_BIT = 32768
_REGISTER_MODULUS = 65536
_SOC_MAX_PERCENT = 100
_BATTERY_SOC_SCALE = Decimal("0.1")
_GRID_POWER_REGISTER = 169
_LOAD_POWER_REGISTER = 178
_BATTERY_VOLTAGE_REGISTER = 183
_BATTERY_SOC_REGISTER = 184
_BATTERY_POWER_REGISTER = 190
_BATTERY_CURRENT_REGISTER = 191
_LOAD_FREQUENCY_REGISTER = 192
_GRID_RELAY_REGISTER = 194
_DAILY_CHARGE_REGISTER = 70
_DAILY_DISCHARGE_REGISTER = 71
_DAILY_IMPORT_REGISTER = 76
_GRID_FREQUENCY_REGISTER = 79
_DAILY_LOAD_REGISTER = 84
_BATTERY_VOLTAGE_SCALE = Decimal("0.01")
_BATTERY_CURRENT_SCALE = Decimal("0.01")
_MAX_BATTERY_CAPACITY_AH = 2000
_AC_VOLTAGE_SCALE = Decimal("0.1")
_ENERGY_SCALE = Decimal("0.1")
_FREQUENCY_SCALE = Decimal("0.01")
_MAX_PLAUSIBLE_AC_VOLTAGE_V = 500
_MAX_PLAUSIBLE_AC_FREQUENCY_HZ = 100
_MIN_VISIBLE_GRID_FREQUENCY_HZ = 45
_MAX_VISIBLE_GRID_FREQUENCY_HZ = 55


def _signed_register(value: int) -> int:
    return value - _REGISTER_MODULUS if value >= _SIGN_BIT else value


class DeyeMeasurementError(ValueError):
    """
    Report invalid or missing required data in a Deye register response.
    """


@dataclass(frozen=True, slots=True)
class EnergyCounters:
    """
    Hold inverter daily counters, including energy accumulated before bot startup.
    """

    load_kwh: Decimal
    grid_import_kwh: Decimal
    battery_charge_kwh: Decimal
    battery_discharge_kwh: Decimal


@dataclass(frozen=True, slots=True)
class ACMeasurement:
    """
    Hold AC voltage and frequency with unavailable values represented by None.
    """

    voltage_v: Decimal | None
    frequency_hz: Decimal | None


def _consistent_ac_measurement(
    voltage: Decimal | None, frequency: Decimal | None
) -> ACMeasurement:
    if (
        voltage is not None
        and frequency is not None
        and (voltage == 0) != (frequency == 0)
    ):
        return ACMeasurement(None, None)
    return ACMeasurement(voltage, frequency)


@dataclass(frozen=True, slots=True)
class Reading:
    """
    Retain decoded evidence; relay connection is not verified utility presence.
    """

    observed_at: datetime
    grid_power_w: int
    load_power_w: int
    battery_power_w: int
    battery_voltage_v: Decimal
    battery_soc_percent: int
    grid_relay_connected: bool | None
    energy: EnergyCounters
    grid_frequency_hz: Decimal | None = None
    battery_1_soc_percent: Decimal | None = None
    battery_2_soc_percent: Decimal | None = None
    post_observation_seconds: float = 0.0
    grid_voltage_v: Decimal | None = None
    load_voltage_v: Decimal | None = None
    load_frequency_hz: Decimal | None = None
    battery_current_a: Decimal | None = None
    battery_capacity_ah: int | None = None
    battery_shutdown_percent: int | None = None
    active_fault_codes: tuple[int, ...] | None = None

    @property
    def battery_charging(self) -> bool | None:
        """
        Determine the direction from power and check any nonzero current.

        :return: True for charging, False for discharging, or None if uncertain.
        """
        power = self.battery_power_w
        current = self.battery_current_a
        charging = power < 0
        if power == 0 or (current and (current < 0) != charging):
            return None
        return charging

    @property
    def grid_input(self) -> ACMeasurement:
        """
        Provide the grid input pair with contradictory readings omitted.

        :return: Available grid input AC measurements.
        """
        return _consistent_ac_measurement(self.grid_voltage_v, self.grid_frequency_hz)

    @property
    def load_output(self) -> ACMeasurement:
        """
        Provide the LOAD output pair with contradictory readings omitted.

        :return: Available LOAD output AC measurements.
        """
        return _consistent_ac_measurement(self.load_voltage_v, self.load_frequency_hz)

    @property
    def grid_frequency_visible(self) -> bool | None:
        """
        Interpret the frequency measurement for a nominal 50 Hz grid.

        :return: Whether the inverter sees grid frequency, or None if unknown.
        """
        frequency = self.grid_frequency_hz
        if frequency == 0:
            return False
        if (
            frequency is not None
            and _MIN_VISIBLE_GRID_FREQUENCY_HZ
            <= frequency
            <= _MAX_VISIBLE_GRID_FREQUENCY_HZ
        ):
            return True
        return None


def decode_reading(
    registers: Mapping[int, int],
    *,
    observed_at: datetime,
    post_observation_seconds: float = 0.0,
) -> Reading:
    """
    Decode required and optional holding registers using the exact-model map.

    :param registers: Zero-based register addresses and unsigned 16-bit values.
    :param observed_at: Aware time when the required blocks were received.
    :param post_observation_seconds: Seconds from the required reads to the end of acquisition.
    :return: Immutable decoded measurement evidence.
    :raises DeyeMeasurementError: If required register data is absent or invalid.
    :raises ValueError: If the observation time is not timezone-aware.
    """
    if observed_at.utcoffset() is None:
        raise ValueError("An aware observation time is required.")

    def _unsigned(address: int) -> int | None:
        value = registers.get(address)
        if type(value) is not int or not 0 <= value <= _REGISTER_MAX:
            return None
        return value

    def _raw(address: int) -> int:
        value = _unsigned(address)
        if value is None:
            raise DeyeMeasurementError("Missing or invalid Deye register.")
        return value

    def _signed(address: int) -> int:
        return _signed_register(_raw(address))

    def _scaled_ac(address: int, scale: Decimal, maximum: int) -> Decimal | None:
        value = _unsigned(address)
        if value is None:
            return None
        measurement = value * scale
        return measurement if measurement <= maximum else None

    def _battery_soc(address: int) -> Decimal | None:
        raw = _unsigned(address)
        if raw is None:
            return None
        percent = raw * _BATTERY_SOC_SCALE
        return percent if percent <= _SOC_MAX_PERCENT else None

    def _fault_codes() -> tuple[int, ...] | None:
        codes: list[int] = []
        # The single-phase hybrid profile starts at F01 in the low bit of 103.
        for index, address in enumerate(FAULT_WORD_REGISTERS):
            word = _unsigned(address)
            if word is None:
                return None
            codes.extend(
                index * _REGISTER_BITS + bit + 1
                for bit in range(_REGISTER_BITS)
                if word & (1 << bit)
            )
        return tuple(codes)

    soc = _raw(_BATTERY_SOC_REGISTER)
    relay = _unsigned(_GRID_RELAY_REGISTER)
    current = _unsigned(_BATTERY_CURRENT_REGISTER)
    capacity = _unsigned(_BATTERY_CAPACITY_REGISTER)
    shutdown = _unsigned(_BATTERY_SHUTDOWN_REGISTER)
    battery_1_soc, battery_2_soc = map(_battery_soc, BATTERY_SOC_REGISTERS)
    if soc > _SOC_MAX_PERCENT:
        raise DeyeMeasurementError("Invalid Deye SOC evidence.")
    return Reading(
        observed_at=observed_at,
        grid_power_w=_signed(_GRID_POWER_REGISTER),
        load_power_w=_signed(_LOAD_POWER_REGISTER),
        battery_power_w=_signed(_BATTERY_POWER_REGISTER),
        battery_voltage_v=_raw(_BATTERY_VOLTAGE_REGISTER) * _BATTERY_VOLTAGE_SCALE,
        battery_soc_percent=soc,
        grid_relay_connected=None if relay not in (0, 1) else bool(relay),
        energy=EnergyCounters(
            load_kwh=_raw(_DAILY_LOAD_REGISTER) * _ENERGY_SCALE,
            grid_import_kwh=_raw(_DAILY_IMPORT_REGISTER) * _ENERGY_SCALE,
            battery_charge_kwh=_raw(_DAILY_CHARGE_REGISTER) * _ENERGY_SCALE,
            battery_discharge_kwh=_raw(_DAILY_DISCHARGE_REGISTER) * _ENERGY_SCALE,
        ),
        grid_frequency_hz=_scaled_ac(
            _GRID_FREQUENCY_REGISTER, _FREQUENCY_SCALE, _MAX_PLAUSIBLE_AC_FREQUENCY_HZ
        ),
        battery_1_soc_percent=battery_1_soc,
        battery_2_soc_percent=battery_2_soc,
        post_observation_seconds=post_observation_seconds,
        grid_voltage_v=_scaled_ac(
            _GRID_VOLTAGE_REGISTER, _AC_VOLTAGE_SCALE, _MAX_PLAUSIBLE_AC_VOLTAGE_V
        ),
        load_voltage_v=_scaled_ac(
            _LOAD_VOLTAGE_REGISTER, _AC_VOLTAGE_SCALE, _MAX_PLAUSIBLE_AC_VOLTAGE_V
        ),
        load_frequency_hz=_scaled_ac(
            _LOAD_FREQUENCY_REGISTER, _FREQUENCY_SCALE, _MAX_PLAUSIBLE_AC_FREQUENCY_HZ
        ),
        battery_current_a=(
            _signed_register(current) * _BATTERY_CURRENT_SCALE
            if current is not None
            else None
        ),
        battery_capacity_ah=(
            capacity
            if capacity is not None and 0 < capacity <= _MAX_BATTERY_CAPACITY_AH
            else None
        ),
        battery_shutdown_percent=(
            shutdown if shutdown is not None and shutdown <= _SOC_MAX_PERCENT else None
        ),
        active_fault_codes=_fault_codes(),
    )


class DeyeFailure(StrEnum):
    """
    Identify a read failure without exposing its transport details.
    """

    CONNECTION = "connection"
    TIMEOUT = "timeout"
    RESPONSE = "response"


@dataclass(frozen=True, slots=True)
class InverterSnapshot:
    """
    Expose cached observations independently of acquisition and physical-grid claims.
    """

    reading: Reading | None = None
    checked_at: datetime | None = None
    failed: bool = False
    stale: bool = True
    grid_present: bool | None = None
    failure: DeyeFailure | None = None
    physical_grid_configured: bool = False
    battery_estimate: timedelta | None = None

    @property
    def grid_available(self) -> bool | None:
        """
        Select the grid state supported by the current snapshot.

        :return: Physical grid presence when configured, frequency detection
            otherwise, or None when the selected evidence is unavailable.
        """
        if self.stale or self.failed:
            return None
        if self.physical_grid_configured or self.grid_present is not None:
            return self.grid_present
        return self.reading.grid_frequency_visible if self.reading is not None else None
