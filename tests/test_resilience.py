import httpx
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

from apps.gateway.resilience import classify_failure, retry_delay


def response_error(code, retry_after=None):
    request = httpx.Request("POST", "https://provider.invalid")
    headers = {"Retry-After": retry_after} if retry_after else {}
    response = httpx.Response(code, request=request, headers=headers)
    return httpx.HTTPStatusError("synthetic", request=request, response=response)


def test_classifies_retryable_and_permanent_statuses():
    assert classify_failure(response_error(429, "2")).retry_after_seconds == 2
    assert classify_failure(response_error(503)).retryable
    assert not classify_failure(response_error(400)).retryable
    assert not classify_failure(response_error(401)).retryable
    assert classify_failure(httpx.ReadTimeout("synthetic")).category == "timeout"


def test_retry_after_must_fit_deadline():
    failure = classify_failure(response_error(429, "2"))
    assert retry_delay(failure, 1, 3, jitter=lambda a, b: a) == 2
    assert retry_delay(failure, 1, 2, jitter=lambda a, b: a) is None
    assert retry_delay(classify_failure(response_error(400)), 1, 3) is None


def test_retry_after_http_date_is_respected():
    date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=20), usegmt=True)
    failure = classify_failure(response_error(429, date))
    assert 18 <= failure.retry_after_seconds <= 20
    assert retry_delay(failure, 1, 10, jitter=lambda a, b: a) is None
