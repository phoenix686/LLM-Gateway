"""Native provider HTTP transports; callers must enforce gateway safety policy."""
import re
import asyncio
from .streaming import anthropic_events, gemini_events
from .resilience import Failure, classify_failure
from typing import Any, Protocol, AsyncIterator
import httpx
from .translation import anthropic_request, anthropic_response, gemini_request, gemini_response
from packages.common.timing import timed_http, timed_http_stream


class ProviderError(Exception):
    """Safe provider failure with no upstream response body or credentials."""

    def __init__(self, message, failure=None):
        super().__init__(message)
        self.failure = failure or Failure("invalid_response", False)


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
            response.raise_for_status()
            return anthropic_response(response.json())
        except httpx.TimeoutException:
            raise ProviderTimeout('Provider deadline exceeded', Failure('timeout', True)) from None
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise ProviderError('Provider request failed', classify_failure(exc)) from None

    async def stream(self, request):
        try:
            payload = anthropic_request(request, self.model)
            payload['stream'] = True
            async with timed_http_stream(self.client.stream('POST','https://api.anthropic.com/v1/messages',headers={'x-api-key':self.api_key,'anthropic-version':'2023-06-01'},json=payload,timeout=60)) as response:
                response.raise_for_status()
                async with asyncio.timeout(60):
                    async for event in anthropic_events(response):
                        yield event
        except (httpx.TimeoutException, TimeoutError):
            raise ProviderTimeout('Provider deadline exceeded', Failure('timeout', True)) from None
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
            response.raise_for_status()
            return gemini_response(response.json(), self.model)
        except httpx.TimeoutException:
            raise ProviderTimeout('Provider deadline exceeded', Failure('timeout', True)) from None
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise ProviderError('Provider request failed', classify_failure(exc)) from None

    async def stream(self, request):
        try:
            async with timed_http_stream(self.client.stream('POST',f'https://generativelanguage.googleapis.com/v1beta/models/{self.model}:streamGenerateContent?alt=sse',headers={'x-goog-api-key':self.api_key},json=gemini_request(request),timeout=60)) as response:
                response.raise_for_status()
                async with asyncio.timeout(60):
                    async for event in gemini_events(response):
                        yield event
        except (httpx.TimeoutException, TimeoutError):
            raise ProviderTimeout('Provider deadline exceeded', Failure('timeout', True)) from None
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise ProviderError('Provider stream failed', classify_failure(exc)) from None
