from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.inverter.deye_history import GridPeriod
from app.inverter.deye_planner import InverterNotice, InverterPlanner

_NOW = datetime(2026, 11, 17, 10, tzinfo=UTC)


def _at(seconds: int) -> datetime:
    return _NOW + timedelta(seconds=seconds)


def test_baseline_and_transition_require_two_consecutive_observations(
    kyiv_zone: ZoneInfo,
) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone)
    assert planner.reading(_at(0), grid_present=True) == ()
    assert planner.grid_present is None
    assert planner.reading(_at(30), grid_present=True) == ()
    assert planner.grid_present is True
    assert planner.reading(_at(60), grid_present=False) == ()
    assert planner.reading(_at(90), grid_present=True) == ()
    assert planner.reading(_at(120), grid_present=False) == ()
    assert planner.reading(_at(150), grid_present=False) == (
        InverterNotice("grid", False, _at(120)),
    )
    assert planner.grid_present is False
    assert planner.reading(_at(180), grid_present=False) == ()
    assert planner.periods == (
        GridPeriod(_at(0), _at(120), True),
        GridPeriod(_at(120), _at(180), False),
    )


@pytest.mark.parametrize("previous", [True, False])
def test_conflicting_sample_before_failure_does_not_extend_confirmed_period(
    kyiv_zone: ZoneInfo,
    previous: bool,
) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone)
    planner.reading(_at(0), grid_present=previous)
    planner.reading(_at(30), grid_present=previous)
    assert planner.reading(_at(60), grid_present=not previous) == ()
    assert planner.failure(_at(90), elapsed=90) == ()
    assert planner.grid_present is None
    gap_periods = planner.periods
    assert gap_periods == (
        GridPeriod(_at(0), _at(30), previous),
        GridPeriod(_at(30), _at(90), None),
    )
    assert planner.reading(_at(120), grid_present=not previous) == ()
    assert planner.grid_present is None
    assert planner.reading(_at(150), grid_present=not previous) == (
        InverterNotice("grid", not previous),
    )
    assert planner.periods == (
        GridPeriod(_at(0), _at(30), previous),
        GridPeriod(_at(30), _at(120), None),
        GridPeriod(_at(120), _at(150), not previous),
    )


def test_unavailable_threshold_hourly_repeat_and_combined_recovery(
    kyiv_zone: ZoneInfo,
) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone)
    planner.reading(_at(0), grid_present=True)
    planner.reading(_at(30), grid_present=True)
    for elapsed in (60, 179):
        assert planner.failure(_at(elapsed), elapsed=elapsed) == ()
    assert planner.failure(_at(180), elapsed=180) == (InverterNotice("unavailable"),)
    assert planner.failure(_at(3779), elapsed=3779) == ()
    assert planner.failure(_at(3780), elapsed=3780) == (InverterNotice("unavailable"),)
    assert planner.reading(_at(3810), grid_present=False) == ()
    assert planner.reading(_at(3840), grid_present=True) == (
        InverterNotice("recovered"),
    )
    assert planner.reading(_at(3870), grid_present=True) == ()
    assert planner.reading(_at(3900), grid_present=True) == ()

    assert planner.failure(_at(3930), elapsed=3930) == ()
    assert planner.failure(_at(4050), elapsed=4050) == (InverterNotice("unavailable"),)
    assert planner.reading(_at(4080), grid_present=False) == ()
    assert planner.reading(_at(4110), grid_present=False) == (
        InverterNotice("recovered", False),
    )
    assert planner.grid_present is False
    assert planner.reading(_at(4140), grid_present=False) == ()


def test_health_recovers_without_a_verified_grid_signal(kyiv_zone: ZoneInfo) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone)
    assert planner.failure(_at(0), elapsed=0) == ()
    assert planner.reading(_at(30), grid_present=None) == ()
    assert planner.failure(_at(120), elapsed=120) == ()
    assert planner.failure(_at(240), elapsed=240) == (InverterNotice("unavailable"),)
    assert planner.reading(_at(270), grid_present=None) == ()
    assert planner.reading(_at(300), grid_present=None) == (
        InverterNotice("recovered"),
    )
    assert planner.grid_present is None
    assert all(period.present is None for period in planner.periods)


def test_reading_recovers_while_relay_is_unconfirmed(kyiv_zone: ZoneInfo) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone)
    for elapsed in (0, 30):
        assert (
            planner.reading(_at(elapsed), grid_present=None, relay_connected=True) == ()
        )
    assert planner.failure(_at(60), elapsed=60) == ()
    assert planner.due_unavailable(180) == (InverterNotice("unavailable"),)

    assert planner.reading(_at(210), grid_present=None, relay_connected=False) == ()
    assert planner.reading(_at(240), grid_present=None, relay_connected=True) == (
        InverterNotice("recovered"),
    )
    assert planner.reading(_at(270), grid_present=None, relay_connected=False) == ()
    assert planner.reading(_at(300), grid_present=None, relay_connected=False) == (
        InverterNotice("relay", relay_connected=False),
    )

    assert planner.failure(_at(330), elapsed=330) == ()
    assert planner.due_unavailable(449) == ()
    assert planner.due_unavailable(450) == (InverterNotice("unavailable"),)
