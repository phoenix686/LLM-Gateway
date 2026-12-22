import unittest
from apps.gateway.translation import anthropic_request, anthropic_response, gemini_request, gemini_response

class TranslationTests(unittest.TestCase):
    def setUp(self):
        self.request = {'model': 'auto', 'messages': [{'role': 'system', 'content': 'Be concise.'},
            {'role': 'user', 'content': 'Check it.'}, {'role': 'assistant', 'content': None,
            'tool_calls': [{'id': 'call_1', 'type': 'function', 'function': {'name': 'lookup', 'arguments': '{"id":1}'}}]},
            {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'found'}],
            'tools': [{'type': 'function', 'function': {'name': 'lookup', 'parameters': {'type': 'object'}}}], 'tool_choice': 'required'}

    def test_anthropic_tool_loop_request(self):
        result = anthropic_request(self.request, 'test-model')
        self.assertEqual(result['system'], 'Be concise.')
        self.assertEqual(result['messages'][1]['content'][0]['input'], {'id': 1})
        self.assertEqual(result['messages'][2]['content'][0]['tool_use_id'], 'call_1')
        self.assertEqual(result['tool_choice'], {'type': 'any'})

    def test_anthropic_response(self):
        result = anthropic_response({'id': 'msg_1', 'model': 'test-model', 'content': [{'type': 'tool_use', 'id': 'call_1', 'name': 'lookup', 'input': {'id': 1}}], 'stop_reason': 'tool_use', 'usage': {'input_tokens': 3, 'output_tokens': 4}})
        self.assertEqual(result['choices'][0]['finish_reason'], 'tool_calls')
        self.assertEqual(result['choices'][0]['message']['tool_calls'][0]['function']['arguments'], '{"id":1}')
        self.assertEqual(result['usage']['total_tokens'], 7)

    def test_gemini_tool_loop_request(self):
        result = gemini_request(self.request)
        self.assertEqual(result['contents'][1]['parts'][0]['functionCall']['args'], {'id': 1})
        self.assertEqual(result['contents'][2]['parts'][0]['functionResponse']['name'], 'lookup')
        self.assertEqual(result['toolConfig']['functionCallingConfig']['mode'], 'ANY')

    def test_gemini_response(self):
        result = gemini_response({'modelVersion':'test-model','candidates': [{'content': {'parts': [{'functionCall': {'name': 'lookup', 'args': {'id': 1}}}]}, 'finishReason': 'STOP'}], 'usageMetadata': {'promptTokenCount': 3, 'candidatesTokenCount': 4, 'totalTokenCount': 7}}, 'test-model')
        self.assertEqual(result['choices'][0]['finish_reason'], 'tool_calls')
        self.assertEqual(result['usage']['total_tokens'], 7)
        self.assertEqual(result['choices'][0]['message']['tool_calls'][0]['function']['name'], 'lookup')

    def test_unknown_tool_result_rejected(self):
        with self.assertRaises(ValueError):
            gemini_request({'messages': [{'role': 'tool', 'tool_call_id': 'missing', 'content': 'x'}]})

if __name__ == '__main__':
    unittest.main()

def test_anthropic_signed_reasoning_is_not_silently_discarded():
    from apps.gateway.translation import anthropic_response
    import pytest
    with pytest.raises(ValueError, match="unsupported signed conversation state"):
        anthropic_response({"content":[{"type":"thinking","thinking":"synthetic","signature":"synthetic"}]})
