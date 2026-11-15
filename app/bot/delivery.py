"""
Deliver independent messages with bounded, cancellable retries.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from functools import partial

from telegram.error import (
    BadRequest,
    ChatMigrated,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TelegramError,
)

from app.utils.logging import LOGGER_NAME

_MAX_ATTEMPTS = 3
_BACKOFF_SECONDS = (2, 5)
_DELIVERY_TIMEOUT_SECONDS = 30
_REQUEST_TIMEOUT_SECONDS = 5


class DeliveryStatus(Enum):
    """
    Describe API confirmation without claiming a read receipt.
    """

    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True)
class DeliveryResult:
    """
    Retain the outcome, request count, and safe failure category.
    """

    status: DeliveryStatus
    attempts: int
    category: str | None = None


async def deliver(send: Callable[[], Awaitable[object]]) -> DeliveryResult:
    """
    Attempt one logical message within a finite delivery budget.

    :param send: Factory that performs a fresh send request on every invocation.
    :return: API confirmation or a conservative failure result.
    :raises asyncio.CancelledError: If the caller cancels delivery.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DELIVERY_TIMEOUT_SECONDS
    ambiguous = False
    attempts = 0
    category = "deadline"
    rejected = False
    try:
        async with asyncio.timeout_at(deadline):
            for attempt in range(_MAX_ATTEMPTS):
                if loop.time() >= deadline:
                    category = "deadline"
                    break
                attempts += 1
                try:
                    request_timeout = asyncio.timeout(_REQUEST_TIMEOUT_SECONDS)
                    async with request_timeout:
                        await send()
                    if attempts > 1:
                        logging.getLogger(LOGGER_NAME).info(
                            "Message delivery confirmed (attempts=%s).", attempts
                        )
                    return DeliveryResult(DeliveryStatus.CONFIRMED, attempts)
                except BadRequest, Forbidden, InvalidToken, ChatMigrated:
                    category, rejected = "rejected", True
                    break
                except RetryAfter as error:
                    duration = error.retry_after
                    delay = (
                        float(duration)
                        if isinstance(duration, int)
                        else duration.total_seconds()
                    )
                    category, rejected = "rate_limit", True
                except (NetworkError, TimeoutError) as error:
                    if (
                        isinstance(error, TimeoutError)
                        and not request_timeout.expired()
                    ):
                        ambiguous = True
                        category = "unexpected"
                        break
                    ambiguous = True
                    category = "network"
                    delay = _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)]
                except TelegramError:
                    ambiguous = True
                    category = "telegram"
                    break
                except Exception:  # noqa: BLE001 - isolate recipient failures safely
                    ambiguous = True
                    category = "unexpected"
                    break
                if attempts == _MAX_ATTEMPTS or delay >= deadline - loop.time():
                    break
                logging.getLogger(LOGGER_NAME).warning(
                    "Message delivery retry scheduled (%s, attempts=%s).",
                    category,
                    attempts,
                )
                await asyncio.sleep(delay)
    except TimeoutError:
        ambiguous = True
        category = "deadline"
    status = (
        DeliveryStatus.REJECTED
        if rejected and not ambiguous
        else DeliveryStatus.UNCONFIRMED
    )
    logging.getLogger(LOGGER_NAME).warning(
        "Message delivery ended (%s, attempts=%s).", category, attempts
    )
    return DeliveryResult(status, attempts, category)


async def deliver_many(
    recipient_ids: tuple[int, ...], send: Callable[[int], Awaitable[object]]
) -> dict[int, DeliveryResult]:
    """
    Deliver independently and await every recipient task.

    :param recipient_ids: Configured recipient identifiers.
    :param send: Factory that sends to the supplied recipient.
    :return: Separate delivery results keyed by recipient.
    :raises asyncio.CancelledError: If the caller cancels the broadcast.
    """
    async with asyncio.TaskGroup() as group:
        tasks = {
            recipient: group.create_task(deliver(partial(send, recipient)))
            for recipient in recipient_ids
        }
    return {recipient: task.result() for recipient, task in tasks.items()}
