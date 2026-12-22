"""Safe provider failure classes and deadline-aware retry scheduling."""
import asyncio
import random
import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class Failure:
    category: str
    retryable: bool
    retry_after_seconds: float | None = None


def classify_failure(exc: Exception) -> Failure:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        retry_after = exc.response.headers.get("Retry-After")
        delay = None
        if retry_after:
            try:
                delay = max(0.0, float(retry_after))
            except ValueError:
                try:
                    retry_time = parsedate_to_datetime(retry_after)
                    if retry_time.tzinfo is None:
                        retry_time = retry_time.replace(tzinfo=timezone.utc)
                    delay = max(0.0, (retry_time - datetime.now(timezone.utc)).total_seconds())
                except (ValueError, TypeError, OverflowError):
                    delay = None
            if delay is not None and not math.isfinite(delay):
                delay = None
        if status == 429:
            return Failure("rate_limited", True, delay)
        if status in (401, 403):
            return Failure("credential_error", False)
        if status >= 500:
            return Failure("provider_error", True, delay)
        return Failure("invalid_request", False)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return Failure("timeout", True)
    if isinstance(exc, httpx.TransportError):
        return Failure("network_error", True)
    return Failure("invalid_response", False)


def retry_delay(failure: Failure, attempt: int, remaining_seconds: float, *, jitter=None) -> float | None:
    if not failure.retryable or attempt < 1 or remaining_seconds <= 0:
        return None
    draw = jitter if jitter is not None else random.uniform
    delay = max(failure.retry_after_seconds or 0, draw(0.1, min(0.5, 0.1 * 2 ** attempt)))
    return delay if delay < remaining_seconds else None


async def wait_before_retry(failure: Failure, attempt: int, deadline: float, *, clock=None, sleeper=asyncio.sleep):
    clock = clock or asyncio.get_running_loop().time
    delay = retry_delay(failure, attempt, deadline - clock())
    if delay is None:
        return False
    await sleeper(delay)
    return True
