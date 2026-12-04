"""
Deliver independent messages with bounded, cancellable retries.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from functools import partial

import httpx
from telegram.error import (
    BadRequest,
    ChatMigrated,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)

from app.core.delivery_limits import MAX_DELIVERY_ATTEMPTS
from app.utils.logging import LOGGER_NAME

_BACKOFF_SECONDS = (2, 5)
_DELIVERY_TIMEOUT_SECONDS = 30
_LOGGER = logging.getLogger(LOGGER_NAME)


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


@dataclass(frozen=True)
class DeliveryPolicy:
    """
    Set the attempt timeout and retry behavior for a class of messages.
    """

    label: str
    request_timeout_seconds: float
    retry_unconfirmed: bool


_STANDARD_POLICY = DeliveryPolicy("Message", 5, retry_unconfirmed=True)


def _transport_failure(error: NetworkError | TimeoutError) -> tuple[str, bool]:
    cause = error.__cause__
    if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "connection failure", True
    if isinstance(cause, httpx.ProxyError):
        return "proxy connection failure", True
    if isinstance(cause, httpx.PoolTimeout):
        return "connection pool timeout", True
    if isinstance(cause, httpx.ReadTimeout):
        return "response timeout", False
    if isinstance(cause, httpx.WriteTimeout):
        return "send timeout", False
    if isinstance(cause, (httpx.ReadError, httpx.RemoteProtocolError)):
        return "response error", False
    if isinstance(cause, httpx.WriteError):
        return "send error", False
    if isinstance(error, (TimedOut, TimeoutError)):
        return "request timeout", False
    return "network error", False


async def deliver(
    send: Callable[[], Awaitable[object]],
    *,
    policy: DeliveryPolicy = _STANDARD_POLICY,
    can_attempt: Callable[[], bool] | None = None,
) -> DeliveryResult:
    """
    Attempt one logical message within a finite delivery budget.

    :param send: Factory that performs a fresh send request on every invocation.
    :param policy: Attempt budget and rules for retrying unconfirmed requests.
    :param can_attempt: Optional guard for starting each request.
    :return: API confirmation or a conservative failure result.
    :raises asyncio.CancelledError: If the caller cancels delivery.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DELIVERY_TIMEOUT_SECONDS
    ambiguous = False
    attempts = 0
    attempt_seconds = 0.0
    category = "deadline"
    rejected = False
    try:
        async with asyncio.timeout_at(deadline):
            for attempt in range(MAX_DELIVERY_ATTEMPTS):
                if loop.time() >= deadline:
                    category = "deadline"
                    break
                if can_attempt is not None and not can_attempt():
                    break
                attempts += 1
                attempt_started = loop.time()
                request_timeout = asyncio.timeout(policy.request_timeout_seconds)
                try:
                    async with request_timeout:
                        await send()
                    if attempts > 1:
                        _LOGGER.info(
                            "%s delivery confirmed (attempts=%s).",
                            policy.label,
                            attempts,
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
                    if policy.retry_unconfirmed:
                        ambiguous = True
                        category = "network"
                    else:
                        category, safe_to_retry = _transport_failure(error)
                        if not safe_to_retry:
                            ambiguous = True
                            break
                        rejected = True
                    delay = _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)]
                except TelegramError:
                    ambiguous = True
                    category = "telegram"
                    break
                except Exception:  # noqa: BLE001 - isolate recipient failures safely
                    ambiguous = True
                    category = "unexpected"
                    break
                finally:
                    attempt_seconds = loop.time() - attempt_started
                if attempts == MAX_DELIVERY_ATTEMPTS or delay >= deadline - loop.time():
                    break
                _LOGGER.warning(
                    "%s delivery retry scheduled "
                    "(reason=%s, attempts=%s, last_attempt_seconds=%.3f, wait_seconds=%s).",
                    policy.label,
                    category,
                    attempts,
                    attempt_seconds,
                    delay,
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
    _LOGGER.warning(
        "%s delivery ended (outcome=%s, reason=%s, attempts=%s, "
        "last_attempt_seconds=%.3f). Retry skipped.",
        policy.label,
        status.value,
        category,
        attempts,
        attempt_seconds,
    )
    return DeliveryResult(status, attempts, category)


async def deliver_many(
    recipient_ids: tuple[int, ...],
    send: Callable[[int], Awaitable[object]],
    *,
    policy: DeliveryPolicy = _STANDARD_POLICY,
) -> dict[int, DeliveryResult]:
    """
    Deliver independently and await every recipient task.

    :param recipient_ids: Configured recipient identifiers.
    :param send: Factory that sends to the supplied recipient.
    :param policy: Attempt budget and rules applied independently to recipients.
    :return: Separate delivery results keyed by recipient.
    :raises asyncio.CancelledError: If the caller cancels the broadcast.
    """
    async with asyncio.TaskGroup() as group:
        tasks = {
            recipient: group.create_task(
                deliver(partial(send, recipient), policy=policy)
            )
            for recipient in recipient_ids
        }
    return {recipient: task.result() for recipient, task in tasks.items()}
