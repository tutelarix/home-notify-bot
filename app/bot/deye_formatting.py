"""
Render cached Deye evidence without acquisition or state decisions.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import escape
from zoneinfo import ZoneInfo

from app.bot.formatting import format_observation_time
from app.bot.icons import OUTAGE_PERIOD_ICON, SUPPLY_PERIOD_ICON
from app.i18n.messages import translate
from app.inverter.deye_charge import ChargeCompleteNotice
from app.inverter.deye_consumption import Channel
from app.inverter.deye_history import DailyStatistics, GridPeriod
from app.inverter.deye_models import (
    ACMeasurement,
    BatteryDetails,
    InverterSnapshot,
    Reading,
)
from app.inverter.deye_planner import InverterNotice
from app.utils.duration import format_duration, format_elapsed_duration

_WATTS_PER_KILOWATT = 1000
_POWER_DECIMALS = 2
_WATT_PRECISION_DECIMALS = 3
_GRID_ICON = "⚡"
_APARTMENT_ICON = "🏠"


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


def _ac_line(key: str, power_w: int, measurement: ACMeasurement) -> str:
    return translate(key).format(
        power=_power(power_w),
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


def _state_lines(
    grid_available: bool | None,
    relay_connected: bool | None,
    *,
    grid_changed: bool = False,
    relay_changed: bool = False,
) -> list[str]:
    if grid_available is None:
        grid_line = translate("inverter.grid_unknown")
    else:
        grid_key = (
            "inverter.grid_available" if grid_available else "inverter.grid_unavailable"
        )
        grid = translate(grid_key)
        grid_line = f"{_GRID_ICON} " + (f"<b>{grid}</b>" if grid_changed else grid)
    apartment_state = {True: "connected", False: "disconnected", None: "unknown"}
    apartment = translate(f"inverter.apartment.{apartment_state[relay_connected]}")
    return [
        grid_line,
        f"{_APARTMENT_ICON} " + (f"<b>{apartment}</b>" if relay_changed else apartment),
    ]


def _transition_time(observed_at: datetime | None, time_zone: ZoneInfo) -> str:
    if observed_at is None:
        return translate("inverter.notice.time_unknown")
    return format_observation_time(
        observed_at, time_zone, key="inverter.notice.observed"
    )


def _previous_grid_period(period: GridPeriod, time_zone: ZoneInfo) -> str:
    start = period.start.astimezone(time_zone)
    end = period.end.astimezone(time_zone)
    overnight = start.date() != end.date()
    stamp_format = "%d.%m.%Y · %H:%M" if overnight else "%H:%M"
    key = (
        "inverter.notice.grid_period_overnight"
        if overnight
        else "inverter.notice.grid_period"
    )
    return translate(key).format(
        icon=SUPPLY_PERIOD_ICON if period.present else OUTAGE_PERIOD_ICON,
        start=start.strftime(stamp_format),
        end=end.strftime(stamp_format),
        duration=format_duration(period.start, period.end),
    )


def _battery_forecast(
    reading: Reading,
    estimate: timedelta | None,
    time_zone: ZoneInfo,
    *,
    event_at: datetime | None = None,
) -> str:
    if estimate is None or (charging := reading.battery_charging) is None:
        return ""
    reference = (event_at or reading.observed_at).astimezone(time_zone)
    end = (reading.observed_at.astimezone(UTC) + estimate).astimezone(time_zone)
    time = end.strftime("%H:%M")
    if end.date() == reference.date():
        deadline = translate("inverter.battery.estimate.same_day").format(time=time)
    else:
        deadline = translate("inverter.battery.estimate.later_day").format(
            date=end.strftime("%d.%m"), time=time
        )
    direction = "charge" if charging else "discharge"
    return translate(f"inverter.battery.estimate.{direction}").format(
        deadline=deadline, duration=format_elapsed_duration(estimate)
    )


def _battery_line(reading: Reading) -> str:
    detail = ""
    if reading.battery_power_w:
        direction = "charge" if reading.battery_power_w < 0 else "discharge"
        detail = translate(f"inverter.battery.{direction}").format(
            power=_power(abs(reading.battery_power_w))
        )
    return translate("inverter.battery").format(
        soc=escape(str(reading.battery_soc_percent)),
        detail=detail,
    )


@dataclass(frozen=True, slots=True)
class RelayBatteryEstimate:
    """
    Retain the forecast separately from the full battery block.
    """

    time_text: str
    line: str


def format_relay_battery_estimate(
    snapshot: InverterSnapshot, notice: InverterNotice, *, time_zone: ZoneInfo
) -> RelayBatteryEstimate | None:
    """
    Render the current inverter battery row when it supports the relay transition.

    :param snapshot: Latest inverter observation with its cached estimate.
    :param notice: Confirmed relay notice with the timestamps shown in the message.
    :param time_zone: Zone used for the forecast deadline.
    :return: The forecast and battery block when a fresh estimate matches the relay.
    """
    reading = snapshot.reading
    connected = notice.relay_connected
    if (
        snapshot.stale
        or snapshot.failed
        or reading is None
        or snapshot.battery_estimate is None
        or connected is None
        or reading.grid_relay_connected is not connected
        or reading.battery_charging is not connected
    ):
        return None
    event_at = (
        notice.relay_observed_at or notice.grid_observed_at or notice.confirmed_at
    )
    time_text = _battery_forecast(
        reading, snapshot.battery_estimate, time_zone, event_at=event_at
    )
    return RelayBatteryEstimate(time_text, f"{_battery_line(reading)}\n{time_text}")


def format_inverter_notice(
    notice: InverterNotice, *, time_zone: ZoneInfo, battery_line: str | None = None
) -> str:
    """
    Render a Deye source or confirmed transition in Ukrainian.

    :param notice: Evidence-backed notification decision.
    :param time_zone: Zone used for visible timestamps.
    :param battery_line: Optional battery measurements and forecast for a relay transition.
    :return: Telegram HTML for the event.
    """
    if notice.kind == "unavailable":
        text = translate("inverter.notice.unavailable")
        if notice.confirmed_at is not None:
            text += "\n" + _transition_time(notice.confirmed_at, time_zone)
        return text
    recovered = notice.kind == "recovered"
    lines = [translate("inverter.notice.recovered")] if recovered else []
    if notice.has_transition:
        lines.extend(
            _state_lines(
                notice.grid_available,
                notice.relay_connected,
                grid_changed=notice.grid_changed,
                relay_changed=notice.relay_changed,
            )
        )
        if notice.active_fault_codes:
            codes = ", ".join(f"F{code:02d}" for code in notice.active_fault_codes)
            lines.append(translate("inverter.notice.fault_codes").format(codes=codes))
        if notice.previous_grid_period is not None:
            lines.append(_previous_grid_period(notice.previous_grid_period, time_zone))
        if battery_line is not None:
            lines.append(battery_line)
        grid_at, relay_at = notice.grid_observed_at, notice.relay_observed_at
        if notice.grid_changed and notice.relay_changed and grid_at != relay_at:
            lines.append(f"{_GRID_ICON} {_transition_time(grid_at, time_zone)}")
            lines.append(f"{_APARTMENT_ICON} {_transition_time(relay_at, time_zone)}")
        else:
            lines.append(
                _transition_time(
                    grid_at if notice.grid_changed else relay_at, time_zone
                )
            )
    if recovered and notice.confirmed_at is not None:
        lines.append(_transition_time(notice.confirmed_at, time_zone))
    return "\n".join(lines)


def _checked_at(
    stamp: datetime | None, time_zone: ZoneInfo, *, key: str = "inverter.checked"
) -> str:
    time = (
        translate("inverter.measurement.unavailable")
        if stamp is None
        else stamp.astimezone(time_zone).strftime("%d.%m.%Y о %H:%M")
    )
    return translate(key).format(time=escape(time))


def _failure_notice(snapshot: InverterSnapshot) -> str:
    return translate(
        f"inverter.failure.{snapshot.failure}"
        if snapshot.failure is not None
        else "inverter.failed"
    )


def format_inverter_overview(snapshot: InverterSnapshot, *, time_zone: ZoneInfo) -> str:
    """
    Render grid detection, battery SOC, and available time estimates.

    :param snapshot: Immutable cached inverter evidence.
    :param time_zone: Zone used for visible timestamps.
    :return: Compact escaped Ukrainian Telegram HTML.
    """
    reading = snapshot.reading
    if reading is not None and not (snapshot.stale or snapshot.failed):
        lines = _state_lines(snapshot.grid_available, reading.grid_relay_connected)
        lines.append(_soc(reading))
        if forecast := _battery_forecast(reading, snapshot.battery_estimate, time_zone):
            lines.append(forecast)
        return "\n".join(lines)
    lines = [translate("inverter.grid_unknown")]
    if reading is None:
        lines.append(translate("overview.soc_unknown"))
    else:
        lines.append(_soc(reading, key="overview.soc_stale"))
    if snapshot.failed:
        lines.append(_failure_notice(snapshot))
    elif reading is None:
        lines.append(translate("inverter.waiting"))
    if reading is not None:
        lines.append(
            _checked_at(reading.observed_at, time_zone, key="inverter.last_measurement")
        )
    return "\n".join(lines)


def format_inverter(snapshot: InverterSnapshot, *, time_zone: ZoneInfo) -> str:
    """
    Format measured values, including grid detection and relay state.

    :param snapshot: Immutable cached view of the local reader.
    :param time_zone: Zone used for visible timestamps.
    :return: Escaped Ukrainian Telegram HTML.
    """
    lines = [translate("inverter.title")]
    reading = snapshot.reading
    if snapshot.failed:
        lines.append(_failure_notice(snapshot))
    elif reading is None:
        lines.append(translate("inverter.waiting"))
    elif snapshot.stale:
        lines.append(translate("inverter.stale"))
    else:
        lines.extend(
            _state_lines(snapshot.grid_available, reading.grid_relay_connected)
        )
        grid_key = (
            "inverter.grid_output"
            if reading.grid_power_w < 0
            else "inverter.grid_input"
        )
        lines.append(_ac_line(grid_key, abs(reading.grid_power_w), reading.grid_input))
        lines.append(
            _ac_line("inverter.load_output", reading.load_power_w, reading.load_output)
        )
        lines.append(_battery_line(reading))
        if forecast := _battery_forecast(reading, snapshot.battery_estimate, time_zone):
            lines.append(forecast)
    stamp = snapshot.checked_at or (
        reading.observed_at if reading is not None else None
    )
    lines.append(_checked_at(stamp, time_zone))
    return "\n".join(lines)


def _battery_value(value: Decimal | int | None, unit: str) -> str:
    if value is None:
        return translate("inverter.measurement.unavailable")
    number = format(value, "f") if isinstance(value, Decimal) else str(value)
    if "." in number:
        number = number.rstrip("0").rstrip(".")
    return translate(f"inverter.batteries.{unit}").format(
        value=escape(number.replace(".", ","))
    )


def _battery_block(number: int, details: BatteryDetails) -> str:
    return "\n".join(
        (
            translate("inverter.batteries.title").format(number=number),
            translate("inverter.batteries.percentages").format(
                soc=_battery_value(details.soc_percent, "percent"),
                soh=_battery_value(details.soh_percent, "percent"),
            ),
            translate("inverter.batteries.health").format(
                cycles=_battery_value(details.cycle_count, "cycles"),
                temp=_battery_value(details.average_temperature_c, "celsius"),
            ),
            translate("inverter.batteries.spread").format(
                spread=_battery_value(details.cell_voltage_spread_mv, "millivolts")
            ),
        )
    )


def format_battery_details(snapshot: InverterSnapshot, *, time_zone: ZoneInfo) -> str:
    """
    Render both local battery packs from one observation.

    :param snapshot: Immutable cached view of the local reader.
    :param time_zone: Zone used for the last observation timestamp.
    :return: Escaped Ukrainian Telegram HTML.
    """
    reading = snapshot.reading
    if reading is None:
        return (
            _failure_notice(snapshot)
            if snapshot.failed
            else translate("inverter.waiting")
        )
    observed = (
        _checked_at(
            reading.battery_observed_at, time_zone, key="inverter.batteries.observed"
        )
        if reading.battery_observed_at is not None
        else None
    )
    if snapshot.failed or snapshot.stale:
        status = (
            _failure_notice(snapshot)
            if snapshot.failed
            else translate("inverter.stale")
        )
        return f"{status}\n{observed}" if observed is not None else status
    blocks = [
        _battery_block(1, reading.battery_1_details),
        _battery_block(2, reading.battery_2_details),
    ]
    if observed is not None:
        blocks.append(observed)
    return "\n\n".join(blocks)


_MAX_DISPLAYED_GRID_PERIODS = 40


def format_power_stats(stats: DailyStatistics, *, time_zone: ZoneInfo) -> str:
    """
    Render one local day's actual inverter counters and grid observation coverage.

    :param stats: Current-run statistics for the requested date.
    :param time_zone: Zone used for visible timestamps.
    :return: Ukrainian Telegram HTML.
    """
    heading = translate("inverter.stats.title").format(
        date=stats.day.strftime("%d.%m.%Y")
    )
    reading = stats.reading
    if reading is None:
        lines = [heading, translate("inverter.stats.unavailable")]
    else:
        stamp = reading.observed_at.astimezone(time_zone).strftime("%H:%M:%S")
        lines = [
            translate("inverter.stats.checked").format(
                heading=heading, time=escape(stamp)
            )
        ]
        if stats.incomplete:
            lines.append(translate("inverter.stats.partial"))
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

    durations = stats.grid_durations
    if durations is None:
        return "\n".join(lines)
    available, unavailable = durations
    lines.extend(
        (
            "",
            translate("inverter.stats.coverage"),
            translate("inverter.stats.grid_totals").format(
                available_icon=SUPPLY_PERIOD_ICON,
                available=format_elapsed_duration(available),
                unavailable_icon=OUTAGE_PERIOD_ICON,
                unavailable=format_elapsed_duration(unavailable),
            ),
            translate("inverter.stats.by_hour"),
        )
    )
    confirmed_indices = [
        index
        for index, period in enumerate(stats.periods)
        if period.present is not None
    ]
    periods = stats.periods[confirmed_indices[0] : confirmed_indices[-1] + 1]
    omitted = len(periods) - _MAX_DISPLAYED_GRID_PERIODS
    if omitted > 0:
        lines.append(translate("inverter.stats.earlier_periods").format(count=omitted))
    for period in periods[-_MAX_DISPLAYED_GRID_PERIODS:]:
        start = period.start.astimezone(time_zone).strftime("%H:%M")
        end = period.end.astimezone(time_zone).strftime("%H:%M")
        icon = {True: SUPPLY_PERIOD_ICON, False: OUTAGE_PERIOD_ICON, None: "❔"}[
            period.present
        ]
        key = (
            "inverter.stats.unknown_period"
            if period.present is None
            else "inverter.stats.period"
        )
        lines.append(
            translate(key).format(
                icon=icon,
                start=escape(start),
                end=escape(end),
                duration=format_duration(period.start, period.end),
            )
        )
    return "\n".join(lines)
