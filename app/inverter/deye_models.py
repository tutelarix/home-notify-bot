"""
Decode validated local Deye register evidence without inferring grid presence.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

_REGISTER_MAX = 65535
_SIGN_BIT = 32768
_REGISTER_MODULUS = 65536
_SOC_MAX_PERCENT = 100
_GRID_POWER_REGISTER = 169
_LOAD_POWER_REGISTER = 178
_BATTERY_VOLTAGE_REGISTER = 183
_BATTERY_SOC_REGISTER = 184
_BATTERY_POWER_REGISTER = 190
_GRID_RELAY_REGISTER = 194
_DAILY_CHARGE_REGISTER = 70
_DAILY_DISCHARGE_REGISTER = 71
_DAILY_IMPORT_REGISTER = 76
_DAILY_LOAD_REGISTER = 84
_VOLTAGE_SCALE = Decimal("0.01")
_ENERGY_SCALE = Decimal("0.1")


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
    grid_relay_connected: bool
    energy: EnergyCounters


def decode_reading(registers: Mapping[int, int], *, observed_at: datetime) -> Reading:
    """
    Decode the required holding registers using the exact-model register map.

    :param registers: Zero-based register addresses and unsigned 16-bit values.
    :param observed_at: Aware time when both blocks were successfully received.
    :return: Immutable decoded measurement evidence.
    :raises ValueError: If required evidence is absent, invalid or undated.
    """
    if observed_at.utcoffset() is None:
        raise ValueError("An aware observation time is required.")

    def _raw(address: int) -> int:
        value = registers.get(address)
        if type(value) is not int or not 0 <= value <= _REGISTER_MAX:
            raise ValueError("Missing or invalid Deye register.")
        return value

    def _signed(address: int) -> int:
        value = _raw(address)
        return value - _REGISTER_MODULUS if value >= _SIGN_BIT else value

    soc = _raw(_BATTERY_SOC_REGISTER)
    relay = _raw(_GRID_RELAY_REGISTER)
    if soc > _SOC_MAX_PERCENT or relay not in (0, 1):
        raise ValueError("Invalid Deye SOC or relay evidence.")
    return Reading(
        observed_at=observed_at,
        grid_power_w=_signed(_GRID_POWER_REGISTER),
        load_power_w=_signed(_LOAD_POWER_REGISTER),
        battery_power_w=_signed(_BATTERY_POWER_REGISTER),
        battery_voltage_v=_raw(_BATTERY_VOLTAGE_REGISTER) * _VOLTAGE_SCALE,
        battery_soc_percent=soc,
        grid_relay_connected=bool(relay),
        energy=EnergyCounters(
            load_kwh=_raw(_DAILY_LOAD_REGISTER) * _ENERGY_SCALE,
            grid_import_kwh=_raw(_DAILY_IMPORT_REGISTER) * _ENERGY_SCALE,
            battery_charge_kwh=_raw(_DAILY_CHARGE_REGISTER) * _ENERGY_SCALE,
            battery_discharge_kwh=_raw(_DAILY_DISCHARGE_REGISTER) * _ENERGY_SCALE,
        ),
    )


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
