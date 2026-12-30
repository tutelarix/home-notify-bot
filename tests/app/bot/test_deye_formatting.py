from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.bot.deye_formatting import (
    format_consumption_notice,
    format_inverter,
    format_inverter_overview,
    format_power_stats,
)
from app.i18n.messages import translate
from app.inverter.deye_consumption import Channel
from app.inverter.deye_history import DailyStatistics, GridPeriod
from app.inverter.deye_models import DeyeFailure, InverterSnapshot, decode_reading

_NOW = datetime(2026, 11, 17, 10, tzinfo=UTC)
_GRID_AVAILABLE = f"⚡ {translate('inverter.grid_available')}"
_GRID_UNAVAILABLE = f"⚡ {translate('inverter.grid_unavailable')}"
_APARTMENT_CONNECTED = f"🏠 {translate('inverter.apartment.connected')}"


@pytest.mark.parametrize(
    ("power", "direction", "expected_power"),
    [
        (-2566, "charge", "2,57"),
        (1200, "discharge", "1,20"),
        (0, None, None),
    ],
)
def test_cached_values_show_signed_power_and_relay_state(
    kyiv_zone: ZoneInfo, power: int, direction: str | None, expected_power: str | None
) -> None:
    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    registers[169], registers[178], registers[184], registers[194] = 500, 283, 85, 1
    registers[79] = 5000
    reading = replace(
        decode_reading(registers, observed_at=_NOW), battery_power_w=power
    )
    text = format_inverter(
        InverterSnapshot(reading, _NOW, stale=False), time_zone=kyiv_zone
    )
    detail = (
        translate(f"inverter.battery.{direction}").format(power=expected_power)
        if direction is not None
        else ""
    )
    battery_line = translate("inverter.battery").format(soc=85, detail=detail)
    assert _GRID_AVAILABLE in text.splitlines()
    assert _APARTMENT_CONNECTED in text.splitlines()
    assert battery_line in text.splitlines()
    assert "17.11.2026 о 12:00" in text
    assert translate("inverter.stale") not in text


def test_failed_inverter_check_shows_reason_and_attempt_time(
    kyiv_zone: ZoneInfo,
) -> None:
    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    reading = decode_reading(registers, observed_at=_NOW)
    text = format_inverter(
        InverterSnapshot(
            reading,
            _NOW + timedelta(minutes=1),
            failed=True,
            failure=DeyeFailure.CONNECTION,
        ),
        time_zone=kyiv_zone,
    )
    assert text.splitlines() == [
        translate("inverter.title"),
        translate("inverter.failure.connection"),
        translate("inverter.checked").format(time="17.11.2026 о 12:01"),
    ]


@pytest.mark.parametrize(
    ("observed_at", "expected"),
    [
        (datetime(2026, 12, 29, 21, 55, tzinfo=UTC), "<b>30.12 о 00:05</b>"),
        (datetime(2026, 3, 29, 0, 55, tzinfo=UTC), "о <b>04:05</b>"),
    ],
    ids=["local-midnight", "spring-clock-change"],
)
def test_forecast_adds_elapsed_time_to_the_measurement_in_the_configured_zone(
    kyiv_zone: ZoneInfo, observed_at: datetime, expected: str
) -> None:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
    registers[190] = 1000
    reading = decode_reading(registers, observed_at=observed_at.astimezone(kyiv_zone))
    snapshot = InverterSnapshot(
        reading,
        checked_at=observed_at + timedelta(minutes=1),
        stale=False,
        battery_estimate=timedelta(minutes=10),
    )
    forecast = f"🕒 Вимкнення {expected} · ще <b>10 хв</b>"
    assert format_inverter(snapshot, time_zone=kyiv_zone).splitlines()[-2] == forecast
    assert (
        format_inverter_overview(snapshot, time_zone=kyiv_zone).splitlines()[-1]
        == forecast
    )


def test_startup_has_no_fabricated_values(kyiv_zone: ZoneInfo) -> None:
    text = format_inverter(InverterSnapshot(), time_zone=kyiv_zone)
    assert translate("inverter.waiting") in text
    assert (
        translate("inverter.checked").format(
            time=translate("inverter.measurement.unavailable")
        )
        in text.splitlines()
    )
    assert "0,00" not in text


def test_inverter_distinguishes_zero_measurements_from_unavailable_values(
    kyiv_zone: ZoneInfo,
) -> None:
    registers = dict.fromkeys(
        (70, 71, 76, 79, 84, 150, 169, 178, 183, 184, 190, 194), 0
    )
    reading = decode_reading(registers, observed_at=_NOW)
    text = format_inverter(
        InverterSnapshot(reading, _NOW, stale=False), time_zone=kyiv_zone
    )

    unavailable = translate("inverter.measurement.unavailable")
    assert (
        translate("inverter.grid_input").format(
            power="0,00",
            voltage=translate("inverter.measurement.voltage").format(value="0,0"),
            frequency=translate("inverter.measurement.frequency").format(value="0,00"),
        )
        in text.splitlines()
    )
    assert (
        translate("inverter.load_output").format(
            power="0,00", voltage=unavailable, frequency=unavailable
        )
        in text.splitlines()
    )
    assert _GRID_UNAVAILABLE in text.splitlines()


@pytest.mark.parametrize(
    ("grid", "load", "expected_grid", "expected_load"),
    [
        pytest.param(
            (2396, 0),
            (2326, 5000),
            (None, None),
            ("232,6", "50,00"),
            id="grid-frequency-zero",
        ),
        pytest.param(
            (2280, 5151),
            (0, 5000),
            ("228,0", "51,51"),
            (None, None),
            id="load-voltage-zero",
        ),
        pytest.param(
            (0, 5000),
            (2326, 0),
            (None, None),
            (None, None),
            id="both-pairs-conflict",
        ),
        pytest.param(
            (0, 0),
            (0, 0),
            ("0,0", "0,00"),
            ("0,0", "0,00"),
            id="measured-zero-pairs",
        ),
        pytest.param(
            (2280, 65535),
            (2326, 5000),
            ("228,0", None),
            ("232,6", "50,00"),
            id="invalid-grid-frequency",
        ),
        pytest.param(
            (65535, 5151),
            (2326, 65535),
            (None, "51,51"),
            ("232,6", None),
            id="invalid-grid-voltage-and-load-frequency",
        ),
        pytest.param(
            (2280, 5151),
            (65535, 5000),
            ("228,0", "51,51"),
            (None, "50,00"),
            id="invalid-load-voltage",
        ),
        pytest.param(
            (2280, 60000),
            (65000, 5000),
            ("228,0", None),
            (None, "50,00"),
            id="measurements-above-plausibility-limits",
        ),
    ],
)
def test_inverter_shows_consistent_ac_pairs_with_open_relay(
    kyiv_zone: ZoneInfo,
    grid: tuple[int, int],
    load: tuple[int, int],
    expected_grid: tuple[str | None, str | None],
    expected_load: tuple[str | None, str | None],
) -> None:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
    registers[150], registers[79] = grid
    registers[157], registers[192] = load
    reading = decode_reading(registers, observed_at=_NOW)
    text = format_inverter(
        InverterSnapshot(reading, _NOW, stale=False), time_zone=kyiv_zone
    )

    lines = text.splitlines()
    unavailable = translate("inverter.measurement.unavailable")
    voltage_unit = translate("inverter.measurement.voltage")
    frequency_unit = translate("inverter.measurement.frequency")
    for key, (voltage, frequency) in (
        ("inverter.grid_input", expected_grid),
        ("inverter.load_output", expected_load),
    ):
        assert (
            translate(key).format(
                power="0,00",
                voltage=unavailable
                if voltage is None
                else voltage_unit.format(value=voltage),
                frequency=unavailable
                if frequency is None
                else frequency_unit.format(value=frequency),
            )
            in lines
        )


@pytest.mark.parametrize(
    ("frequency", "stale", "failed", "expected_grid"),
    [
        (5000, False, False, _GRID_AVAILABLE),
        (0, False, False, _GRID_UNAVAILABLE),
        (65535, False, False, translate("inverter.grid_unknown")),
        (5000, True, False, translate("inverter.grid_unknown")),
        (5000, False, True, translate("inverter.grid_unknown")),
    ],
)
def test_commands_show_grid_detection_from_the_latest_fresh_reading(
    kyiv_zone: ZoneInfo, frequency: int, stale: bool, failed: bool, expected_grid: str
) -> None:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
    registers[79] = frequency
    reading = decode_reading(registers, observed_at=_NOW)
    snapshot = InverterSnapshot(reading, _NOW, stale=stale, failed=failed)

    overview = format_inverter_overview(snapshot, time_zone=kyiv_zone)
    details = format_inverter(snapshot, time_zone=kyiv_zone)
    assert overview.splitlines()[0] == expected_grid
    if failed:
        expected_grid = translate("inverter.failed")
    elif stale:
        expected_grid = translate("inverter.stale")
    assert details.splitlines()[1] == expected_grid


def test_power_stats_show_confirmed_periods_and_internal_gaps(
    kyiv_zone: ZoneInfo,
) -> None:
    periods = (
        GridPeriod(_NOW - timedelta(hours=1), _NOW, None),
        GridPeriod(_NOW, _NOW + timedelta(hours=1), True),
        GridPeriod(_NOW + timedelta(hours=1), _NOW + timedelta(hours=2), None),
        GridPeriod(_NOW + timedelta(hours=2), _NOW + timedelta(hours=3), False),
        GridPeriod(_NOW + timedelta(hours=3), _NOW + timedelta(hours=4), None),
    )
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
    reading = decode_reading(registers, observed_at=_NOW + timedelta(hours=3))
    stats = DailyStatistics(_NOW.date(), reading, False, periods)
    text = format_power_stats(stats, time_zone=kyiv_zone)
    period = translate("inverter.stats.period")
    duration = translate("schedule.hours").format(count=1)
    assert text.splitlines()[-6:] == [
        translate("inverter.stats.coverage"),
        translate("inverter.stats.grid_totals").format(
            available_icon="💡",
            available=duration,
            unavailable_icon="▪️",
            unavailable=duration,
        ),
        translate("inverter.stats.by_hour"),
        period.format(
            icon="💡",
            start="12:00",
            end="13:00",
            duration=duration,
        ),
        translate("inverter.stats.unknown_period").format(
            icon="❔", start="13:00", end="14:00", duration=duration
        ),
        period.format(
            icon="▪️",
            start="14:00",
            end="15:00",
            duration=duration,
        ),
    ]


def test_power_stats_totals_include_intervals_omitted_from_the_list(
    kyiv_zone: ZoneInfo,
) -> None:
    duration = timedelta(seconds=40)
    periods = tuple(
        GridPeriod(
            _NOW + index * duration, _NOW + (index + 1) * duration, index % 2 == 0
        )
        for index in range(43)
    )
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
    reading = decode_reading(registers, observed_at=periods[-1].end)
    stats = DailyStatistics(_NOW.date(), reading, False, periods)
    text = format_power_stats(stats, time_zone=kyiv_zone)
    lines = text.splitlines()
    heading = lines.index(translate("inverter.stats.coverage"))
    minutes = translate("schedule.minutes")
    assert lines[heading + 1 :] == [
        translate("inverter.stats.grid_totals").format(
            available_icon="💡",
            available=minutes.format(count=14),
            unavailable_icon="▪️",
            unavailable=minutes.format(count=14),
        ),
        translate("inverter.stats.by_hour"),
        translate("inverter.stats.earlier_periods").format(count=3),
        *[
            translate("inverter.stats.period").format(
                icon="💡" if period.present else "▪️",
                start=period.start.astimezone(kyiv_zone).strftime("%H:%M"),
                end=period.end.astimezone(kyiv_zone).strftime("%H:%M"),
                duration=minutes.format(count=0),
            )
            for period in periods[3:]
        ],
    ]


def test_closed_relay_does_not_hide_missing_grid_signal(kyiv_zone: ZoneInfo) -> None:
    registers = dict.fromkeys((70, 71, 76, 79, 84, 150, 169, 178, 183, 184, 190), 0)
    registers[194] = 1
    reading = decode_reading(registers, observed_at=_NOW)
    snapshot = InverterSnapshot(reading, _NOW, stale=False)
    text = format_inverter(snapshot, time_zone=kyiv_zone)
    assert _GRID_UNAVAILABLE in text.splitlines()
    assert _APARTMENT_CONNECTED in text.splitlines()


def test_inverter_labels_export_as_energy_returned_to_grid(kyiv_zone: ZoneInfo) -> None:
    registers = dict.fromkeys(
        (70, 71, 76, 79, 84, 150, 169, 178, 183, 184, 190, 194), 0
    )
    registers.update({79: 5000, 150: 2312, 169: 65536 - 1000, 194: 1})
    reading = decode_reading(registers, observed_at=_NOW)
    snapshot = InverterSnapshot(reading, _NOW, stale=False)
    text = format_inverter(snapshot, time_zone=kyiv_zone)
    assert (
        translate("inverter.grid_output").format(
            power="1,00",
            voltage=translate("inverter.measurement.voltage").format(value="231,2"),
            frequency=translate("inverter.measurement.frequency").format(value="50,00"),
        )
        in text.splitlines()
    )


def test_dynamic_values_are_html_escaped(kyiv_zone: ZoneInfo) -> None:
    class _UntrustedInt(int):
        def __str__(self) -> str:
            return "<85>"

    reading = decode_reading(
        dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0),
        observed_at=_NOW,
    )
    text = format_inverter(
        InverterSnapshot(
            replace(reading, battery_soc_percent=_UntrustedInt(85)), _NOW, stale=False
        ),
        time_zone=kyiv_zone,
    )
    assert "&lt;85&gt;" in text and "<85>" not in text


def test_consumption_uses_measured_import_and_signed_battery_power() -> None:
    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    registers.update({169: 4800, 178: 2100, 184: 80, 190: 65536 - 2600})
    reading = decode_reading(registers, observed_at=_NOW)
    text = format_consumption_notice("grid", reading)
    for key, value in (
        ("inverter.consumption.import", "4,80"),
        ("inverter.load", "2,10"),
        ("inverter.charge", "2,60"),
    ):
        assert translate(key).format(power=value) in text
    assert "4,70" not in text
    text = format_consumption_notice("battery", replace(reading, battery_power_w=1200))
    assert translate("inverter.discharge").format(power="1,20") in text
    assert translate("inverter.soc").format(soc=80) in text


@pytest.mark.parametrize(
    "channel,key,value",
    [
        ("grid", "inverter.consumption.import", "4,501"),
        ("battery", "inverter.discharge", "1,001"),
    ],
)
def test_consumption_warning_shows_power_just_above_threshold(
    channel: Channel, key: str, value: str
) -> None:
    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    registers.update({169: 4501, 190: 1001})
    reading = decode_reading(registers, observed_at=_NOW)
    assert translate(key).format(power=value) in format_consumption_notice(
        channel, reading
    )
