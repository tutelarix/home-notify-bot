from dataclasses import replace
from datetime import UTC, datetime

import pytest

from app.inverter.deye_consumption import Channel, ConsumptionPlanner
from app.inverter.deye_models import Reading, decode_reading

_NOW = datetime(2026, 11, 17, tzinfo=UTC)


def _sample(channel: Channel, watts: int) -> Reading:
    reading = decode_reading(
        dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0),
        observed_at=_NOW,
    )
    if channel == "grid":
        return replace(reading, grid_power_w=watts)
    return replace(reading, battery_power_w=watts)


@pytest.mark.parametrize(
    ("channel", "trigger", "normal"),
    [
        ("grid", 4500, 4200),
        ("battery", 1000, 900),
    ],
)
def test_strict_thresholds_and_cooldown_survive_gaps_and_new_episodes(
    channel: Channel,
    trigger: int,
    normal: int,
) -> None:
    planner = ConsumptionPlanner((123, 456))
    for stamp in (0, 30, 60):
        assert planner.observe(_sample(channel, trigger), elapsed=stamp) == ()
    high = _sample(channel, trigger + 1)
    for stamp in (90, 100, 110):
        assert planner.observe(high, elapsed=stamp) == ()
    (warning,) = planner.observe(high, elapsed=150)
    assert planner.claim_warning(warning, 123, elapsed=150)
    assert not planner.claim_warning(warning, 123, elapsed=150)
    assert warning.channel == channel
    assert planner.observe(_sample(channel, normal + 1), elapsed=180) == ()
    assert not planner.warning_is_current(warning, elapsed=180)
    planner.gap()
    for stamp in (210, 240):
        assert planner.observe(_sample(channel, normal), elapsed=stamp) == ()
    (normalization,) = planner.observe(_sample(channel, normal), elapsed=270)
    assert normalization.normalized_for == (123,)
    for stamp in (300, 330):
        assert planner.observe(high, elapsed=stamp) == ()
    (next_warning,) = planner.observe(high, elapsed=360)
    assert not planner.claim_warning(next_warning, 123, elapsed=360)
    assert planner.claim_warning(next_warning, 456, elapsed=360)

    planner.gap()
    for stamp in (1890, 1920):
        assert planner.observe(high, elapsed=stamp) == ()
    (reminder,) = planner.observe(high, elapsed=1950)
    assert planner.claim_warning(reminder, 123, elapsed=1950)
    assert not planner.claim_warning(reminder, 456, elapsed=1950)


def test_independent_channels_and_queued_warning_expires_after_normalization() -> None:
    planner = ConsumptionPlanner((123,))
    charging = replace(_sample("grid", 4800), battery_power_w=-2500)
    for stamp in (0, 30):
        assert planner.observe(charging, elapsed=stamp) == ()
    (grid,) = planner.observe(charging, elapsed=60)
    assert grid.channel == "grid" and planner.claim_warning(grid, 123, elapsed=60)
    discharge = replace(charging, battery_power_w=1200)
    for stamp in (90, 120):
        assert planner.observe(discharge, elapsed=stamp) == ()
    (battery,) = planner.observe(discharge, elapsed=150)
    assert battery.channel == "battery"
    for stamp in (180, 210, 240):
        assert planner.observe(charging, elapsed=stamp) == ()
    assert not planner.claim_warning(battery, 123, elapsed=240)


def test_reconfirmed_normalization_only_queues_recipients_without_an_attempt() -> None:
    planner = ConsumptionPlanner((123, 456))
    high = _sample("grid", 4600)
    normal = _sample("grid", 4200)
    for stamp in (0, 30):
        assert planner.observe(high, elapsed=stamp) == ()
    (warning,) = planner.observe(high, elapsed=60)
    for recipient in (123, 456):
        assert planner.claim_warning(warning, recipient, elapsed=60)
    for stamp in (90, 120):
        assert planner.observe(normal, elapsed=stamp) == ()
    (normalization,) = planner.observe(normal, elapsed=150)
    assert planner.claim_normalization(normalization, 123, sample_at=150)
    planner.gap()
    planner.normalization_finished(normalization)

    for stamp in (210, 240):
        assert planner.observe(normal, elapsed=stamp) == ()
    (reconfirmed,) = planner.observe(normal, elapsed=270)
    assert reconfirmed.normalized_for == (456,)
    assert planner.observe(normal, elapsed=300) == ()
    assert planner.claim_normalization(reconfirmed, 456, sample_at=300)
    planner.normalization_finished(reconfirmed)
    assert planner.observe(normal, elapsed=330) == ()
