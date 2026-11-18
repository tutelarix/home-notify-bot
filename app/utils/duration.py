"""
Render elapsed time consistently across power notifications.
"""

from datetime import UTC, datetime

from app.i18n.messages import translate

_MINUTES_PER_HOUR = 60
_SECONDS_PER_MINUTE = 60


def format_duration(start: datetime, end: datetime) -> str:
    """
    Format elapsed time independently of daylight-saving clock changes.

    :param start: Aware beginning of the period.
    :param end: Aware end of the period.
    :return: Localized hours and minutes.
    """
    minutes = (
        int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds())
        // _SECONDS_PER_MINUTE
    )
    hours, minutes = divmod(max(0, minutes), _MINUTES_PER_HOUR)
    parts = []
    if hours:
        parts.append(translate("schedule.hours").format(count=hours))
    if minutes or not parts:
        parts.append(translate("schedule.minutes").format(count=minutes))
    return " ".join(parts)
