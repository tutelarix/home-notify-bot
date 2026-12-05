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
            191: 62936,
            192: 4997,
            194: 1,
            204: 200,
            217: 12,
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
    assert reading.battery_current_a == Decimal("-26.00")
    assert reading.battery_capacity_ah == 200
    assert reading.battery_shutdown_percent == 12
    assert reading.battery_1_soc_percent == Decimal("95.6")
    assert reading.battery_2_soc_percent == Decimal("96.5")
    assert reading.grid_relay_connected is True
    assert reading.grid_frequency_hz == Decimal("50.02")
    assert reading.load_frequency_hz == Decimal("49.97")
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


@pytest.mark.parametrize(
    ("fault_words", "expected"),
    [
        ({103: 0, 104: 0, 105: 0x4000, 106: 0}, (47,)),
        ({103: 0, 104: 0, 105: 0x4200, 106: 0}, (42, 47)),
        ({103: 0x40, 104: 1, 105: 0, 106: 0x8000}, (7, 17, 64)),
        ({103: 0, 104: 0, 105: 0, 106: 0}, ()),
        ({103: 0, 104: 0, 105: 0x4000}, None),
        ({103: 0, 104: 0, 105: -1, 106: 0}, None),
    ],
)
def test_reading_decodes_only_complete_active_fault_words(
    fault_words: dict[int, int], expected: tuple[int, ...] | None
) -> None:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190), 0)
    registers.update({79: 5151, 101: 0x4000, 102: 0x0200, **fault_words})
    reading = decode_reading(registers, observed_at=_NOW)
    assert reading.active_fault_codes == expected


def test_invalid_estimate_registers_do_not_discard_core_readings() -> None:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190), 0)
    registers.update({184: 72, 190: 1000, 191: 65536, 194: 0, 204: 2001, 217: 101})
    reading = decode_reading(registers, observed_at=_NOW)
    assert reading.battery_power_w == 1000
    assert reading.battery_soc_percent == 72
    assert reading.battery_current_a is None
    assert reading.battery_capacity_ah is None
    assert reading.battery_shutdown_percent is None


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
    ("maximum", "minimum", "expected_spread"),
    [
        (3538, 3479, 59),
        (3479, 3479, 0),
        (None, 3479, None),
        (3538, 0, None),
        (3538, 3539, None),
        (65535, 3479, None),
        (36000, 3479, None),
        (65536, 3479, None),
    ],
)
def test_pack_fields_are_independent_of_invalid_or_missing_cell_voltage(
    maximum: int | None, minimum: int, expected_spread: int | None
) -> None:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190), 0)
    registers.update(
        {10047: 0, 10048: 1001, 10055: minimum, 10056: 0, 10092: 3490, 10093: 3366}
    )
    if maximum is not None:
        registers[10054] = maximum
    reading = decode_reading(registers, observed_at=_NOW)
    assert reading.battery_1_soc_percent == Decimal(0)
    assert reading.battery_1_details.soh_percent is None
    assert reading.battery_1_details.cycle_count == 0
    assert reading.battery_1_details.average_temperature_c is None
    assert reading.battery_1_details.cell_voltage_spread_mv == expected_spread
    assert reading.battery_2_details.cell_voltage_spread_mv == 124


@pytest.mark.parametrize(
    ("raw", "expected_temperature"),
    [(65535, None), (0, None), (1000, Decimal(0)), (885, Decimal("-11.5"))],
)
def test_pack_temperature_rejects_invalid_values_independently(
    raw: int, expected_temperature: Decimal | None
) -> None:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190), 0)
    registers.update({10042: raw, 10048: 998, 10054: 3479, 10055: 3479, 10056: 0})

    reading = decode_reading(registers, observed_at=_NOW)

    assert reading.battery_1_details.average_temperature_c == expected_temperature
    assert reading.battery_1_details.soh_percent == Decimal("99.8")
    assert reading.battery_1_details.cell_voltage_spread_mv == 0
    assert reading.battery_1_details.cycle_count == 0


@pytest.mark.parametrize(
    ("frequency", "expected_hz", "visible"),
    [
        (0, Decimal("0.00"), False),
        (4500, Decimal("45.00"), True),
        (5500, Decimal("55.00"), True),
        (4499, Decimal("44.99"), None),
        (5501, Decimal("55.01"), None),
        (60000, None, None),
        (65535, None, None),
    ],
)
def test_frequency_classification_is_independent_of_invalid_relay(
    frequency: int, expected_hz: Decimal | None, visible: bool | None
) -> None:
    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    registers[79] = frequency
    registers[194] = 2
    reading = decode_reading(registers, observed_at=_NOW)
    assert reading.grid_frequency_hz == expected_hz
    assert reading.grid_frequency_visible is visible
    assert reading.grid_relay_connected is None


def test_ac_measurements_omit_conflicting_pairs_without_losing_signal_evidence() -> (
    None
):
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
    registers.update({79: 0, 150: 2396, 157: 2326, 192: 5000})
    reading = decode_reading(registers, observed_at=_NOW)

    assert reading.grid_input.voltage_v is None
    assert reading.grid_input.frequency_hz is None
    assert reading.grid_voltage_v == Decimal("239.6")
    assert reading.grid_frequency_visible is False
    assert reading.load_output.voltage_v == Decimal("232.6")
    assert reading.load_output.frequency_hz == Decimal("50.00")

    registers.update({79: 65535, 150: 2280, 157: 0})
    reading = decode_reading(registers, observed_at=_NOW)

    assert reading.grid_input.voltage_v == Decimal("228.0")
    assert reading.grid_input.frequency_hz is None
    assert reading.load_output.voltage_v is None
    assert reading.load_output.frequency_hz is None


@pytest.mark.parametrize(
    ("register", "field", "raw_limit", "measurement_limit"),
    [
        (79, "grid_frequency_hz", 10000, Decimal("100.00")),
        (150, "grid_voltage_v", 5000, Decimal("500.0")),
        (157, "load_voltage_v", 5000, Decimal("500.0")),
        (192, "load_frequency_hz", 10000, Decimal("100.00")),
    ],
)
def test_ac_register_value_respects_inclusive_measurement_limit(
    register: int, field: str, raw_limit: int, measurement_limit: Decimal
) -> None:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
    for raw, expected in (
        (0, Decimal(0)),
        (raw_limit, measurement_limit),
        (raw_limit + 1, None),
        (65535, None),
    ):
        registers[register] = raw
        reading = decode_reading(registers, observed_at=_NOW)
        assert getattr(reading, field) == expected, raw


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
