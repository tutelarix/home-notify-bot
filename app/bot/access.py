"""
Authorize ordinary private Telegram messages.
"""

from telegram import Update


def is_allowed(update: Update, allowed_user_ids: tuple[int, ...]) -> bool:
    """
    Check sender identity and private chat ownership.

    :param update: Incoming Telegram update.
    :param allowed_user_ids: Configured user identifiers.
    :return: Whether command processing is authorized.
    """
    message = update.message
    return bool(
        message
        and not message.business_connection_id
        and message.from_user
        and message.chat.type == "private"
        and message.chat.id == message.from_user.id
        and message.from_user.id in allowed_user_ids
    )
