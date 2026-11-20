"""
Render cached Deye evidence without acquisition or state decisions.
"""

from datetime import datetime
from decimal import Decimal
from html import escape
from zoneinfo import ZoneInfo

from app.i18n.messages import translate
from app.inverter.deye_charge import ChargeCompleteNotice
from app.inverter.deye_consumption import Channel
from app.inverter.deye_history import DailyStatistics
from app.inverter.deye_models import ACMeasurement, InverterSnapshot, Reading
from app.inverter.deye_planner import InverterNotice
from app.utils.duration import format_duration

_WATTS_PER_KILOWATT = 1000
_POWER_DECIMALS = 2
_WATT_PRECISION_DECIMALS = 3


def _power(watts: int, *, exact: bool = False) -> str:
    kilowatts = Decimal(watts) / _WATTS_PER_KILOWATT
    decimals = _POWER_DECIMALS
    if exact and kilowatts != round(kilowatts, decimals):
        decimals = _WATT_PRECISION_DECIMALS
    return escape(f"{kilowatts:.{decimals}f}".replace(".", ","))


def _soc(reading: Reading, *, key: str = "inverter.soc") -> str:
    return translate(key).format(soc=escape(str(reading.battery_soc_percent)))


def _ac_measurement(value: Decimal | None, *, decimals: int, key: str) -> str:
    if value is None:
        return translate("inverter.measurement.unavailable")
    number = f"{value:.{decimals}f}".replace(".", ",")
    return translate(key).format(value=escape(number))


def _ac_line(key: str, measurement: ACMeasurement) -> str:
    return translate(key).format(
        voltage=_ac_measurement(
            measurement.voltage_v, decimals=1, key="inverter.measurement.voltage"
        ),
        frequency=_ac_measurement(
            measurement.frequency_hz, decimals=2, key="inverter.measurement.frequency"
        ),
    )


def format_charge_complete_notice(notice: ChargeCompleteNotice) -> str:
    """
    Format the battery levels and total power from the completion measurement.

    :param notice: The confirmed end of a charging cycle.
    :return: Telegram HTML.
    """
    reading = notice.reading
    lines = [translate("inverter.charge_complete.title")]
    battery_template = translate("inverter.charge_complete.battery")
    for number, level in enumerate(
        (reading.battery_1_soc_percent, reading.battery_2_soc_percent), start=1
    ):
        soc = (
            translate("inverter.charge_complete.soc_unavailable")
            if level is None
            else f"{level:.1f}%".replace(".", ",")
        )
        lines.append(battery_template.format(number=number, soc=soc))
    lines.append(
        translate("inverter.charge_complete.power").format(
            power=-reading.battery_power_w
        )
    )
    return "\n".join(lines)


def format_consumption_notice(
    channel: Channel, reading: Reading, *, normalized: bool = False
) -> str:
    """
    Format a warning or normalization with independently measured powers.

    :param channel: Grid import or battery discharge.
    :param reading: Observation supporting the notice.
    :param normalized: Whether the episode has ended.
    :return: Ukrainian Telegram HTML.
    """
    state = "normal" if normalized else "high"
    lines = [translate(f"inverter.consumption.{channel}.{state}")]
    if channel == "grid":
        lines.append(
            translate("inverter.consumption.import").format(
                power=_power(max(0, reading.grid_power_w), exact=not normalized)
            )
        )
    else:
        lines.append(
            translate("inverter.discharge").format(
                power=_power(max(0, reading.battery_power_w), exact=not normalized)
            )
        )
    lines.append(translate("inverter.load").format(power=_power(reading.load_power_w)))
    if channel == "grid":
        lines.append(
            translate("inverter.charge").format(
                power=_power(max(0, -reading.battery_power_w))
            )
        )
    else:
        lines.append(_soc(reading))
    return "\n".join(lines)


def _grid_status(snapshot: InverterSnapshot) -> str:
    reading = snapshot.reading
    if reading is None or snapshot.stale or snapshot.failed:
        return translate("inverter.grid_unknown")
    visible = reading.grid_frequency_visible
    if visible is None:
        return translate("inverter.grid_unknown")
    return translate(
        "inverter.frequency.visible" if visible else "inverter.frequency.absent"
    )


def _transition_time(observed_at: datetime | None, time_zone: ZoneInfo) -> str:
    if observed_at is None:
        return translate("inverter.notice.time_unknown")
    stamp = observed_at.astimezone(time_zone).strftime("%d.%m.%Y о %H:%M")
    return translate("inverter.notice.observed").format(time=escape(stamp))


def format_inverter_notice(notice: InverterNotice, *, time_zone: ZoneInfo) -> str:
    """
    Render a Deye source or confirmed transition in Ukrainian.

    :param notice: Evidence-backed notification decision.
    :param time_zone: Zone used for visible timestamps.
    :return: Telegram HTML for the event.
    """
    if notice.kind == "unavailable":
        return translate("inverter.notice.unavailable")
    recovered = notice.kind == "recovered"
    lines = [translate("inverter.notice.recovered")] if recovered else []
    transitions: list[tuple[str, datetime | None]] = []
    if notice.grid_present is not None:
        if recovered:
            key = (
                "inverter.grid_present"
                if notice.grid_present
                else "inverter.grid_absent"
            )
        else:
            key = (
                "inverter.notice.grid_restored"
                if notice.grid_present
                else "inverter.notice.grid_lost"
            )
        transitions.append((translate(key), notice.observed_at))
    if notice.frequency_visible is True:
        transitions.append(
            (
                translate("inverter.notice.frequency_visible"),
                notice.frequency_observed_at,
            )
        )
    if notice.relay_connected is not None:
        key = (
            "inverter.notice.relay_connected"
            if notice.relay_connected
            else "inverter.notice.relay_disconnected"
        )
        detail = [translate(key)]
        if notice.grid_still_visible:
            detail.append(translate("inverter.notice.grid_still_visible"))
        if notice.battery_discharging:
            detail.append(translate("inverter.notice.battery_discharging"))
        transitions.append(("\n".join(detail), notice.observed_at))
    if notice.frequency_visible is False:
        transitions.append(
            (translate("inverter.notice.frequency_lost"), notice.frequency_observed_at)
        )
    different_times = len({at for _, at in transitions}) > 1
    for heading, at in transitions:
        lines.append(heading)
        if different_times:
            lines.append(_transition_time(at, time_zone))
    if transitions and not different_times:
        lines.append(_transition_time(transitions[0][1], time_zone))
    return "\n".join(lines)


def _last_measurement(reading: Reading, time_zone: ZoneInfo) -> str:
    time = reading.observed_at.astimezone(time_zone).strftime("%d.%m.%Y о %H:%M")
    return translate("inverter.checked").format(time=escape(time))


def format_inverter_overview(snapshot: InverterSnapshot, *, time_zone: ZoneInfo) -> str:
    """
    Render grid detection and battery SOC from the cached Deye snapshot.

    :param snapshot: Immutable cached inverter evidence.
    :param time_zone: Zone used for visible timestamps.
    :return: Compact escaped Ukrainian Telegram HTML.
    """
    lines = [_grid_status(snapshot)]
    reading = snapshot.reading
    if reading is None:
        lines.append(translate("overview.soc_unknown"))
    elif snapshot.stale or snapshot.failed:
        lines.append(_soc(reading, key="overview.soc_stale"))
    else:
        lines.append(_soc(reading))
    if snapshot.failed:
        lines.append(translate("inverter.failed"))
    elif reading is None:
        lines.append(translate("inverter.waiting"))
    if reading is not None and (snapshot.stale or snapshot.failed):
        lines.append(_last_measurement(reading, time_zone))
    return "\n".join(lines)


def format_inverter(snapshot: InverterSnapshot, *, time_zone: ZoneInfo) -> str:
    """
    Format measured values, including grid detection and relay state.

    :param snapshot: Immutable cached view of the local reader.
    :param time_zone: Zone used for visible timestamps.
    :return: Escaped Ukrainian Telegram HTML.
    """
    lines = [translate("inverter.title"), _grid_status(snapshot)]
    if snapshot.failed:
        lines.append(translate("inverter.failed"))
    reading = snapshot.reading
    if reading is None:
        lines.append(translate("inverter.waiting"))
        return "\n".join(lines)
    if snapshot.stale:
        lines.append(translate("inverter.stale"))
    match reading.grid_relay_connected:
        case True:
            relay = translate("inverter.relay.connected")
        case False:
            relay = translate("inverter.relay.disconnected")
        case None:
            relay = translate("inverter.relay.unknown")
    lines.append(translate("inverter.relay").format(state=relay))
    lines.append(_ac_line("inverter.grid_input", reading.grid_input))
    lines.append(_ac_line("inverter.load_output", reading.load_output))
    lines.append(translate("inverter.load").format(power=_power(reading.load_power_w)))
    lines.append(translate("inverter.grid").format(power=_power(reading.grid_power_w)))
    lines.append(_soc(reading))
    if reading.battery_power_w < 0:
        key = "inverter.charge"
    elif reading.battery_power_w > 0:
        key = "inverter.discharge"
    else:
        key = "inverter.idle"
    lines.append(translate(key).format(power=_power(abs(reading.battery_power_w))))
    lines.append(_last_measurement(reading, time_zone))
    return "\n".join(lines)


_MAX_DISPLAYED_GRID_PERIODS = 40


def format_power_stats(stats: DailyStatistics, *, time_zone: ZoneInfo) -> str:
    """
    Render one local day's actual inverter counters and grid observation coverage.

    :param stats: Current-run statistics for the requested date.
    :param time_zone: Zone used for visible timestamps.
    :return: Ukrainian Telegram HTML.
    """
    lines = [
        translate("inverter.stats.title").format(date=stats.day.strftime("%d.%m.%Y"))
    ]
    reading = stats.reading
    if reading is None:
        lines.append(translate("inverter.stats.unavailable"))
    else:
        if stats.incomplete:
            lines.append(translate("inverter.stats.partial"))
        stamp = reading.observed_at.astimezone(time_zone).strftime(
            "%d.%m.%Y о %H:%M:%S"
        )
        lines.append(translate("inverter.stats.checked").format(time=escape(stamp)))
        energy = reading.energy
        for field, value in (
            ("load", energy.load_kwh),
            ("import", energy.grid_import_kwh),
            ("charge", energy.battery_charge_kwh),
            ("discharge", energy.battery_discharge_kwh),
        ):
            lines.append(
                translate("inverter.stats." + field).format(
                    energy=escape(f"{value:.1f}".replace(".", ","))
                )
            )

    lines.extend(("", translate("inverter.stats.coverage")))
    if not stats.periods:
        lines.append(translate("inverter.stats.unknown"))
        return "\n".join(lines)

    first = stats.periods[0].start.astimezone(time_zone).strftime("%H:%M")
    lines.append(translate("inverter.stats.coverage_start").format(time=escape(first)))
    omitted = len(stats.periods) - _MAX_DISPLAYED_GRID_PERIODS
    if omitted > 0:
        lines.append(translate("inverter.stats.earlier_periods").format(count=omitted))
    for period in stats.periods[-_MAX_DISPLAYED_GRID_PERIODS:]:
        start = period.start.astimezone(time_zone).strftime("%H:%M")
        end = period.end.astimezone(time_zone).strftime("%H:%M")
        state = {True: "present", False: "absent", None: "unknown"}[period.present]
        lines.append(
            translate("inverter.stats.period").format(
                start=escape(start),
                end=escape(end),
                duration=format_duration(period.start, period.end),
                state=translate("inverter.stats." + state),
            )
        )
    return "\n".join(lines)
