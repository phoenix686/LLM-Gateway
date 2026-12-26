"""Bounded guard for the gateway's Anthropic outbound HTTP transport."""
import asyncio
import json

import httpx


_NETWORK_FACTORY = object()


class RefundBoundary(httpx.AsyncBaseTransport):
    """Enforce an Anthropic-only, four-call maximum at the outbound boundary."""

    def __init__(self, transport, *, model='test-anthropic', provider_key=None, _network_factory=None):
        if _network_factory is _NETWORK_FACTORY:
            if type(transport) is not httpx.AsyncHTTPTransport or model != 'claude-haiku-5-5':
                raise TypeError('Invalid approved network transport')
        elif not isinstance(transport, httpx.MockTransport) or model not in ('test-anthropic', 'claude-haiku-5-5'):
            raise TypeError('Only an in-process mock provider is permitted')
        self.transport = transport
        self.model = model
        self.provider_key = provider_key
        self.lock = asyncio.Lock()
        self.total = 0
        self.scenario_calls = 0
        self.counts = 0
        self.stopped = False

    @classmethod
    def for_approved_network(cls, *, provider_key):
        """Construct only after a separate owner approval; never called by the mock rehearsal."""
        if not isinstance(provider_key, str) or not provider_key or len(provider_key) > 512:
            raise ValueError('Provider credential unavailable')
        return cls(httpx.AsyncHTTPTransport(retries=0, trust_env=False), model='claude-haiku-5-5',
                   provider_key=provider_key, _network_factory=_NETWORK_FACTORY)

    def next_scenario(self):
        if self.stopped or self.lock.locked():
            raise RuntimeError('Rehearsal unavailable')
        self.scenario_calls = 0

    async def handle_async_request(self, request):
        async with self.lock:
            try:
                if (self.stopped or self.total >= 4 or self.scenario_calls >= 2
                        or request.method != 'POST'
                        or str(request.url) != 'https://api.anthropic.com/v1/messages'):
                    raise ValueError('Rehearsal scope exceeded')
                body = json.loads(await request.aread())
                allowed = {'model', 'messages', 'system', 'tools', 'tool_choice', 'thinking', 'max_tokens'}
                if (not isinstance(body, dict) or set(body) - allowed
                        or body.get('model') != self.model or body.get('max_tokens') != 128
                        or not isinstance(body.get('messages'), list)):
                    raise ValueError('Unexpected provider request')
                if self.provider_key is not None:
                    request.headers['x-api-key'] = self.provider_key
                count_body = {key: value for key, value in body.items() if key != 'max_tokens'}
                headers = {}
                for name in ('x-api-key', 'anthropic-version'):
                    if name in request.headers:
                        headers[name] = request.headers[name]
                count = httpx.Request('POST', 'https://api.anthropic.com/v1/messages/count_tokens',
                                      headers=headers, json=count_body, extensions={'timeout': {
                                          'connect': 5, 'read': 15, 'write': 15, 'pool': 5}})
                self.counts += 1
                count_response = await self.transport.handle_async_request(count)
                if count_response.status_code != 200:
                    raise ValueError('Token count unavailable')
                count_data = json.loads(await count_response.aread())
                if not isinstance(count_data, dict):
                    raise ValueError('Invalid token count')
                tokens = count_data.get('input_tokens')
                if type(tokens) is not int or not 0 <= tokens <= 1024:
                    raise ValueError('Token count exceeded')
                self.total += 1
                self.scenario_calls += 1
                response = await self.transport.handle_async_request(request)
                if response.status_code != 200:
                    raise ValueError('Provider outcome uncertain')
                result = json.loads(await response.aread())
                if not isinstance(result, dict) or result.get('model') != self.model:
                    raise ValueError('Provider model uncertain')
                content = result.get('content')
                if (not isinstance(result.get('id'), str) or not isinstance(content, list) or not content
                        or result.get('stop_reason') not in ('end_turn', 'tool_use')
                        or any(not isinstance(item, dict) or item.get('type') not in ('text', 'tool_use')
                               for item in content)
                        or (result['stop_reason'] == 'tool_use') != any(
                            item['type'] == 'tool_use' for item in content)):
                    raise ValueError('Provider response uncertain')
                usage = result.get('usage', {})
                if (not isinstance(usage, dict) or type(usage.get('input_tokens')) is not int
                        or type(usage.get('output_tokens')) is not int
                        or type(usage.get('cache_read_input_tokens', 0)) is not int
                        or type(usage.get('cache_creation_input_tokens', 0)) is not int
                        or min(usage['input_tokens'], usage.get('cache_read_input_tokens', 0),
                               usage.get('cache_creation_input_tokens', 0)) < 0
                        or usage['input_tokens'] + usage.get('cache_read_input_tokens', 0)
                            + usage.get('cache_creation_input_tokens', 0) > 1024
                        or not 0 <= usage['output_tokens'] <= 128):
                    raise ValueError('Provider usage uncertain')
                return response
            except BaseException:
                self.stopped = True
                raise

    async def aclose(self):
        await self.transport.aclose()


class MockBoundary(RefundBoundary):
    """Rehearsal variant that cannot construct a network transport."""

    @classmethod
    def for_approved_network(cls):
        raise TypeError('Mock rehearsals cannot use the network')
