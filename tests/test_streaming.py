import httpx
import pytest
from apps.gateway.providers import AnthropicProvider, GeminiProvider, ProviderError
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
