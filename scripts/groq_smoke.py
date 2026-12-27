"""Bounded direct Groq adapter smoke using only synthetic prompts.

The input bound is a conservative gateway byte estimate because Groq does not
provide the token-count endpoint used by the Anthropic smoke. It is not a
provider tokenizer guarantee. Run only with RUN_REAL_PROVIDERS=1 after approval.
"""
import asyncio
import json
import os
import sys

import httpx

from apps.gateway.catalog import conservative_input_tokens
from apps.gateway.providers import GroqProvider

MODEL = 'openai/gpt-oss-20b'
MAX_INPUT_ESTIMATE = 1024
MAX_OUTPUT = 128
TOOLS = [{"type": "function", "function": {
    "name": "lookup", "description": "Look up a synthetic record",
    "parameters": {"type": "object", "properties": {"id": {"type": "integer"}},
                   "required": ["id"]},
}}]


class LimitedTransport(httpx.AsyncBaseTransport):
    def __init__(self, key):
        self.network = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        self.key = key
        self.calls = 0
        self.input_estimate = 0

    async def handle_async_request(self, request):
        if request.method != 'POST' or str(request.url) != GroqProvider.endpoint:
            raise ValueError('Unexpected destination')
        data = json.loads(await request.aread())
        if (self.calls >= 6 or data.get('model') != MODEL or data.get('max_tokens') != MAX_OUTPUT
                or data.get('tools') and len(data['tools']) != 1):
            raise ValueError('Approved limits exceeded')
        estimated = conservative_input_tokens(data)
        if not 1 <= estimated <= MAX_INPUT_ESTIMATE:
            raise ValueError('Approved input estimate exceeded')
        self.input_estimate += estimated
        self.calls += 1
        request.headers['Authorization'] = 'Bearer ' + self.key
        response = await self.network.handle_async_request(request)
        if response.status_code >= 400:
            print(f'Generation {self.calls} failed (HTTP {response.status_code})')
        return response

    async def aclose(self):
        await self.network.aclose()


async def run():
    key = os.getenv('GROQ_API_KEY', '').strip()
    if not key:
        print('Missing GROQ_API_KEY; no provider requests made')
        return 2
    if os.getenv('RUN_REAL_PROVIDERS') != '1':
        print('Real provider test disabled; no provider requests made')
        return 2
    transport = LimitedTransport(key)
    usage = []

    async def complete(adapter, label, messages, **options):
        result = await adapter.complete({'messages': messages, 'max_tokens': MAX_OUTPUT, **options})
        choice = result['choices'][0]
        usage.append(result['usage'])
        print(f'{label}: {choice["finish_reason"]}, usage={result["usage"]}')
        return choice

    async def stream(adapter, label, messages, **options):
        text, calls, finish, final_usage = [], {}, None, None
        async for delta, reason, current_usage in adapter.stream(
                {'messages': messages, 'max_tokens': MAX_OUTPUT, **options}):
            if delta.get('content'):
                text.append(delta['content'])
            for call in delta.get('tool_calls', []):
                entry = calls.setdefault(call['index'], {'type': 'function', 'function': {'arguments': ''}})
                if call.get('id'):
                    entry['id'] = call['id']
                function = call.get('function', {})
                if function.get('name'):
                    entry['function']['name'] = function['name']
                entry['function']['arguments'] += function.get('arguments', '')
            if reason:
                finish, final_usage = reason, current_usage
        if not finish or final_usage is None:
            raise ValueError('Missing stream finish or usage')
        usage.append(final_usage)
        print(f'{label}: {finish}, usage={final_usage}')
        return {'finish_reason': finish, 'message': {'role': 'assistant',
            'content': ''.join(text) or None, 'tool_calls': list(calls.values())}}

    def followup(choice):
        if choice['finish_reason'] != 'tool_calls':
            raise ValueError('Expected tool call')
        calls = choice['message']['tool_calls']
        if len(calls) != 1 or calls[0]['function']['name'] != 'lookup':
            raise ValueError('Unexpected tool call')
        if json.loads(calls[0]['function']['arguments']) != {'id': 1}:
            raise ValueError('Unexpected tool arguments')
        return [*tool_messages, choice['message'], {'role': 'tool',
                'tool_call_id': calls[0]['id'], 'content': 'The synthetic record is blue.'}]

    text_messages = [{'role': 'user', 'content': 'Reply with the word hello.'}]
    tool_messages = [{'role': 'user', 'content': 'Call lookup exactly once with id 1, then answer from the synthetic result.'}]
    try:
        async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(30, connect=5)) as client:
            adapter = GroqProvider(client, key, MODEL)
            assert (await complete(adapter, 'Nonstream text', text_messages))['message']['content']
            assert (await stream(adapter, 'Stream text', text_messages))['message']['content']
            choice = await complete(adapter, 'Nonstream tool', tool_messages, tools=TOOLS, tool_choice='auto')
            assert (await complete(adapter, 'Nonstream tool result', followup(choice), tools=TOOLS,
                                   tool_choice='auto'))['message']['content']
            choice = await stream(adapter, 'Stream tool', tool_messages, tools=TOOLS, tool_choice='auto')
            assert (await stream(adapter, 'Stream tool result', followup(choice), tools=TOOLS,
                                 tool_choice='auto'))['message']['content']
    except Exception as exc:
        print(f'Smoke test stopped: {type(exc).__name__}')
        return 1
    finally:
        prompt = sum(item['prompt_tokens'] for item in usage)
        completion = sum(item['completion_tokens'] for item in usage)
        print(f'Generation attempts: {transport.calls}; conservative input estimate: {transport.input_estimate}; '
              f'reported input: {prompt}; reported output: {completion}')
    return 0


if __name__ == '__main__':
    sys.exit(asyncio.run(run()))
