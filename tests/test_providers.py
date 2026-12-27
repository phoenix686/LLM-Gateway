import unittest
import httpx
from apps.gateway.providers import AnthropicProvider, GeminiProvider, GroqProvider, ProviderError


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

    def test_gemini_http_error_logs_only_validated_reason_code(self):
        private_text = 'synthetic private provider detail'
        client = FakeClient({'error': {
            'code': 400,
            'message': private_text,
            'status': 'INVALID_ARGUMENT',
            'details': [{'reason': 'API_KEY_INVALID', 'metadata': {'secret': private_text}}],
        }}, 400)
        with self.assertLogs('tomato.provider', level='WARNING') as captured:
            with self.assertRaises(ProviderError) as caught:
                run_immediate(GeminiProvider(client, 'synthetic-key', 'test').complete(
                    {'messages': [{'role': 'user', 'content': 'synthetic request'}]}))
        self.assertEqual(caught.exception.provider, 'gemini')
        self.assertEqual(caught.exception.upstream_status, 400)
        self.assertEqual(caught.exception.reason_code, 'API_KEY_INVALID')
        self.assertEqual(str(caught.exception), 'Provider request failed')
        self.assertIn('provider=gemini upstream_status=400 reason_code=API_KEY_INVALID operation=complete',
                      captured.output[0])
        self.assertNotIn(private_text, captured.output[0])
        self.assertNotIn('synthetic request', captured.output[0])

    def test_gemini_http_error_uses_generic_code_for_untrusted_reason(self):
        private_text = 'provider response should not be logged'
        client = FakeClient({'error': {
            'message': private_text,
            'details': [{'reason': private_text}],
        }}, 400)
        with self.assertLogs('tomato.provider', level='WARNING') as captured:
            with self.assertRaises(ProviderError) as caught:
                run_immediate(GeminiProvider(client, 'synthetic-key', 'test').complete(
                    {'messages': [{'role': 'user', 'content': 'synthetic request'}]}))
        self.assertEqual(caught.exception.reason_code, 'UNCLASSIFIED')
        self.assertNotIn(private_text, captured.output[0])

    def test_model_cannot_change_gemini_url(self):
        with self.assertRaises(ValueError):
            GeminiProvider(None, 'synthetic-key', '../../other')

    def test_groq_openai_compatible_http_and_tool_result_round_trip(self):
        client = FakeClient({'id':'chatcmpl_test','model':'openai/gpt-oss-20b','choices':[
            {'index':0,'message':{'role':'assistant','content':None,'tool_calls':[
                {'id':'call_test','type':'function','function':{'name':'lookup','arguments':'{"id":1}'}}]},
             'finish_reason':'tool_calls'}],
            'usage':{'prompt_tokens':12,'completion_tokens':4,'total_tokens':16}})
        result = run_immediate(GroqProvider(client, 'synthetic-key', 'openai/gpt-oss-20b').complete({
            'model':'requested-alias', 'messages':[{'role':'assistant','content':None,'tool_calls':[
                {'id':'call_test','type':'function','function':{'name':'lookup','arguments':'{"id":1}'}}]},
                {'role':'tool','tool_call_id':'call_test','content':'{"ok":true}'}]}))
        self.assertEqual(client.last[0], 'https://api.groq.com/openai/v1/chat/completions')
        self.assertEqual(client.last[1]['headers']['Authorization'], 'Bearer synthetic-key')
        payload = client.last[1]['json']
        self.assertEqual(payload['model'], 'openai/gpt-oss-20b')
        self.assertEqual(payload['messages'][1]['tool_call_id'], 'call_test')
        self.assertEqual(result['choices'][0]['message']['tool_calls'][0]['id'], 'call_test')
        self.assertEqual(result['usage']['total_tokens'], 16)

    def test_groq_http_error_does_not_log_provider_prose(self):
        private_text = 'synthetic private provider detail'
        client = FakeClient({'error': {'message':private_text,'code':'rate_limit_exceeded'}}, 429)
        with self.assertLogs('tomato.provider', level='WARNING') as captured:
            with self.assertRaises(ProviderError) as caught:
                run_immediate(GroqProvider(client, 'synthetic-key', 'openai/gpt-oss-20b').complete(
                    {'messages':[{'role':'user','content':'synthetic'}]}))
        self.assertEqual(caught.exception.provider, 'groq')
        self.assertEqual(caught.exception.reason_code, 'RATE_LIMIT_EXCEEDED')
        self.assertNotIn(private_text, captured.output[0])

    def test_groq_model_id_is_fixed_to_configured_url(self):
        with self.assertRaises(ValueError):
            GroqProvider(None, 'synthetic-key', '../other')
