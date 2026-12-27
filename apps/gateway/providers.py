"""Native provider HTTP transports; callers must enforce gateway safety policy."""
import re
import asyncio
import logging
from .streaming import anthropic_events, gemini_events, groq_events
from .resilience import Failure, classify_failure
from typing import Any, Protocol, AsyncIterator
import httpx
from .translation import (anthropic_request, anthropic_response, gemini_request, gemini_response,
                          validate_provider_model, validate_provider_id)
from packages.common.timing import timed_http, timed_http_stream

logger = logging.getLogger('tomato.provider')
_SAFE_REASON_CODE = re.compile(r'[A-Z][A-Z0-9_]{0,63}')


def _safe_reason_code(response: httpx.Response) -> str:
    """Extract a code-shaped provider reason; never return provider prose."""
    try:
        body = response.json()
    except (ValueError, TypeError):
        return 'UNCLASSIFIED'
    if not isinstance(body, dict) or not isinstance(body.get('error'), dict):
        return 'UNCLASSIFIED'
    error = body['error']
    details = error.get('details')
    if isinstance(details, list):
        for detail in details:
            if isinstance(detail, dict):
                candidate = detail.get('reason')
                if isinstance(candidate, str) and _SAFE_REASON_CODE.fullmatch(candidate):
                    return candidate
    candidate = error.get('status')
    if isinstance(candidate, str) and _SAFE_REASON_CODE.fullmatch(candidate):
        return candidate
    candidate = error.get('code')
    if isinstance(candidate, str):
        safe_code = candidate.upper().replace('-', '_')
        if _SAFE_REASON_CODE.fullmatch(safe_code):
            return safe_code
    return 'UNCLASSIFIED'


def _provider_http_error(provider: str, response: httpx.Response, operation: str,
                         *, parse_body: bool = True) -> 'ProviderError':
    reason_code = _safe_reason_code(response) if parse_body else 'UNCLASSIFIED'
    logger.warning(
        'provider_upstream_rejection provider=%s upstream_status=%d reason_code=%s operation=%s',
        provider, response.status_code, reason_code, operation,
    )
    status_error = httpx.HTTPStatusError(
        'Provider rejected request', request=response.request, response=response,
    )
    return ProviderError(
        'Provider request failed' if operation == 'complete' else 'Provider stream failed',
        classify_failure(status_error), provider=provider,
        upstream_status=response.status_code, reason_code=reason_code,
    )


class ProviderError(Exception):
    """Safe provider failure with no upstream response body or credentials."""

    def __init__(self, message, failure=None, *, provider=None, upstream_status=None, reason_code=None):
        super().__init__(message)
        self.failure = failure or Failure("invalid_response", False)
        self.provider = provider
        self.upstream_status = upstream_status
        self.reason_code = reason_code


class ProviderTimeout(ProviderError):
    """Upstream deadline elapsed."""


class Provider(Protocol):
    async def complete(self, request: dict[str, Any]) -> dict[str, Any]: ...
    def stream(self, request: dict[str, Any]) -> AsyncIterator: ...


class AnthropicProvider:
    def __init__(self, client: httpx.AsyncClient, api_key: str, model: str):
        self.client, self.api_key, self.model = client, api_key, model

    async def complete(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await timed_http(self.client.post('https://api.anthropic.com/v1/messages',
                headers={'x-api-key': self.api_key, 'anthropic-version': '2023-06-01'},
                json=anthropic_request(request, self.model), timeout=30.0))
            if response.is_error:
                raise _provider_http_error('anthropic', response, 'complete')
            return anthropic_response(response.json())
        except httpx.TimeoutException:
            raise ProviderTimeout('Provider deadline exceeded', Failure('timeout', True)) from None
        except ProviderError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise ProviderError('Provider request failed', classify_failure(exc)) from None

    async def stream(self, request):
        try:
            payload = anthropic_request(request, self.model)
            payload['stream'] = True
            async with timed_http_stream(self.client.stream('POST','https://api.anthropic.com/v1/messages',headers={'x-api-key':self.api_key,'anthropic-version':'2023-06-01'},json=payload,timeout=60)) as response:
                if response.is_error:
                    raise _provider_http_error('anthropic', response, 'stream', parse_body=False)
                async with asyncio.timeout(60):
                    async for event in anthropic_events(response):
                        yield event
        except (httpx.TimeoutException, TimeoutError):
            raise ProviderTimeout('Provider deadline exceeded', Failure('timeout', True)) from None
        except ProviderError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise ProviderError('Provider stream failed', classify_failure(exc)) from None


class GeminiProvider:
    def __init__(self, client: httpx.AsyncClient, api_key: str, model: str):
        if not re.fullmatch(r'[A-Za-z0-9._-]+', model):
            raise ValueError('Invalid configured model')
        self.client, self.api_key, self.model = client, api_key, model

    async def complete(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await timed_http(self.client.post(
                f'https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent',
                headers={'x-goog-api-key': self.api_key}, json=gemini_request(request), timeout=30.0))
            if response.is_error:
                raise _provider_http_error('gemini', response, 'complete')
            return gemini_response(response.json(), self.model)
        except httpx.TimeoutException:
            raise ProviderTimeout('Provider deadline exceeded', Failure('timeout', True)) from None
        except ProviderError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise ProviderError('Provider request failed', classify_failure(exc)) from None

    async def stream(self, request):
        try:
            async with timed_http_stream(self.client.stream('POST',f'https://generativelanguage.googleapis.com/v1beta/models/{self.model}:streamGenerateContent?alt=sse',headers={'x-goog-api-key':self.api_key},json=gemini_request(request),timeout=60)) as response:
                if response.is_error:
                    raise _provider_http_error('gemini', response, 'stream', parse_body=False)
                async with asyncio.timeout(60):
                    async for event in gemini_events(response):
                        yield event
        except (httpx.TimeoutException, TimeoutError):
            raise ProviderTimeout('Provider deadline exceeded', Failure('timeout', True)) from None
        except ProviderError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise ProviderError('Provider stream failed', classify_failure(exc)) from None


class GroqProvider:
    """Groq's OpenAI-compatible chat API, with bounded native HTTP transport."""

    endpoint = 'https://api.groq.com/openai/v1/chat/completions'

    def __init__(self, client: httpx.AsyncClient, api_key: str, model: str):
        if not re.fullmatch(r'[A-Za-z0-9._/-]{1,128}', model) or '..' in model:
            raise ValueError('Invalid configured model')
        self.client, self.api_key, self.model = client, api_key, model

    def _payload(self, request, *, stream=False):
        payload = dict(request)
        payload['model'] = self.model
        payload.pop('stream_options', None)
        if stream:
            payload['stream'] = True
            # Needed for authoritative provider usage and budget settlement.
            payload['stream_options'] = {'include_usage': True}
        else:
            payload['stream'] = False
        return payload

    @staticmethod
    def _normalize(response):
        if not isinstance(response, dict) or not isinstance(response.get('choices'), list) or not response['choices']:
            raise ValueError('invalid response')
        model = response.get('model')
        completion_id = response.get('id')
        validate_provider_model(model)
        validate_provider_id(completion_id)
        choice = response['choices'][0]
        message = choice.get('message')
        reason = {'stop': 'stop', 'length': 'length', 'tool_calls': 'tool_calls',
                  'function_call': 'tool_calls', 'content_filter': 'content_filter'}.get(choice.get('finish_reason'))
        if choice.get('index', 0) != 0 or not isinstance(message, dict) or reason is None:
            raise ValueError('invalid response')
        calls = []
        for call in message.get('tool_calls') or []:
            validate_provider_id(call.get('id'))
            function = call.get('function') or {}
            name, arguments = function.get('name'), function.get('arguments')
            if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name) or not isinstance(arguments, str):
                raise ValueError('invalid tool call')
            calls.append({'id': call['id'], 'type': 'function',
                          'function': {'name': name, 'arguments': arguments}})
        if calls and reason == 'stop':
            reason = 'tool_calls'
        normalized_message = {'role': 'assistant', 'content': message.get('content')}
        if calls:
            normalized_message['tool_calls'] = calls
        usage = response.get('usage')
        if not isinstance(usage, dict):
            raise ValueError('missing provider usage')
        prompt, completion, total = (usage.get('prompt_tokens'), usage.get('completion_tokens'), usage.get('total_tokens'))
        if any(type(value) is not int or value < 0 for value in (prompt, completion, total)) or total != prompt + completion:
            raise ValueError('invalid provider usage')
        normalized_usage = {'prompt_tokens': prompt, 'completion_tokens': completion, 'total_tokens': total}
        details = usage.get('prompt_tokens_details')
        if isinstance(details, dict) and type(details.get('cached_tokens')) is int and details['cached_tokens'] >= 0:
            normalized_usage['prompt_tokens_details'] = {'cached_tokens': details['cached_tokens']}
        return {'id': completion_id, 'object': 'chat.completion', 'model': model,
                'choices': [{'index': 0, 'message': normalized_message, 'finish_reason': reason}],
                'usage': normalized_usage}

    async def complete(self, request):
        try:
            response = await timed_http(self.client.post(self.endpoint,
                headers={'Authorization': 'Bearer ' + self.api_key}, json=self._payload(request), timeout=30.0))
            if response.is_error:
                raise _provider_http_error('groq', response, 'complete')
            return self._normalize(response.json())
        except httpx.TimeoutException:
            raise ProviderTimeout('Provider deadline exceeded', Failure('timeout', True)) from None
        except ProviderError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise ProviderError('Provider request failed', classify_failure(exc)) from None

    async def stream(self, request):
        try:
            async with timed_http_stream(self.client.stream('POST', self.endpoint,
                    headers={'Authorization': 'Bearer ' + self.api_key},
                    json=self._payload(request, stream=True), timeout=60.0)) as response:
                if response.is_error:
                    raise _provider_http_error('groq', response, 'stream', parse_body=False)
                async with asyncio.timeout(60):
                    async for event in groq_events(response):
                        yield event
        except (httpx.TimeoutException, TimeoutError):
            raise ProviderTimeout('Provider deadline exceeded', Failure('timeout', True)) from None
        except ProviderError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise ProviderError('Provider stream failed', classify_failure(exc)) from None
