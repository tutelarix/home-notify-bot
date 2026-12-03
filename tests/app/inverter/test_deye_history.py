from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.inverter.deye_history import DailyHistory, GridHistory, GridPeriod
from app.inverter.deye_models import Reading, decode_reading


def test_history_retains_only_latest_two_kyiv_dates(kyiv_zone: ZoneInfo) -> None:
    history = GridHistory(time_zone=kyiv_zone)
    first = datetime(2026, 11, 15, 12, tzinfo=kyiv_zone)
    final = first + timedelta(days=2)
    cutoff = (first + timedelta(days=1)).replace(hour=0).astimezone(UTC)
    history.mark(first, None)
    history.mark(final, True)
    assert history.periods == (GridPeriod(cutoff, final.astimezone(UTC), None),)


def _reading(at: datetime, raw_load: int) -> Reading:
    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    registers[84] = raw_load
    return decode_reading(registers, observed_at=at)


def test_final_snapshot_is_pinned_and_late_reply_cannot_replace_yesterday(
    kyiv_zone: ZoneInfo,
) -> None:
    deadline = datetime(2026, 11, 17, 23, 59, tzinfo=kyiv_zone)
    first = deadline - timedelta(seconds=15)
    midnight = deadline + timedelta(minutes=1)
    history = DailyHistory(time_zone=kyiv_zone)
    assert history.seconds_until_snapshot(first) == 15
    assert not history.begin_check(first)
    assert history.record(_reading(first, 100), started_at=first, final=False)
    assert history.begin_check(deadline)
    assert history.seconds_until_snapshot(deadline) is None
    assert not history.begin_check(deadline + timedelta(seconds=30))
    assert history.record(_reading(deadline, 110), started_at=deadline, final=True)
    later = deadline + timedelta(seconds=30)
    assert history.record(_reading(later, 112), started_at=later, final=False)
    assert not history.record(
        _reading(midnight, 0), started_at=midnight - timedelta(seconds=1), final=False
    )
    assert not history.begin_check(midnight)
    assert history.record(_reading(midnight, 0), started_at=midnight, final=False)
    yesterday = history.statistics(midnight, yesterday=True, periods=())
    assert yesterday.reading == _reading(deadline, 110)
    assert not yesterday.incomplete
    assert history.statistics(
        midnight, yesterday=False, periods=()
    ).reading == _reading(midnight, 0)
    assert (
        DailyHistory(time_zone=kyiv_zone)
        .statistics(midnight, yesterday=True, periods=())
        .reading
        is None
    )


def test_failed_or_missed_snapshot_has_same_date_fallback_and_no_catch_up(
    kyiv_zone: ZoneInfo,
) -> None:
    deadline = datetime(2026, 11, 17, 23, 59, tzinfo=kyiv_zone)
    before = deadline - timedelta(minutes=3)
    next_day = deadline + timedelta(hours=2)
    for attempted in (False, True):
        history = DailyHistory(time_zone=kyiv_zone)
        assert not history.begin_check(before)
        assert history.record(_reading(before, 100), started_at=before, final=False)
        if attempted:
            assert history.begin_check(deadline)
        assert not history.begin_check(next_day)
        assert history.seconds_until_snapshot(next_day) != 0
        selected = history.statistics(next_day, yesterday=True, periods=())
        assert selected.incomplete and selected.reading == _reading(before, 100)


def test_daily_snapshot_waits_for_second_2359_on_fall_back() -> None:
    time_zone = ZoneInfo("Africa/Cairo")
    first = datetime(2026, 10, 29, 20, 59, tzinfo=UTC)
    second = first + timedelta(hours=1)
    midnight = second + timedelta(minutes=1)
    history = DailyHistory(time_zone=time_zone)

    assert first.astimezone(time_zone).strftime("%H:%M") == "23:59"
    assert second.astimezone(time_zone).strftime("%H:%M") == "23:59"
    assert history.seconds_until_snapshot(first) == 3600
    assert not history.begin_check(first)
    assert history.record(_reading(first, 100), started_at=first, final=False)
    assert history.begin_check(second)
    assert history.record(_reading(second, 120), started_at=second, final=True)
    assert not history.begin_check(second + timedelta(seconds=30))

    stats = history.statistics(midnight, yesterday=True, periods=())
    assert stats.day == second.astimezone(time_zone).date()
    assert stats.reading == _reading(second, 120)
    assert not stats.incomplete


def test_successful_read_after_clock_rollback_replaces_future_counters(
    kyiv_zone: ZoneInfo,
) -> None:
    before = datetime(2026, 11, 17, 14, tzinfo=kyiv_zone)
    corrected = before.replace(hour=13)
    history = DailyHistory(time_zone=kyiv_zone)
    for stamp, value in ((before, 110), (corrected, 100)):
        assert not history.begin_check(stamp)
        assert history.record(_reading(stamp, value), started_at=stamp, final=False)

    assert history.statistics(
        corrected, yesterday=False, periods=()
    ).reading == _reading(corrected, 100)


@pytest.mark.parametrize("final_succeeds", [True, False])
def test_premature_daily_snapshot_is_replaced_or_falls_back(
    kyiv_zone: ZoneInfo,
    final_succeeds: bool,
) -> None:
    deadline = datetime(2026, 11, 17, 23, 59, tzinfo=kyiv_zone)
    corrected = deadline - timedelta(minutes=4)
    history = DailyHistory(time_zone=kyiv_zone)
    assert history.begin_check(deadline)
    assert history.record(_reading(deadline, 100), started_at=deadline, final=True)

    assert not history.begin_check(corrected)
    assert history.record(_reading(corrected, 110), started_at=corrected, final=False)
    assert history.seconds_until_snapshot(corrected) == 240
    assert history.begin_check(deadline)
    if final_succeeds:
        assert history.record(_reading(deadline, 120), started_at=deadline, final=True)

    next_day = deadline + timedelta(minutes=1)
    stats = history.statistics(next_day, yesterday=True, periods=())
    assert stats.reading == (
        _reading(deadline, 120) if final_succeeds else _reading(corrected, 110)
    )
    assert stats.incomplete is not final_succeeds


def test_daily_grid_durations_split_at_midnight_and_stop_at_last_observation(
    kyiv_zone: ZoneInfo,
) -> None:
    midnight = datetime(2026, 12, 3, tzinfo=kyiv_zone).astimezone(UTC)
    outage_start = midnight - timedelta(hours=1)
    closing_read = midnight - timedelta(minutes=1)
    last_read = midnight + timedelta(hours=2)
    history = DailyHistory(time_zone=kyiv_zone)
    grid = GridHistory(time_zone=kyiv_zone)
    grid.mark(outage_start, False)
    grid.mark(closing_read, False)
    assert history.begin_check(closing_read)
    assert history.record(
        _reading(closing_read, 58), started_at=closing_read, final=True
    )

    today = history.statistics(closing_read, yesterday=False, periods=grid.periods)
    assert today.grid_durations == (timedelta(), timedelta(minutes=59))
    yesterday = history.statistics(midnight, yesterday=True, periods=grid.periods)
    assert yesterday.grid_durations == today.grid_durations

    grid.mark(midnight, False)
    grid.mark(last_read, False)
    now = last_read + timedelta(seconds=20)
    today = history.statistics(now, yesterday=False, periods=grid.periods)
    yesterday = history.statistics(now, yesterday=True, periods=grid.periods)
    assert today.grid_durations == (timedelta(), timedelta(hours=2))
    assert yesterday.grid_durations == (timedelta(), timedelta(hours=1))


def test_daily_grid_durations_exclude_unknown_and_add_before_rounding(
    kyiv_zone: ZoneInfo,
) -> None:
    start = datetime(2026, 12, 2, 10, tzinfo=UTC)
    periods = (
        GridPeriod(start, start + timedelta(seconds=40), True),
        GridPeriod(start + timedelta(seconds=40), start + timedelta(minutes=20), None),
        GridPeriod(
            start + timedelta(minutes=20),
            start + timedelta(minutes=20, seconds=35),
            True,
        ),
    )
    history = DailyHistory(time_zone=kyiv_zone)
    now = start + timedelta(hours=1)
    assert history.statistics(now, yesterday=False, periods=periods).grid_durations == (
        timedelta(seconds=75),
        timedelta(),
    )
    assert (
        history.statistics(now, yesterday=False, periods=(periods[1],)).grid_durations
        is None
    )


@pytest.mark.parametrize(
    ("month", "day", "hours", "day_length"),
    [(3, 29, 4, 23), (10, 25, 6, 25)],
)
@pytest.mark.parametrize("present", [None, False], ids=["unknown", "outage"])
def test_statistics_clip_grid_periods_at_kyiv_midnight_and_preserve_dst_elapsed(
    kyiv_zone: ZoneInfo,
    month: int,
    day: int,
    hours: int,
    day_length: int,
    present: bool | None,
) -> None:
    midnight = datetime(2026, month, day, tzinfo=kyiv_zone)
    actual_end = midnight.replace(hour=5)
    periods = (
        GridPeriod(
            (midnight - timedelta(hours=1)).astimezone(UTC),
            actual_end.astimezone(UTC),
            present,
        ),
    )
    history = DailyHistory(time_zone=kyiv_zone)
    assert (
        history.seconds_until_snapshot(midnight)
        == timedelta(hours=day_length, minutes=-1).total_seconds()
    )
    stats = history.statistics(actual_end, yesterday=False, periods=periods)
    assert stats.periods == (
        GridPeriod(midnight.astimezone(UTC), actual_end.astimezone(UTC), present),
    )
    elapsed = timedelta(hours=hours)
    assert stats.periods[0].end - stats.periods[0].start == elapsed
    expected_durations = None if present is None else (timedelta(), elapsed)
    assert stats.grid_durations == expected_durations
