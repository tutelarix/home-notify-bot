from datetime import UTC, datetime, timedelta

import pytest

from app.inverter.deye_estimate import BatteryEstimatePlanner
from app.inverter.deye_models import Reading, decode_reading

_NOW = datetime(2026, 12, 3, 8, tzinfo=UTC)


def _reading(
    current: int | None,
    *,
    watts: int = 1000,
    soc: int = 72,
    shutdown: int | None = 12,
    capacity: int | None = 200,
) -> Reading:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183), 0)
    registers.update({184: soc, 190: watts % 65536, 194: 0})
    if current is not None:
        registers[191] = current % 65536
    if shutdown is not None:
        registers[217] = shutdown
    if capacity is not None:
        registers[204] = capacity
    return decode_reading(registers, observed_at=_NOW)


def test_discharge_estimate_uses_up_to_three_valid_currents() -> None:
    planner = BatteryEstimatePlanner()
    assert planner.observe(_reading(2000), allow_charge=False) == timedelta(hours=6)
    for invalid in (None, 0, -2000):
        assert planner.observe(_reading(invalid), allow_charge=False) is None
    assert planner.observe(_reading(3000), allow_charge=False) == timedelta(
        hours=4, minutes=48
    )
    assert planner.observe(_reading(1000), allow_charge=False) == timedelta(hours=6)
    assert planner.observe(_reading(4000), allow_charge=False) == timedelta(
        hours=4, minutes=30
    )


def test_charge_estimate_and_reversal_use_a_fresh_current_window() -> None:
    planner = BatteryEstimatePlanner()
    for current in (1000, 2000, 3000):
        assert planner.observe(_reading(current), allow_charge=False) is not None

    charging = _reading(-3000, watts=-1500, soc=70, shutdown=None)
    assert planner.observe(charging, allow_charge=True) == timedelta(hours=2)
    assert planner.observe(
        _reading(-1000, watts=-500, soc=70), allow_charge=True
    ) == timedelta(hours=3)
    planner.gap()
    assert planner.observe(charging, allow_charge=True) == timedelta(hours=2)
    assert planner.observe(charging, allow_charge=False) is None
    assert (
        planner.observe(_reading(-3000, watts=-1500, soc=100), allow_charge=True)
        is None
    )


@pytest.mark.parametrize(
    "unconfirmed_direction",
    [_reading(0, watts=0), _reading(1000, watts=-500)],
    ids=["idle", "conflicting"],
)
def test_unconfirmed_direction_keeps_the_window_without_adding_a_sample(
    unconfirmed_direction: Reading,
) -> None:
    planner = BatteryEstimatePlanner()
    assert planner.observe(_reading(1000), allow_charge=False) == timedelta(hours=12)
    assert planner.observe(unconfirmed_direction, allow_charge=False) is None
    assert planner.observe(_reading(3000), allow_charge=False) == timedelta(hours=6)


@pytest.mark.parametrize("current", [None, 0], ids=["missing", "zero"])
def test_power_reversal_clears_the_window_without_a_usable_current(
    current: int | None,
) -> None:
    planner = BatteryEstimatePlanner()
    assert planner.observe(_reading(2000), allow_charge=False) == timedelta(hours=6)
    assert planner.observe(_reading(current, watts=-150), allow_charge=True) is None
    assert planner.observe(_reading(1000), allow_charge=False) == timedelta(hours=12)


@pytest.mark.parametrize(
    "reading",
    [
        _reading(2000, capacity=None),
        _reading(2000, shutdown=None),
        _reading(2000, soc=12),
        _reading(2000, soc=11),
        _reading(2000, soc=13, capacity=1),
        _reading(2000, watts=0),
    ],
)
def test_estimate_is_hidden_without_supported_inputs_or_a_full_minute(
    reading: Reading,
) -> None:
    assert BatteryEstimatePlanner().observe(reading, allow_charge=True) is None
