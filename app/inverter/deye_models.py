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
_PACK_PERCENT_SCALE = Decimal("0.1")
_PACK_PERCENT_MAX_RAW = int(_SOC_MAX_PERCENT / _PACK_PERCENT_SCALE)
_PACK_TEMPERATURE_OFFSET = 1000
_PACK_TEMPERATURE_SCALE = Decimal("0.1")
# Broad plausibility limits leave room for measurements beyond BMS protection thresholds.
_PACK_MIN_PLAUSIBLE_TEMPERATURE_C = -60
_PACK_MAX_PLAUSIBLE_TEMPERATURE_C = 150
_PACK_MAX_PLAUSIBLE_CELL_VOLTAGE_MV = 5000
_PACK_SOH_REGISTER_OFFSET = 6
_PACK_CELL_MAX_REGISTER_OFFSET = 12
_PACK_CELL_MIN_REGISTER_OFFSET = 13
_PACK_CYCLES_REGISTER_OFFSET = 14
BATTERY_DETAIL_BLOCKS = (
    (10042, _PACK_CYCLES_REGISTER_OFFSET + 1),
    (10080, _PACK_CYCLES_REGISTER_OFFSET + 1),
)
BATTERY_DETAIL_FALLBACK_REGISTERS = {
    block: tuple(
        block[0] + offset
        for offset in (
            0,
            _PACK_SOH_REGISTER_OFFSET,
            _PACK_CYCLES_REGISTER_OFFSET,
            _PACK_CELL_MAX_REGISTER_OFFSET,
            _PACK_CELL_MIN_REGISTER_OFFSET,
        )
    )
    for block in BATTERY_DETAIL_BLOCKS
}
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
class BatteryDetails:
    """
    Hold optional measurements for the on-demand view of one physical pack.
    """

    soc_percent: Decimal | None = None
    soh_percent: Decimal | None = None
    cycle_count: int | None = None
    average_temperature_c: Decimal | None = None
    cell_voltage_spread_mv: int | None = None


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
    battery_1_details: BatteryDetails = BatteryDetails()
    battery_2_details: BatteryDetails = BatteryDetails()
    battery_observed_at: datetime | None = None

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
    battery_registers: Mapping[int, int] | None = None,
    battery_received_at: Mapping[int, datetime] | None = None,
    soc_received_at: Mapping[int, datetime] | None = None,
) -> Reading:
    """
    Decode required and optional holding registers using the exact-model map.

    :param registers: Zero-based register addresses and unsigned 16-bit values.
    :param observed_at: Aware time when the required blocks were received.
    :param post_observation_seconds: Seconds from the required reads to the end of acquisition.
    :param battery_registers: Separate optional pack responses for the same poll.
    :param battery_received_at: Receipt times of pack registers if read separately.
    :param soc_received_at: Receipt times of independent SOC reads if read separately.
    :return: Immutable decoded measurement evidence.
    :raises DeyeMeasurementError: If required register data is absent or invalid.
    :raises ValueError: If the observation time is not timezone-aware.
    """
    if observed_at.utcoffset() is None:
        raise ValueError("An aware observation time is required.")

    pack_fields = registers if battery_registers is None else battery_registers

    def _unsigned(address: int, values: Mapping[int, int] = registers) -> int | None:
        value = values.get(address)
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

    def _pack_percent(raw: int | None) -> Decimal | None:
        return (
            raw * _PACK_PERCENT_SCALE
            if raw is not None and raw <= _PACK_PERCENT_MAX_RAW
            else None
        )

    def _battery_details(
        start: int, soc_address: int, soc: Decimal | None
    ) -> tuple[BatteryDetails, datetime | None]:
        soh_address = start + _PACK_SOH_REGISTER_OFFSET
        cycle_address = start + _PACK_CYCLES_REGISTER_OFFSET
        max_address = start + _PACK_CELL_MAX_REGISTER_OFFSET
        min_address = start + _PACK_CELL_MIN_REGISTER_OFFSET
        raw_temperature = _unsigned(start, pack_fields)
        temperature = (
            None
            if raw_temperature is None
            else (raw_temperature - _PACK_TEMPERATURE_OFFSET) * _PACK_TEMPERATURE_SCALE
        )
        highest = _unsigned(max_address, pack_fields)
        lowest = _unsigned(min_address, pack_fields)
        block_soc = (
            _pack_percent(_unsigned(soc_address, pack_fields))
            if battery_registers is not None
            else None
        )
        details = BatteryDetails(
            # The manual view prefers the later pack read.
            soc_percent=block_soc if block_soc is not None else soc,
            soh_percent=_pack_percent(_unsigned(soh_address, pack_fields)),
            cycle_count=_unsigned(cycle_address, pack_fields),
            average_temperature_c=(
                temperature
                if temperature is not None
                and _PACK_MIN_PLAUSIBLE_TEMPERATURE_C
                <= temperature
                <= _PACK_MAX_PLAUSIBLE_TEMPERATURE_C
                else None
            ),
            cell_voltage_spread_mv=(
                highest - lowest
                if highest is not None
                and lowest is not None
                and 0 < lowest <= highest <= _PACK_MAX_PLAUSIBLE_CELL_VOLTAGE_MV
                else None
            ),
        )
        fields = (
            (details.soh_percent, soh_address, battery_received_at),
            (details.cycle_count, cycle_address, battery_received_at),
            (details.average_temperature_c, start, battery_received_at),
            (details.cell_voltage_spread_mv, max_address, battery_received_at),
            (details.cell_voltage_spread_mv, min_address, battery_received_at),
            (
                details.soc_percent,
                soc_address,
                battery_received_at if block_soc is not None else soc_received_at,
            ),
        )
        stamps = (
            stamps_by_address.get(address)
            if stamps_by_address is not None
            else observed_at
            for value, address, stamps_by_address in fields
            if value is not None
        )
        return details, max(
            (stamp for stamp in stamps if stamp is not None), default=None
        )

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
    battery_1_soc, battery_2_soc = (
        _pack_percent(_unsigned(address)) for address in BATTERY_SOC_REGISTERS
    )
    if soc > _SOC_MAX_PERCENT:
        raise DeyeMeasurementError("Invalid Deye SOC evidence.")
    battery_1, battery_1_time = _battery_details(
        BATTERY_DETAIL_BLOCKS[0][0], BATTERY_SOC_REGISTERS[0], battery_1_soc
    )
    battery_2, battery_2_time = _battery_details(
        BATTERY_DETAIL_BLOCKS[1][0], BATTERY_SOC_REGISTERS[1], battery_2_soc
    )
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
        battery_1_details=battery_1,
        battery_2_details=battery_2,
        battery_observed_at=max(
            (stamp for stamp in (battery_1_time, battery_2_time) if stamp is not None),
            default=None,
        ),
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
