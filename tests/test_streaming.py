import httpx
import pytest
from apps.gateway.providers import AnthropicProvider, GeminiProvider, GroqProvider, ProviderError
import json
def sse(items):
    return "".join("data: "+json.dumps(item)+"\n\n" for item in items)

@pytest.mark.asyncio
async def test_anthropic_tool_fragments():
    frames=[
        {'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3}}},
        {'type':'content_block_start','index':0,'content_block':{'type':'tool_use','id':'call_test','name':'lookup','input':{}}},
        {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':'{"id":'}},
        {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':'1}'}},
        {'type':'message_delta','delta':{'stop_reason':'tool_use'},'usage':{'output_tokens':2}},
        {'type':'message_stop'}]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,text=sse(frames)))) as client:
        provider=AnthropicProvider(client,'synthetic-key','test')
        events=[event async for event in provider.stream({'messages':[{'role':'user','content':'synthetic'}]})]
    calls=[delta['tool_calls'][0] for delta,_,_ in events if 'tool_calls' in delta]
    assert calls[0]['id']=='call_test'
    assert ''.join(call['function'].get('arguments','') for call in calls)=='{"id":1}'
    assert events[-1][1]=='tool_calls'


@pytest.mark.asyncio
async def test_anthropic_stream_retains_cache_write_breakdown():
    frames=[
        {'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3,
            'cache_read_input_tokens':10,'cache_creation_input_tokens':5,
            'cache_creation':{'ephemeral_5m_input_tokens':4,'ephemeral_1h_input_tokens':1}}}},
        {'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':{'output_tokens':2}},
        {'type':'message_stop'}]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,text=sse(frames)))) as client:
        provider=AnthropicProvider(client,'synthetic-key','test')
        events=[event async for event in provider.stream({'messages':[{'role':'user','content':'synthetic'}]})]
    assert events[-1][2]['prompt_tokens_details']=={'cached_tokens':10,'cache_write_tokens':5,
        'cache_write_5m_tokens':4,'cache_write_1h_tokens':1}


@pytest.mark.asyncio
async def test_groq_stream_preserves_id_tool_argument_fragments_finish_and_usage():
    frames = [
        {'id':'chatcmpl_groq_test','model':'openai/gpt-oss-20b','choices':[{'index':0,'delta':{
            'role':'assistant','tool_calls':[{'index':0,'id':'call_groq_test','type':'function',
            'function':{'name':'lookup','arguments':''}}]},'finish_reason':None}]},
        {'id':'chatcmpl_groq_test','model':'openai/gpt-oss-20b','choices':[{'index':0,'delta':{
            'tool_calls':[{'index':0,'function':{'arguments':'{"id":'}}]},'finish_reason':None}]},
        {'id':'chatcmpl_groq_test','model':'openai/gpt-oss-20b','choices':[{'index':0,'delta':{
            'tool_calls':[{'index':0,'function':{'arguments':'1}'}}]},'finish_reason':None}]},
        {'id':'chatcmpl_groq_test','model':'openai/gpt-oss-20b','choices':[{'index':0,'delta':{},'finish_reason':'tool_calls'}]},
        {'id':'chatcmpl_groq_test','model':'openai/gpt-oss-20b','choices':[],
         'usage':{'prompt_tokens':10,'completion_tokens':4,'total_tokens':14,
                  'prompt_tokens_details':{'cached_tokens':3}}},
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r:httpx.Response(200,text=sse(frames)+'data: [DONE]\n\n',
                                    headers={'content-type':'text/event-stream'}))) as client:
        provider = GroqProvider(client, 'synthetic-key', 'openai/gpt-oss-20b')
        events = [event async for event in provider.stream({'messages':[{'role':'user','content':'synthetic'}]})]
    calls = [delta['tool_calls'][0] for delta, _, _ in events if delta.get('tool_calls')]
    assert calls[0]['id'] == 'call_groq_test'
    assert ''.join(call['function'].get('arguments','') for call in calls) == '{"id":1}'
    assert events[-1][1] == 'tool_calls'
    assert events[-1][2] == {'prompt_tokens':10,'completion_tokens':4,'total_tokens':14,
                              'prompt_tokens_details':{'cached_tokens':3}}


@pytest.mark.asyncio
async def test_groq_stream_requires_usage_and_rejects_malformed_frame():
    text = sse([{'id':'chatcmpl_g','model':'openai/gpt-oss-20b','choices':[
        {'index':0,'delta':{'content':'ok'},'finish_reason':'stop'}]}]) + 'data: [DONE]\n\n'
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r:httpx.Response(200,text=text,headers={'content-type':'text/event-stream'}))) as client:
        provider = GroqProvider(client, 'synthetic-key', 'openai/gpt-oss-20b')
        with pytest.raises(ProviderError):
            _ = [event async for event in provider.stream({'messages':[{'role':'user','content':'synthetic'}]})]
