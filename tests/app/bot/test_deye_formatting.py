from dataclasses import replace
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from app.bot.deye_formatting import (
    format_consumption_notice,
    format_inverter,
    format_inverter_overview,
)
from app.i18n.messages import translate
from app.inverter.deye_consumption import Channel
from app.inverter.deye_models import InverterSnapshot, decode_reading

_NOW = datetime(2026, 11, 17, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    "power,key",
    [(-2566, "inverter.charge"), (1200, "inverter.discharge"), (0, "inverter.idle")],
)
def test_cached_values_show_signed_power_and_relay_state(
    kyiv_zone: ZoneInfo, power: int, key: str
) -> None:
    registers = dict.fromkeys((169, 178, 183, 184, 190, 194, 70, 71, 76, 84), 0)
    registers[169], registers[178], registers[184], registers[194] = 500, 283, 85, 1
    reading = replace(
        decode_reading(registers, observed_at=_NOW), battery_power_w=power
    )
    text = format_inverter(
        InverterSnapshot(reading, _NOW, stale=False), time_zone=kyiv_zone
    )
    assert translate("inverter.grid_unknown") in text
    assert (
        translate("inverter.relay").format(state=translate("inverter.relay.connected"))
        in text
    )
    assert translate(key).split("{power}")[0] in text
    assert "17.11.2026 о 12:00" in text
    assert translate("inverter.stale") not in text
    stale = format_inverter(
        InverterSnapshot(reading, _NOW, failed=True), time_zone=kyiv_zone
    )
    assert (
        translate("inverter.stale") in stale and translate("inverter.failed") in stale
    )
    assert "17.11.2026 о 12:00" in stale


def test_startup_has_no_fabricated_values(kyiv_zone: ZoneInfo) -> None:
    text = format_inverter(InverterSnapshot(), time_zone=kyiv_zone)
    assert translate("inverter.waiting") in text
    assert translate("inverter.grid_unknown") in text
    assert "0,00" not in text


@pytest.mark.parametrize(
    ("frequency", "stale", "failed", "expected_key"),
    [
        (5000, False, False, "inverter.frequency.visible"),
        (0, False, False, "inverter.frequency.absent"),
        (65535, False, False, "inverter.grid_unknown"),
        (5000, True, False, "inverter.grid_unknown"),
        (5000, False, True, "inverter.grid_unknown"),
    ],
)
def test_commands_show_grid_detection_from_the_latest_fresh_reading(
    kyiv_zone: ZoneInfo, frequency: int, stale: bool, failed: bool, expected_key: str
) -> None:
    registers = dict.fromkeys((70, 71, 76, 84, 169, 178, 183, 184, 190, 194), 0)
    registers[79] = frequency
    reading = decode_reading(registers, observed_at=_NOW)
    snapshot = InverterSnapshot(reading, _NOW, stale=stale, failed=failed)

    overview = format_inverter_overview(snapshot, time_zone=kyiv_zone)
    details = format_inverter(snapshot, time_zone=kyiv_zone)
    assert overview.splitlines()[0] == translate(expected_key)
    assert details.splitlines()[1] == translate(expected_key)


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
