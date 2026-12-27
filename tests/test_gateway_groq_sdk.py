"""OpenAI SDK acceptance coverage for Groq at the gateway/provider boundary."""
import json
import os

import httpx
import pytest
from openai import AsyncOpenAI
from apps.gateway.main import create_app

pytestmark = pytest.mark.asyncio

MODEL = 'test-groq'


def frame(value):
    return 'data: ' + json.dumps(value) + '\n\n'


def groq_handler(request):
    body = json.loads(request.content)
    assert request.url.host == 'api.groq.com'
    assert body['model'] == MODEL
    if body.get('stream'):
        events = [
            {'id':'chatcmpl-upstream','model':MODEL,'choices':[{'index':0,'delta':{'role':'assistant'},'finish_reason':None}]},
            {'id':'chatcmpl-upstream','model':MODEL,'choices':[{'index':0,'delta':{'content':'hello'},'finish_reason':None}]},
            {'id':'chatcmpl-upstream','model':MODEL,'choices':[{'index':0,'delta':{},'finish_reason':'stop'}]},
            {'id':'chatcmpl-upstream','model':MODEL,'choices':[],
             'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}},
        ]
        return httpx.Response(200, text=''.join(frame(event) for event in events) + 'data: [DONE]\n\n',
                              headers={'content-type':'text/event-stream'})
    is_tool_result = any(message['role'] == 'tool' for message in body['messages'])
    is_tool_request = bool(body.get('tools')) and not is_tool_result
    message = ({'role':'assistant','content':None,'tool_calls':[{'id':'call_gateway_groq',
               'type':'function','function':{'name':'lookup','arguments':'{"id":7}'}}]} if is_tool_request
               else {'role':'assistant','content':'hello'})
    return httpx.Response(200, json={'id':'chatcmpl-upstream','object':'chat.completion','model':MODEL,
        'choices':[{'index':0,'message':message,'finish_reason':'tool_calls' if is_tool_request else 'stop'}],
        'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}})


@pytest.fixture
def app(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('local PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    return create_app(upstream_transport=httpx.MockTransport(groq_handler), synthetic_models={'groq': MODEL})


async def client_for(app):
    async with app.router.lifespan_context(app):
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway-test')
        response = await http.post('/api/eval/team')
        assert response.status_code == 200
        sdk = AsyncOpenAI(base_url='http://gateway-test/v1', api_key=response.json()['api_key'],
                          http_client=http, max_retries=0)
        try:
            yield sdk, http
        finally:
            await sdk.close()
            await http.aclose()


@pytest.mark.asyncio
async def test_groq_openai_sdk_nonstream_and_incremental_stream(app):
    async for sdk, _ in client_for(app):
        result = await sdk.chat.completions.create(model=MODEL,
            messages=[{'role':'user','content':'synthetic'}])
        assert result.choices[0].message.content == 'hello'
        assert result.usage.total_tokens == 5
        stream = await sdk.chat.completions.create(model=MODEL,
            messages=[{'role':'user','content':'synthetic'}], stream=True,
            stream_options={'include_usage':True})
        chunks = [chunk async for chunk in stream]
        assert ''.join(chunk.choices[0].delta.content or '' for chunk in chunks if chunk.choices) == 'hello'
        assert len({chunk.id for chunk in chunks}) == 1
        assert chunks[-2].choices[0].finish_reason == 'stop'
        assert chunks[-1].usage.total_tokens == 5


@pytest.mark.asyncio
async def test_groq_openai_sdk_tool_call_and_tool_result_round_trip(app):
    async for sdk, _ in client_for(app):
        tools = [{'type':'function','function':{'name':'lookup','parameters':{'type':'object',
                 'properties':{'id':{'type':'integer'}}}}}]
        messages = [{'role':'user','content':'look up synthetic order'}]
        first = await sdk.chat.completions.create(model=MODEL, messages=messages, tools=tools)
        call = first.choices[0].message.tool_calls[0]
        assert call.id == 'call_gateway_groq'
        assert json.loads(call.function.arguments) == {'id':7}
        messages.extend([{'role':'assistant','content':None,'tool_calls':[call.model_dump(exclude_none=True)]},
                         {'role':'tool','tool_call_id':call.id,'content':'synthetic result'}])
        final = await sdk.chat.completions.create(model=MODEL, messages=messages, tools=tools)
        assert final.choices[0].message.content == 'hello'
        assert final.usage.total_tokens == 5
