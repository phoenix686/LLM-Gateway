import unittest
import httpx
from apps.gateway.providers import AnthropicProvider, GeminiProvider, ProviderError


def run_immediate(coroutine):
    # These fake clients do not suspend; no OS event loop is needed.
    try:
        coroutine.send(None)
    except StopIteration as done:
        return done.value
    raise AssertionError('Fake client unexpectedly suspended')


class FakeClient:
    def __init__(self, payload, status=200):
        self.payload, self.status, self.last = payload, status, None

    async def post(self, url, **kwargs):
        self.last = (url, kwargs)
        return httpx.Response(self.status, json=self.payload, request=httpx.Request('POST', url))


class ProviderTests(unittest.TestCase):
    def test_anthropic_native_http(self):
        client = FakeClient({'id': 'msg_test', 'model': 'test', 'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn', 'usage': {'input_tokens': 2, 'output_tokens': 1}})
        result = run_immediate(AnthropicProvider(client, 'synthetic-key', 'test').complete({'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(client.last[0], 'https://api.anthropic.com/v1/messages')
        self.assertEqual(client.last[1]['headers']['anthropic-version'], '2023-06-01')
        self.assertEqual(result['choices'][0]['message']['content'], 'ok')
        self.assertEqual(result['usage']['total_tokens'], 3)

    def test_gemini_native_http(self):
        client = FakeClient({'modelVersion':'test','candidates': [{'content': {'parts': [{'text': 'ok'}]}, 'finishReason': 'STOP'}], 'usageMetadata': {'promptTokenCount': 2, 'candidatesTokenCount': 1, 'totalTokenCount': 3}})
        result = run_immediate(GeminiProvider(client, 'synthetic-key', 'test').complete({'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(client.last[0], 'https://generativelanguage.googleapis.com/v1beta/models/test:generateContent')
        self.assertEqual(result['choices'][0]['message']['content'], 'ok')

    def test_upstream_error_body_not_exposed(self):
        client = FakeClient({'error': 'sensitive upstream content'}, 500)
        with self.assertRaises(ProviderError) as caught:
            run_immediate(AnthropicProvider(client, 'synthetic-key', 'test').complete({'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(str(caught.exception), 'Provider request failed')

    def test_model_cannot_change_gemini_url(self):
        with self.assertRaises(ValueError):
            GeminiProvider(None, 'synthetic-key', '../../other')
