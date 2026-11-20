from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.inverter.deye_models import decode_reading

_NOW = datetime(2026, 11, 17, 10, tzinfo=UTC)


def test_reading_decodes_signed_powers_and_counter_scales() -> None:
    reading = decode_reading(
        {
            169: 2987,
            178: 283,
            183: 5408,
            184: 85,
            190: 62970,
            194: 1,
            10047: 956,
            10085: 965,
            70: 20,
            71: 17,
            76: 124,
            79: 5002,
            84: 115,
        },
        observed_at=_NOW,
    )
    assert reading.observed_at == _NOW
    assert (reading.grid_power_w, reading.load_power_w, reading.battery_power_w) == (
        2987,
        283,
        -2566,
    )
    assert reading.battery_voltage_v == Decimal("54.08")
    assert reading.battery_soc_percent == 85
    assert reading.battery_1_soc_percent == Decimal("95.6")
    assert reading.battery_2_soc_percent == Decimal("96.5")
    assert reading.grid_relay_connected is True
    assert reading.grid_frequency_hz == Decimal("50.02")
    assert reading.grid_frequency_visible is True
    assert reading.energy.battery_charge_kwh == Decimal("2.0")
    assert reading.energy.battery_discharge_kwh == Decimal("1.7")
    assert reading.energy.grid_import_kwh == Decimal("12.4")
    assert reading.energy.load_kwh == Decimal("11.5")


@pytest.mark.parametrize("soc", [0, 100])
def test_reading_accepts_soc_bounds_and_zero_power(soc: int) -> None:
    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    registers[184] = soc
    reading = decode_reading(registers, observed_at=_NOW)
    assert reading.battery_soc_percent == soc
    assert reading.grid_power_w == 0
    assert reading.grid_relay_connected is False
    assert reading.grid_frequency_visible is None


@pytest.mark.parametrize("unavailable", [None, 1001, 65535])
def test_individual_soc_is_independent_and_never_uses_aggregate(
    unavailable: int | None,
) -> None:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
    registers.update({184: 98, 10085: 1000})
    if unavailable is not None:
        registers[10047] = unavailable
    reading = decode_reading(registers, observed_at=_NOW)
    assert reading.battery_soc_percent == 98
    assert reading.battery_1_soc_percent is None
    assert reading.battery_2_soc_percent == Decimal("100.0")


@pytest.mark.parametrize(
    ("frequency", "visible"),
    [(0, False), (4500, True), (5500, True), (4499, None), (5501, None), (65535, None)],
)
def test_frequency_classification_is_independent_of_invalid_relay(
    frequency: int, visible: bool | None
) -> None:
    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    registers[79] = frequency
    registers[194] = 2
    reading = decode_reading(registers, observed_at=_NOW)
    assert reading.grid_frequency_visible is visible
    assert reading.grid_relay_connected is None


@pytest.mark.parametrize(
    "register,value", [(184, 101), (190, -1), (169, 65536), (70, True)]
)
def test_reading_rejects_invalid_register_values(register: int, value: int) -> None:
    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    registers[register] = value
    with pytest.raises(ValueError):
        decode_reading(registers, observed_at=_NOW)


def test_reading_rejects_missing_registers_and_naive_time() -> None:
    with pytest.raises(ValueError):
        decode_reading({}, observed_at=_NOW)
    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    with pytest.raises(ValueError):
        decode_reading(registers, observed_at=_NOW.replace(tzinfo=None))
