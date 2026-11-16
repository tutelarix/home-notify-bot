"""
Report runtime failures without exposing credentials or exception payloads.
"""

import logging
import ssl

from httpx import ConnectError, InvalidURL, ProxyError, TimeoutException
from telegram.error import (
    BadRequest,
    Conflict,
    Forbidden,
    InvalidToken,
    NetworkError,
    TelegramError,
    TimedOut,
)

_RUNTIME_ERROR_CATEGORIES: tuple[tuple[type[Exception], str], ...] = (
    (InvalidToken, "token"),
    (Conflict, "conflict"),
    (Forbidden, "access"),
    (BadRequest, "request"),
    (NetworkError, "network"),
    (TelegramError, "telegram"),
    (RuntimeError, "runtime"),
)


_SAFE_ERROR_TYPES: tuple[type[BaseException], ...] = (
    TimedOut,
    *(error_type for error_type, _ in _RUNTIME_ERROR_CATEGORIES),
    InvalidURL,
    ConnectError,
    ProxyError,
    TimeoutException,
    ssl.SSLCertVerificationError,
    ssl.SSLError,
    OSError,
    ValueError,
    Exception,
)
_ERROR_HINTS: tuple[tuple[type[BaseException], str], ...] = (
    (InvalidURL, "Invalid request URL. Check token input and network configuration."),
    (InvalidToken, "Telegram rejected the bot token."),
    (Conflict, "Check for another polling instance or an active webhook."),
    (
        ssl.SSLCertVerificationError,
        "Certificate verification failed. Check trusted certificates and HTTPS interception.",
    ),
    (ProxyError, "Proxy connection failed. Check proxy configuration."),
    (TimeoutException, "A network request timed out."),
    (ConnectError, "Connection failed. Check network access and proxy configuration."),
)


def _failure_details(error: BaseException) -> tuple[list[str], str]:
    # Use fixed names and hints only: exception strings and URLs can contain tokens.
    names: list[str] = []
    causes: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        names.append(
            next(
                (
                    kind.__name__
                    for kind in _SAFE_ERROR_TYPES
                    if isinstance(current, kind)
                ),
                "BaseException",
            )
        )
        causes.append(current)
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    hint = next(
        (
            text
            for kind, text in _ERROR_HINTS
            if any(isinstance(cause, kind) for cause in causes)
        ),
        "Review configuration and the reported error types.",
    )
    return names, hint


def log_runtime_error(logger: logging.Logger, error: Exception) -> None:
    """
    Log a safe category, cause chain, and diagnostic hint.

    :param logger: Logger receiving the diagnostic message.
    :param error: Failure whose payload must remain private.
    """
    category = next(
        (
            name
            for error_type, name in _RUNTIME_ERROR_CATEGORIES
            if isinstance(error, error_type)
        ),
        "unexpected",
    )
    chain, hint = _failure_details(error)
    logger.error(
        "Telegram startup or runtime failed (category=%s, type=%s, cause_chain=%s). %s",
        category,
        chain[0],
        " -> ".join(chain),
        hint,
    )
