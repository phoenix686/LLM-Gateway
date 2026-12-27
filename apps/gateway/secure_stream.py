"""Sanitize streamed text with withheld context and buffer tool arguments."""
import json
import asyncio

from packages.common.privacy import PrivacyUnavailable, enforce_topics, string_values, reject_nonfinite, sensitive_identifier
from .providers import ProviderError
from .execution import AdmissionRejected, open_stream, _schedule
from .resilience import retry_delay


async def scan(pool, function, *args):
    try:
        return await pool.run(function, *args)
    except TimeoutError:
        raise PrivacyUnavailable("Privacy analysis unavailable", reason_code='analysis_timeout') from None


async def open_secure_stream(context, scanner, pool, topics=()):
    """Wait for safe content before committing HTTP; retain bounded fallback."""
    start_index = 0
    schedule = _schedule(context)
    while start_index < len(schedule) and context.attempt_ordinal < 3:
        opened = await open_stream(context, start_index=start_index)
        source = secure_events(opened, scanner, pool, topics)
        prefetched = []
        try:
            while True:
                event = await anext(source)
                delta, finish, usage = event
                prefetched.append(event)
                if delta.get("content") or delta.get("tool_calls") or finish:
                    opened.ttft_ms = (asyncio.get_running_loop().time() - opened.acquired.started) * 1000
                    return opened, source, prefetched
                if len(prefetched) > 16:
                    raise ProviderError("Invalid initial stream")
        except (ProviderError, StopAsyncIteration) as exc:
            await source.aclose()
            start_index = opened.schedule_index + 1
            failure = exc.failure if isinstance(exc, ProviderError) else None
            if failure and failure.category == "invalid_request":
                raise AdmissionRejected(400, "invalid_request_error", "Provider rejected request") from None
            if start_index < len(schedule) and schedule[start_index].candidate.model_id == opened.selected.candidate.model_id:
                if not failure or not failure.retryable:
                    start_index += 1
                else:
                    delay = retry_delay(failure, 1, context.deadline - asyncio.get_running_loop().time())
                    if delay is None:
                        start_index += 1
                    else:
                        await asyncio.sleep(delay)
        except TimeoutError:
            await source.aclose()
            raise AdmissionRejected(504, "deadline_exceeded", "Provider deadline exceeded") from None
        except BaseException:
            await source.aclose()
            raise
    raise AdmissionRejected(503, "provider_unavailable", "Provider unavailable")


async def secure_events(opened, scanner, pool, topics=()):
    source = opened.events()
    pending_text = ""
    buffered_calls = {}
    total_bytes = 0
    try:
        async for delta, finish, usage in source:
            delta = dict(delta)
            content = delta.pop("content", None)
            if content is not None:
                if not isinstance(content, str):
                    raise PrivacyUnavailable("Invalid stream content", reason_code='invalid_stream_content')
                total_bytes += len(content.encode('utf-8'))
                if total_bytes > 262144:
                    raise PrivacyUnavailable("Response too large", reason_code='response_limit')
                pending_text += content
                ready, pending_text = await scan(pool, scanner.prefix, pending_text, topics)
                if ready:
                    delta["content"] = ready
            calls = delta.pop("tool_calls", None)
            if calls:
                for original in calls:
                    call = dict(original)
                    index = call["index"]
                    function = dict(call.get("function") or {})
                    fragment = function.pop("arguments", "")
                    if not isinstance(fragment, str):
                        raise PrivacyUnavailable("Invalid tool arguments", reason_code='invalid_tool_arguments')
                    total_bytes += len(fragment.encode('utf-8'))
                    if total_bytes > 262144:
                        raise PrivacyUnavailable("Tool arguments too large", reason_code='tool_argument_limit')
                    buffered = buffered_calls.setdefault(index, {"index":index, "type":"function", "function":{"arguments":""}})
                    buffered["function"]["arguments"] += fragment
                    if len(buffered["function"]["arguments"]) > 262144:
                        raise PrivacyUnavailable("Tool arguments too large", reason_code='tool_argument_limit')
                    for label in (call.get("id"), function.get("name")):
                        if label and sensitive_identifier(label):
                            raise PrivacyUnavailable("Sensitive tool identifier", reason_code='sensitive_identifier')
                    if call.get("id"):
                        buffered["id"] = call["id"]
                    if function.get("name"):
                        buffered["function"]["name"] = function["name"]
            if delta:
                yield delta, None, None
            if finish:
                if pending_text:
                    sanitized = await scan(pool, scanner.output, pending_text, topics)
                    if sanitized.value:
                        yield {"content":sanitized.value}, None, None
                    pending_text = ""
                for index, call in buffered_calls.items():
                    try:
                        raw = call["function"]["arguments"]
                        if not call.get("id") or not call["function"].get("name"):
                            raise ValueError
                        parsed = json.loads(raw or "{}", parse_constant=reject_nonfinite)
                        if not isinstance(parsed, dict):
                            raise ValueError
                        enforce_topics(list(string_values(parsed)), topics)
                        clean, _ = await scan(pool, scanner.structured, parsed)
                        enforce_topics(list(string_values(clean)), topics)
                    except (TypeError, ValueError, RecursionError):
                        raise PrivacyUnavailable("Invalid tool arguments", reason_code='invalid_tool_arguments') from None
                    call["function"]["arguments"] = json.dumps(clean, separators=(",", ":"))
                    yield {"tool_calls":[call]}, None, None
                buffered_calls.clear()
                yield {}, finish, usage
            elif usage:
                yield {}, None, usage
    finally:
        await source.aclose()
