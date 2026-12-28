"""
Format timestamps shared by private bot notifications.
"""

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from app.i18n.messages import translate


def format_observation_time(at: datetime, time_zone: ZoneInfo, *, key: str) -> str:
    """
    Render a localized observation timestamp to the minute.

    :param at: Aware timestamp when the decision was made or event observed.
    :param time_zone: Zone used for the bot's displayed times.
    :param key: Translation key for the line containing the timestamp.
    :return: Telegram HTML line with the local timestamp.
    """
    stamp = at.astimezone(time_zone).strftime("%d.%m.%Y о %H:%M")
    return translate(key).format(time=escape(stamp))
