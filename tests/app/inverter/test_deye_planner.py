from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.inverter.deye_history import GridPeriod
from app.inverter.deye_planner import InverterNotice, InverterPlanner

_NOW = datetime(2026, 11, 17, 10, tzinfo=UTC)


def _at(seconds: int) -> datetime:
    return _NOW + timedelta(seconds=seconds)


def test_default_grid_notice_and_history_share_the_confirmed_frequency(
    kyiv_zone: ZoneInfo,
) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone)
    for seconds in (0, 30):
        assert (
            planner.reading(_at(seconds), grid_present=None, frequency_visible=False)
            == ()
        )
    baseline = (GridPeriod(_at(0), _at(30), False),)
    assert tuple(planner.periods) == baseline

    assert planner.reading(_at(60), grid_present=None, frequency_visible=True) == ()
    assert tuple(planner.periods) == baseline
    (notice,) = planner.reading(_at(90), grid_present=None, frequency_visible=True)
    assert notice.grid_observed_at == _at(60)
    assert notice.previous_grid_period == GridPeriod(_at(0), _at(60), False)
    assert planner.periods == (
        notice.previous_grid_period,
        GridPeriod(_at(60), _at(90), True),
    )


def test_transition_retains_interval_start_older_than_daily_history(
    kyiv_zone: ZoneInfo,
) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone)
    # The planner receives successful observations throughout a three-day outage.
    for seconds in range(0, 3 * 24 * 3600, 30):
        assert (
            planner.reading(_at(seconds), grid_present=None, frequency_visible=False)
            == ()
        )
    assert planner.periods[0].start > _NOW
    returned = _NOW + timedelta(days=3)
    assert planner.reading(returned, grid_present=None, frequency_visible=True) == ()
    (notice,) = planner.reading(
        returned + timedelta(seconds=30), grid_present=None, frequency_visible=True
    )
    assert notice.previous_grid_period == GridPeriod(_NOW, returned, False)
    assert planner.periods[0].start > _NOW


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
        InverterNotice(
            "grid",
            grid_available=False,
            grid_changed=True,
            grid_observed_at=_at(120),
            previous_grid_period=GridPeriod(_at(0), _at(120), True),
        ),
    )
    assert planner.grid_present is False
    assert planner.reading(_at(180), grid_present=False) == ()
    assert planner.periods == (
        GridPeriod(_at(0), _at(120), True),
        GridPeriod(_at(120), _at(180), False),
    )


def test_disconnection_normalizes_codes_when_first_fault_read_is_unavailable(
    kyiv_zone: ZoneInfo,
) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone)
    for seconds in (0, 30):
        assert planner.reading(_at(seconds), grid_present=True) == ()
    assert planner.reading(_at(60), grid_present=False) == ()

    (notice,) = planner.reading(
        _at(90), grid_present=False, active_fault_codes=(47, 42, 47)
    )

    assert notice.active_fault_codes == (42, 47)


@pytest.mark.parametrize("frequency_visible", [None, False, True])
def test_faults_are_omitted_for_relay_disconnection_without_continuous_grid(
    kyiv_zone: ZoneInfo, frequency_visible: bool | None
) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone)
    for seconds in (0, 30):
        assert (
            planner.reading(
                _at(seconds),
                grid_present=None,
                relay_connected=True,
                frequency_visible=False,
            )
            == ()
        )
    assert (
        planner.reading(
            _at(60),
            grid_present=None,
            relay_connected=False,
            frequency_visible=frequency_visible,
        )
        == ()
    )
    (notice,) = planner.reading(
        _at(90),
        grid_present=None,
        relay_connected=False,
        frequency_visible=frequency_visible,
        active_fault_codes=(47,),
    )
    assert notice.relay_changed
    assert notice.grid_changed is (frequency_visible is True)
    assert notice.active_fault_codes is None


@pytest.mark.parametrize("disputed", [False, None])
def test_physical_grid_source_does_not_switch_to_frequency_when_unconfirmed(
    kyiv_zone: ZoneInfo, disputed: bool | None
) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone, physical_grid_configured=True)
    for seconds, physical, frequency in (
        (0, True, True),
        (30, True, True),
        (60, True, False),
        (90, disputed, False),
        (120, True, False),
        (150, True, False),
        (180, False, False),
    ):
        assert (
            planner.reading(
                _at(seconds), grid_present=physical, frequency_visible=frequency
            )
            == ()
        )
    assert planner.reading(_at(210), grid_present=False, frequency_visible=False) == (
        InverterNotice(
            "grid",
            grid_available=False,
            grid_changed=True,
            grid_observed_at=_at(180),
            previous_grid_period=GridPeriod(
                _at(0 if disputed is False else 120), _at(180), True
            ),
        ),
    )


@pytest.mark.parametrize("previous", [True, False])
@pytest.mark.parametrize("physical", [True, False])
def test_conflicting_sample_before_failure_does_not_extend_confirmed_period(
    kyiv_zone: ZoneInfo,
    previous: bool,
    physical: bool,
) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone, physical_grid_configured=physical)

    def observe(seconds: int, value: bool) -> tuple[InverterNotice, ...]:
        return planner.reading(
            _at(seconds),
            grid_present=value if physical else None,
            frequency_visible=value,
        )

    observe(0, previous)
    observe(30, previous)
    assert observe(60, not previous) == ()
    assert planner.failure(_at(90), elapsed=90) == ()
    assert planner.grid_present is None
    gap_periods = planner.periods
    assert gap_periods == (
        GridPeriod(_at(0), _at(30), previous),
        GridPeriod(_at(30), _at(90), None),
    )
    assert observe(120, not previous) == ()
    assert planner.grid_present is None
    assert observe(150, not previous) == (
        InverterNotice("grid", grid_available=not previous, grid_changed=True),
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
    assert planner.failure(_at(180), elapsed=180) == (
        InverterNotice("unavailable", confirmed_at=_at(180)),
    )
    assert planner.failure(_at(3779), elapsed=3779) == ()
    assert planner.failure(_at(3780), elapsed=3780) == (
        InverterNotice("unavailable", confirmed_at=_at(3780)),
    )
    assert planner.reading(_at(3810), grid_present=False) == ()
    assert planner.reading(_at(3840), grid_present=True) == (
        InverterNotice("recovered", confirmed_at=_at(3840)),
    )
    assert planner.reading(_at(3870), grid_present=True) == ()
    assert planner.reading(_at(3900), grid_present=True) == ()

    assert planner.failure(_at(3930), elapsed=3930) == ()
    assert planner.failure(_at(4050), elapsed=4050) == (
        InverterNotice("unavailable", confirmed_at=_at(4050)),
    )
    assert planner.reading(_at(4080), grid_present=False) == ()
    assert planner.reading(_at(4110), grid_present=False) == (
        InverterNotice(
            "recovered", grid_available=False, grid_changed=True, confirmed_at=_at(4110)
        ),
    )
    assert planner.grid_present is False
    assert planner.reading(_at(4140), grid_present=False) == ()


def test_health_recovers_without_a_verified_grid_signal(kyiv_zone: ZoneInfo) -> None:
    planner = InverterPlanner(time_zone=kyiv_zone)
    assert planner.failure(_at(0), elapsed=0) == ()
    assert planner.reading(_at(30), grid_present=None) == ()
    assert planner.failure(_at(120), elapsed=120) == ()
    assert planner.failure(_at(240), elapsed=240) == (
        InverterNotice("unavailable", confirmed_at=_at(240)),
    )
    assert planner.reading(_at(270), grid_present=None) == ()
    assert planner.reading(_at(300), grid_present=None) == (
        InverterNotice("recovered", confirmed_at=_at(300)),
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
    assert planner.due_unavailable(180, at=_at(180)) == (
        InverterNotice("unavailable", confirmed_at=_at(180)),
    )

    assert planner.reading(_at(210), grid_present=None, relay_connected=False) == ()
    assert planner.reading(_at(240), grid_present=None, relay_connected=True) == (
        InverterNotice("recovered", confirmed_at=_at(240)),
    )
    assert planner.reading(_at(270), grid_present=None, relay_connected=False) == ()
    assert planner.reading(_at(300), grid_present=None, relay_connected=False) == (
        InverterNotice("relay", relay_connected=False, relay_changed=True),
    )

    assert planner.failure(_at(330), elapsed=330) == ()
    assert planner.due_unavailable(449, at=_at(449)) == ()
    assert planner.due_unavailable(450, at=_at(450)) == (
        InverterNotice("unavailable", confirmed_at=_at(450)),
    )
