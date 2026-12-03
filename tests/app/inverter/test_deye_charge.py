from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.inverter.deye_charge import BatteryChargePlanner
from app.inverter.deye_models import Reading, decode_reading

_NOW = datetime(2026, 11, 19, 15, tzinfo=UTC)


def _reading(seconds: int, power: int, *, relay: int = 1, soc: int = 956) -> Reading:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184), 0)
    registers.update({190: power % 65536, 194: relay, 10047: soc, 10085: 965})
    return decode_reading(registers, observed_at=_NOW + timedelta(seconds=seconds))


def test_completion_uses_final_measurement_and_one_notification_per_cycle() -> None:
    planner = BatteryChargePlanner()
    powers = (-201, -1740, -99, -99, -99, -10, -30, -220, -300, -20, 0, 0)
    completions = []
    for index, power in enumerate(powers):
        reading = _reading(index * 30, power, soc=957 if index == 5 else 956)
        if notice := planner.observe(reading, elapsed=index * 30):
            completions.append((index, notice.reading))

    assert completions == [(4, _reading(120, -99)), (11, _reading(330, 0))]
    first = completions[0][1]
    assert first.battery_1_soc_percent == Decimal("95.6")
    assert first.battery_2_soc_percent == Decimal("96.5")


def test_exactly_200_watts_breaks_active_charge_confirmation() -> None:
    planner = BatteryChargePlanner()
    for index, power in enumerate((-201, -200, -201, -20, -20, -20)):
        seconds = index * 30
        assert planner.observe(_reading(seconds, power), elapsed=seconds) is None


@pytest.mark.parametrize("charge_watts", [100, 101])
def test_at_least_100_watts_restarts_only_the_low_power_timer(
    charge_watts: int,
) -> None:
    planner = BatteryChargePlanner()
    for index, power in enumerate((-201, -201, -99, -99, -charge_watts, -99, -99)):
        seconds = index * 30
        assert planner.observe(_reading(seconds, power), elapsed=seconds) is None
    assert planner.observe(_reading(210, -99), elapsed=210) is not None


@pytest.mark.parametrize("low_times", [(60, 90, 119, 120), (60, 120, 150)])
def test_completion_requires_both_full_duration_and_three_readings(
    low_times: tuple[int, ...],
) -> None:
    planner = BatteryChargePlanner()
    assert planner.observe(_reading(0, -201), elapsed=0) is None
    assert planner.observe(_reading(30, -201), elapsed=30) is None
    for seconds in low_times[:-1]:
        assert planner.observe(_reading(seconds, -99), elapsed=seconds) is None
    last = low_times[-1]
    assert planner.observe(_reading(last, -99), elapsed=last) is not None


@pytest.mark.parametrize("power, relay", [(20, 1), (-20, 0), (-20, 2)])
def test_discharge_or_loss_of_relay_evidence_resets_cycle(
    power: int, relay: int
) -> None:
    planner = BatteryChargePlanner()
    for index, watts in enumerate((-300, -300, -20)):
        seconds = index * 30
        assert planner.observe(_reading(seconds, watts), elapsed=seconds) is None
    assert planner.observe(_reading(90, power, relay=relay), elapsed=90) is None
    for index, watts in enumerate((-20, -20, -20, -300, -300, -20, -20), start=4):
        seconds = index * 30
        assert planner.observe(_reading(seconds, watts), elapsed=seconds) is None
    assert planner.observe(_reading(330, -20), elapsed=330) is not None


def test_low_charge_after_grid_return_does_not_complete_an_unobserved_cycle() -> None:
    planner = BatteryChargePlanner()
    assert planner.observe(_reading(0, 470, relay=0), elapsed=0) is None
    for seconds in range(30, 2431, 30):
        assert planner.observe(_reading(seconds, -10, soc=960), elapsed=seconds) is None
    assert planner.observe(_reading(2460, 470, relay=0), elapsed=2460) is None
    for index, power in enumerate((-1740, -1740, -20, -30), start=83):
        seconds = index * 30
        assert planner.observe(_reading(seconds, power), elapsed=seconds) is None
    assert planner.observe(_reading(2610, -20), elapsed=2610) is not None


def test_charge_estimate_resumes_after_a_new_confirmed_cycle() -> None:
    planner = BatteryChargePlanner()

    def observe(seconds: int, watts: int) -> bool:
        reading = _reading(seconds, -watts)
        planner.observe(reading, elapsed=seconds)
        return planner.allows_charge_estimate(reading)

    assert not observe(0, 99)
    assert observe(30, 100)
    assert observe(60, 210)
    assert observe(90, 210)
    assert observe(120, 20)
    assert observe(150, 20)
    assert not observe(180, 20)
    planner.gap()
    assert not observe(240, 120)
    assert not observe(270, 210)
    assert observe(300, 210)


def test_discharge_releases_completion_for_the_estimate_only() -> None:
    planner = BatteryChargePlanner()
    for index, watts in enumerate((-300, -300, -20, -20, -20)):
        seconds = index * 30
        completion = planner.observe(_reading(seconds, watts), elapsed=seconds)
        assert (completion is not None) == (index == 4)

    assert not planner.allows_charge_estimate(_reading(150, -150))
    assert planner.observe(_reading(150, 500, relay=0), elapsed=150) is None
    resumed = _reading(180, -150)
    assert planner.observe(resumed, elapsed=180) is None
    assert planner.allows_charge_estimate(resumed)
    for seconds in (210, 240, 270):
        residual = _reading(seconds, -20)
        assert planner.observe(residual, elapsed=seconds) is None
        assert not planner.allows_charge_estimate(residual)
