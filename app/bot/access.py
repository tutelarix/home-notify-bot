"""
Authorize private Telegram commands and their interactive controls.
"""

from telegram import Message, Update


def is_allowed(update: Update, allowed_user_ids: tuple[int, ...]) -> bool:
    """
    Check sender identity and private chat ownership.

    :param update: Incoming Telegram update.
    :param allowed_user_ids: Configured user identifiers.
    :return: Whether command processing is authorized.
    """
    if (query := update.callback_query) is not None:
        source = query.message
        return bool(
            not query.inline_message_id
            and isinstance(source, Message)
            and source.is_accessible
            and not source.business_connection_id
            and source.from_user
            and source.from_user.is_bot
            and source.chat.type == "private"
            and source.chat.id == query.from_user.id
            and query.from_user.id in allowed_user_ids
        )
    message = update.message
    return bool(
        message
        and not message.business_connection_id
        and message.from_user
        and message.chat.type == "private"
        and message.chat.id == message.from_user.id
        and message.from_user.id in allowed_user_ids
    )
