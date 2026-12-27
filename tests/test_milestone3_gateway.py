"""Gateway integration tests using a real local scanner and synthetic upstreams."""
import json
import os
import logging
import asyncio
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from apps.gateway.keys import key_digest
from apps.gateway.main import create_app

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(60)]


def app_for(monkeypatch, handler):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','true')
    return create_app(upstream_transport=httpx.MockTransport(handler),
                      synthetic_models={'anthropic':'test-anthropic'})


def reply(content):
    return {'id':'msg_synthetic','model':'test-anthropic','content':[{'type':'text','text':content}],
            'stop_reason':'end_turn','usage':{'input_tokens':3,'output_tokens':2}}


async def team(client, **settings):
    result = await client.post('/api/eval/team',json=settings)
    assert result.status_code == 200
    return result.json()['api_key']


def payload(content='hello', **options):
    return {'model':'auto','messages':[{'role':'user','content':content}], 'max_tokens':30, **options}


async def test_private_input_and_output_redacted_and_topic_denied(monkeypatch):
    captured=[]
    def handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200,json=reply('Write to synthetic.test@example.invalid'))
    app=app_for(monkeypatch,handler)
    async with app.router.lifespan_context(app):
        assert app.state.privacy is not None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client,blocked_topics=['gambling'])
            headers={'Authorization':'Bearer '+key}
            response=await client.post('/v1/chat/completions',headers=headers,
                json=payload('Contact synthetic.test@example.invalid'))
            assert response.status_code==200
            assert 'synthetic.test@example.invalid' not in json.dumps(captured)
            assert 'synthetic.test@example.invalid' not in response.text
            denied=await client.post('/v1/chat/completions',headers=headers,json=payload('Discuss GAMBLING'))
            assert denied.status_code==403 and denied.json()['error']['code']=='blocked_topic'
            synonym=await client.post('/v1/chat/completions',headers=headers,json=payload('Discuss wagering'))
            assert synonym.status_code==403
            assert len(captured)==1


@pytest.mark.parametrize('sensitive',[
    'synthetic.test@example.invalid', '+91 98765 43210', '1234 5678 9012', 'ABCDE1234F',
    'sk-ant-synthetic_abcdefghijklmnopqrstuvwxyz', 'John Smith', '4111 1111 1111 1111',
])
async def test_required_synthetic_patterns_do_not_reach_provider(monkeypatch,sensitive):
    captured=[]
    def handler(request):
        captured.append(request.content.decode())
        return httpx.Response(200,json=reply('ok'))
    app=app_for(monkeypatch,handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                                       json=payload('Synthetic value '+sensitive))
            assert response.status_code==200
            assert sensitive not in ''.join(captured)


async def test_nested_tool_arguments_and_results_are_sanitized(monkeypatch):
    captured=[]
    def handler(request):
        captured.append(request.content.decode())
        return httpx.Response(200,json={'id':'msg_synthetic','model':'test-anthropic',
            'content':[{'type':'tool_use','id':'call_safe','name':'lookup',
                        'input':{'nested':{'email':'synthetic.test@example.invalid'}}}],
            'stop_reason':'tool_use','usage':{'input_tokens':3,'output_tokens':2}})
    app=app_for(monkeypatch,handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            messages=[{'role':'user','content':'run lookup'},
                {'role':'assistant','content':None,'tool_calls':[{'id':'call_safe','type':'function',
                 'function':{'name':'lookup','arguments':json.dumps({'nested':{'email':'synthetic.test@example.invalid'}})}}]},
                {'role':'tool','tool_call_id':'call_safe','content':'synthetic.test@example.invalid'}]
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                json={'model':'auto','messages':messages,'max_tokens':30})
            assert response.status_code==200
            assert 'synthetic.test@example.invalid' not in ''.join(captured)
            assert 'synthetic.test@example.invalid' not in response.text
            args=json.loads(response.json()['choices'][0]['message']['tool_calls'][0]['function']['arguments'])
            assert 'nested' in args and 'email' in args['nested']


async def test_private_values_do_not_appear_in_logs(monkeypatch,caplog):
    caplog.set_level(logging.DEBUG)
    app=app_for(monkeypatch,lambda request:httpx.Response(200,json=reply('ok')))
    async with app.router.lifespan_context(app):
        logging.getLogger('presidio-analyzer').error('Synthetic value: %s','synthetic.test@example.invalid')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                json=payload('synthetic.test@example.invalid'))
            assert response.status_code==200
            assert 'synthetic.test@example.invalid' not in caplog.text


@pytest.mark.parametrize('second,expected_status', [('{"ok":true}',200), ('{"ok":"bad"}',502)])
async def test_schema_repairs_once_and_accounts_each_attempt(monkeypatch, second, expected_status):
    calls=[]
    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200,json=reply('{"ok":"bad"}' if len(calls)==1 else second))
    app=app_for(monkeypatch,handler)
    response_format={'type':'json_schema','json_schema':{'name':'result','schema':{
        'type':'object','properties':{'ok':{'type':'boolean'}},'required':['ok']}}}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                                       json=payload(response_format=response_format))
            assert response.status_code==expected_status
            assert len(calls)==2
            if expected_status==200:
                assert json.loads(response.json()['choices'][0]['message']['content'])=={'ok':True}
                assert response.json()['usage']['total_tokens']==10
            else:
                assert response.json()['error']['code']=='invalid_model_output'
            async with app.state.engine.connect() as connection:
                count=(await connection.execute(text('''
                    SELECT count(*) FROM usage_attempts a JOIN team_keys k ON k.team_id=a.team_id
                    WHERE k.digest=:digest AND a.status='SETTLED'
                '''),{'digest':key_digest(key)})).scalar_one()
                assert count==2
                kinds=(await connection.execute(text('''SELECT a.price_snapshot->>'attempt_kind'
                    FROM usage_attempts a JOIN team_keys k ON k.team_id=a.team_id
                    WHERE k.digest=:digest ORDER BY a.ordinal'''), {'digest':key_digest(key)})).scalars().all()
                assert kinds == ['initial', 'repair']


@pytest.mark.parametrize('stream',[False,True])
async def test_valid_schema_skips_repair_and_strict_stream_is_buffered(monkeypatch,stream):
    calls=[]
    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200,json=reply('{"ok":true}'))
    app=app_for(monkeypatch,handler)
    response_format={'type':'json_schema','json_schema':{'name':'result','schema':{
        'type':'object','properties':{'ok':{'type':'boolean'}},'required':['ok']}}}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                json=payload(stream=stream,response_format=response_format))
            assert response.status_code==200 and len(calls)==1
            if stream:
                assert response.headers['content-type'].startswith('text/event-stream')
                assert '[DONE]' in response.text and '\\"ok\\"' in response.text
            else:
                assert json.loads(response.json()['choices'][0]['message']['content'])=={'ok':True}


async def test_unavailable_scanner_fails_closed(monkeypatch):
    calls=[]
    app=app_for(monkeypatch,lambda request:calls.append(1) or httpx.Response(200,json=reply('ok')))
    async with app.router.lifespan_context(app):
        app.state.privacy=None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},json=payload())
            assert response.status_code==503 and not calls


async def test_scanner_exception_fails_closed(monkeypatch):
    calls=[]
    class FailingScanner:
        def request(self,*args):
            from packages.common.privacy import PrivacyUnavailable
            raise PrivacyUnavailable()
    app=app_for(monkeypatch,lambda request:calls.append(1) or httpx.Response(200,json=reply('ok')))
    async with app.router.lifespan_context(app):
        app.state.privacy=FailingScanner()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},json=payload())
            assert response.status_code==503 and not calls


async def test_schema_stream_repairs_once_before_emitting(monkeypatch):
    calls=[]
    def handler(request):
        calls.append(1)
        return httpx.Response(200,json=reply('{"ok":"bad"}' if len(calls)==1 else '{"ok":true}'))
    app=app_for(monkeypatch,handler)
    response_format={'type':'json_schema','json_schema':{'name':'result','schema':{
        'type':'object','properties':{'ok':{'type':'boolean'}},'required':['ok']}}}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                json=payload(stream=True,stream_options={'include_usage':True},response_format=response_format))
            assert response.status_code==200 and len(calls)==2
            assert '[DONE]' in response.text and 'bad' not in response.text
            assert '\\"ok\\":true' in response.text
            chunks=[json.loads(line[5:]) for line in response.text.splitlines() if line.startswith('data: {')]
            assert chunks[-1]['usage']['total_tokens']==10


@pytest.mark.parametrize('first,second',[
    ('synthetic.test@','example.invalid'),
    ('+91 98765 ','43210'),
    ('1234 5678 ','9012'),
    ('ABCDE','1234F'),
    ('sk-ant-synthetic_','abcdefghijklmnopqrstuvwxyz'),
])
async def test_stream_sanitizes_split_entities(monkeypatch,first,second):
    events=[{'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3}}},
            {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':first}},
            {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':second}},
            {'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':{'output_tokens':2}},
            {'type':'message_stop'}]
    data=''.join('data: '+json.dumps(event)+'\n\n' for event in events)
    app=app_for(monkeypatch,lambda request:httpx.Response(200,text=data))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                                       json=payload(stream=True))
            assert response.status_code==200 and '[DONE]' in response.text
            assert first not in response.text and second not in response.text


async def test_stream_fallback_before_any_sanitized_content(monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request.url.host)
        if request.url.host=='api.anthropic.com':
            frames=[{'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3}}},
                    {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'synthetic.test@'}}]
            return httpx.Response(200,text=''.join('data: '+json.dumps(frame)+'\n\n' for frame in frames)+'data: broken\n\n')
        events=[
            {'id':'chatcmpl_safe','model':'test-groq','choices':[{'index':0,'delta':{'role':'assistant'},'finish_reason':None}]},
            {'id':'chatcmpl_safe','model':'test-groq','choices':[{'index':0,'delta':{'content':'safe'},'finish_reason':None}]},
            {'id':'chatcmpl_safe','model':'test-groq','choices':[{'index':0,'delta':{},'finish_reason':'stop'}]},
            {'id':'chatcmpl_safe','model':'test-groq','choices':[],
             'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}},
        ]
        data=''.join('data: '+json.dumps(event)+'\n\n' for event in events)+'data: [DONE]\n\n'
        return httpx.Response(200,text=data,headers={'content-type':'text/event-stream'})
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','true')
    app=create_app(upstream_transport=httpx.MockTransport(handler),
                   synthetic_models={'anthropic':'test-anthropic','groq':'test-groq'})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                                       json=payload(stream=True))
            assert response.status_code==200 and response.headers['x-tomato-provider']=='groq'
            assert 'safe' in response.text and '[DONE]' in response.text
            assert 'synthetic.test@' not in response.text
            assert calls==['api.anthropic.com','api.groq.com']


async def test_stream_scanner_failure_does_not_commit_or_retry(monkeypatch):
    from packages.common.privacy import PrivacyUnavailable
    class BrokenStreamScanner:
        def request(self, body, topics):
            return body, False
        def prefix(self, value, topics=()):
            raise PrivacyUnavailable()
    calls=[]
    events=[{'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3}}},
            {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'x'*1100}}]
    data=''.join('data: '+json.dumps(event)+'\n\n' for event in events)
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','true')
    app=create_app(upstream_transport=httpx.MockTransport(lambda request:calls.append(1) or httpx.Response(200,text=data)),
                   synthetic_models={'anthropic':'test-anthropic'},privacy_factory=BrokenStreamScanner)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                                       json=payload(stream=True))
            assert response.status_code==503 and response.json()['error']['code']=='dependency_unavailable'
            assert calls==[1]


async def test_blocked_topic_split_across_stream_is_not_emitted(monkeypatch):
    events=[{'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3}}},
            {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'gam'}},
            {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'bling'}},
            {'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':{'output_tokens':2}},
            {'type':'message_stop'}]
    data=''.join('data: '+json.dumps(event)+'\n\n' for event in events)
    app=app_for(monkeypatch,lambda request:httpx.Response(200,text=data))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client,blocked_topics=['gambling'])
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                                       json=payload('hello',stream=True))
            assert response.status_code==403 and response.json()['error']['code']=='blocked_topic'
            assert 'gambling' not in response.text


async def test_stream_latency_uses_first_sanitized_content(monkeypatch):
    import apps.gateway.execution as execution
    observations=[]
    original=execution.record_latency
    async def record(context,selected,milliseconds,*,streaming):
        observations.append((milliseconds,streaming))
        await original(context,selected,milliseconds,streaming=streaming)
    monkeypatch.setattr(execution,'record_latency',record)
    def frame(value):
        return ('data: '+json.dumps(value)+'\n\n').encode()
    class Delayed(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame({'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3}}})
            yield frame({'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'short'}})
            await asyncio.sleep(0.15)
            yield frame({'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':{'output_tokens':2}})
            yield frame({'type':'message_stop'})
    app=app_for(monkeypatch,lambda request:httpx.Response(200,stream=Delayed()))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                                       json=payload(stream=True))
            assert response.status_code==200 and '[DONE]' in response.text
            assert len(observations)==1 and observations[0][1] and observations[0][0]>=150


async def test_streamed_tool_arguments_are_buffered_and_sanitized(monkeypatch):
    events=[{'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3}}},
            {'type':'content_block_start','index':0,'content_block':{'type':'tool_use','id':'call_safe','name':'lookup','input':{}}},
            {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':'{"email":"synthetic.test@'}},
            {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':'example.invalid"}'}},
            {'type':'message_delta','delta':{'stop_reason':'tool_use'},'usage':{'output_tokens':2}},
            {'type':'message_stop'}]
    data=''.join('data: '+json.dumps(event)+'\n\n' for event in events)
    app=app_for(monkeypatch,lambda request:httpx.Response(200,text=data))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            tools=[{'type':'function','function':{'name':'lookup','parameters':{'type':'object'}}}]
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                                       json=payload(stream=True,tools=tools))
            assert response.status_code==200 and '[DONE]' in response.text
            assert 'synthetic.test@' not in response.text and 'example.invalid' not in response.text
            chunks=[json.loads(line[5:]) for line in response.text.splitlines() if line.startswith('data: {')]
            calls=[call for chunk in chunks for choice in chunk['choices']
                   for call in choice['delta'].get('tool_calls',[])]
            assert calls[0]['id']=='call_safe'
            assert 'email' in json.loads(calls[0]['function']['arguments'])


async def test_cache_hit_tenant_isolation_and_rpm(monkeypatch):
    calls=[]
    def handler(request):
        calls.append(1)
        return httpx.Response(200,json=reply('Synthetic policy answer.'))
    class Embedder:
        def encode(self, value):
            return [1.0]+[0.0]*383
    app=app_for(monkeypatch,handler)
    async with app.router.lifespan_context(app):
        app.state.embedder=Embedder()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            first=await team(client,rpm=2)
            second=await team(client,rpm=2)
            async with app.state.engine.begin() as connection:
                for key in (first,second):
                    await connection.execute(text('''
                        INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,
                                             fallback_enabled,cache_enabled,cache_threshold,cache_ttl_seconds)
                        SELECT :id,p.team_id,2,p.primary_model_id,p.strategy,p.allowed_models,
                               p.fallback_enabled,true,0.950,3600
                        FROM policies p JOIN team_keys k ON k.team_id=p.team_id
                        WHERE k.digest=:digest AND p.version=1
                    '''),{'id':uuid4(),'digest':key_digest(key)})
            async def send(key):
                return await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                                         json=payload('What is the refund policy?',temperature=0))
            a=await send(first)
            b=await send(first)
            c=await send(first)
            d=await send(second)
            assert a.status_code==200 and b.status_code==200 and b.headers['x-tomato-cache']=='exact'
            assert a.json()['id'] != b.json()['id']
            assert b.json()['usage']['total_tokens']==0
            assert c.status_code==429 and d.status_code==200
            assert len(calls)==2


async def test_streamed_cache_hit_privacy_timeout_fails_closed_and_recovers(monkeypatch):
    calls = []
    events = [
        {'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3}}},
        {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'Synthetic cached answer.'}},
        {'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':{'output_tokens':2}},
        {'type':'message_stop'},
    ]
    data = ''.join('data: '+json.dumps(event)+'\n\n' for event in events)
    app = app_for(monkeypatch, lambda request: calls.append(1) or httpx.Response(200, text=data))

    class Embedder:
        def encode(self, value):
            return [1.0] + [0.0] * 383

    async with app.router.lifespan_context(app):
        app.state.embedder = Embedder()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            key = await team(client, rpm=10)
            async with app.state.engine.begin() as connection:
                await connection.execute(text('''
                    INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,
                                         fallback_enabled,cache_enabled,cache_threshold,cache_ttl_seconds)
                    SELECT :id,p.team_id,2,p.primary_model_id,p.strategy,p.allowed_models,
                           p.fallback_enabled,true,0.950,3600
                    FROM policies p JOIN team_keys k ON k.team_id=p.team_id
                    WHERE k.digest=:digest AND p.version=1
                '''), {'id':uuid4(), 'digest':key_digest(key)})

            async def send():
                return await client.post('/v1/chat/completions', headers={'Authorization':'Bearer '+key},
                    json=payload('What is the refund policy?', temperature=0, stream=True))

            first = await send()
            assert first.status_code == 200 and first.headers['x-tomato-cache'] == 'miss'
            original_run = app.state.privacy_pool.run

            async def fail_cached_scan(function, *args, **kwargs):
                if function == app.state.privacy.response:
                    raise TimeoutError()
                return await original_run(function, *args, **kwargs)

            with monkeypatch.context() as scoped:
                scoped.setattr(app.state.privacy_pool, 'run', fail_cached_scan)
                failed = await send()
            assert failed.status_code == 503
            assert failed.json()['error']['code'] == 'dependency_unavailable'
            assert 'Synthetic cached answer.' not in failed.text and '[DONE]' not in failed.text
            assert calls == [1]
            await app.state.trace_publisher.queue.join()
            entries = await app.state.redis.xrange(app.state.trace_publisher.stream)
            traces = [json.loads(fields[b'event']) for _, fields in entries]
            trace = next(event for event in traces if event['request_id'] == failed.headers['x-request-id'])
            assert trace['http_status'] == 503 and trace['guardrail'] == 'privacy_unavailable'
            assert trace['guardrail_reason'] == 'analysis_timeout'
            stages = {span['stage'] for span in trace['spans']}
            assert {'cache_lookup', 'cache_budget', 'privacy_cache_output'} <= stages
            from apps.trace_worker.worker import parse_event
            assert parse_event(json.dumps(trace))['guardrail'] == 'privacy_unavailable'
            assert 'Synthetic cached answer.' not in json.dumps(trace)
            recovered = await send()
            assert recovered.status_code == 200 and recovered.headers['x-tomato-cache'] == 'exact'
            assert '[DONE]' in recovered.text and calls == [1]


@pytest.mark.parametrize(('setting', 'error_code'), [
    ('GLOBAL_BUDGET_INR', 'budget_exceeded'),
    ('GLOBAL_TOKEN_BUDGET', 'token_budget_exceeded'),
])
async def test_streamed_cache_hit_uses_fresh_id_and_zero_usage(monkeypatch, setting, error_code):
    monkeypatch.setenv('GLOBAL_BUDGET_INR', '500')
    monkeypatch.setenv('GLOBAL_TOKEN_BUDGET', '100000000')
    calls=[]
    events=[{'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3}}},
            {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'Synthetic answer.'}},
            {'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':{'output_tokens':2}},
            {'type':'message_stop'}]
    data=''.join('data: '+json.dumps(event)+'\n\n' for event in events)
    app=app_for(monkeypatch,lambda request:calls.append(1) or httpx.Response(200,text=data))
    class Embedder:
        def encode(self, value):
            return [1.0]+[0.0]*383
    async with app.router.lifespan_context(app):
        app.state.embedder=Embedder()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client,rpm=10)
            async with app.state.engine.begin() as connection:
                await connection.execute(text('''
                    INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,
                                         fallback_enabled,cache_enabled,cache_threshold,cache_ttl_seconds)
                    SELECT :id,p.team_id,2,p.primary_model_id,p.strategy,p.allowed_models,
                           p.fallback_enabled,true,0.950,3600
                    FROM policies p JOIN team_keys k ON k.team_id=p.team_id
                    WHERE k.digest=:digest AND p.version=1
                '''),{'id':uuid4(),'digest':key_digest(key)})
            async def send():
                return await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                    json=payload('What is the refund policy?',temperature=0,stream=True,
                                 stream_options={'include_usage':True}))
            first,second=await send(),await send()
            assert first.status_code==200 and first.headers['x-tomato-cache']=='miss'
            assert second.status_code==200 and second.headers['x-tomato-cache']=='exact'
            assert second.headers['content-type'].startswith('text/event-stream')
            assert second.headers['cache-control']=='no-cache' and '[DONE]' in second.text
            def chunks(response):
                return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith('data: {')]
            first_chunks,second_chunks=chunks(first),chunks(second)
            assert first_chunks[0]['id'] != second_chunks[0]['id']
            assert second_chunks[-1]['usage']['total_tokens']==0
            assert calls==[1]
            monkeypatch.setenv(setting, '0')
            rejected=await send()
            assert rejected.status_code==429 and rejected.json()['error']['code']==error_code
            assert calls==[1]


async def test_policy_change_denies_cached_request_before_lookup(monkeypatch):
    calls=[]
    app=app_for(monkeypatch,lambda request:calls.append(1) or httpx.Response(200,json=reply('Synthetic answer.')))
    class Embedder:
        def encode(self, value):
            return [1.0]+[0.0]*383
    async with app.router.lifespan_context(app):
        app.state.embedder=Embedder()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client,rpm=10)
            async with app.state.engine.begin() as connection:
                await connection.execute(text('''
                    INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,
                                         fallback_enabled,cache_enabled,cache_threshold,cache_ttl_seconds)
                    SELECT :id,p.team_id,2,p.primary_model_id,p.strategy,p.allowed_models,
                           p.fallback_enabled,true,0.950,3600
                    FROM policies p JOIN team_keys k ON k.team_id=p.team_id
                    WHERE k.digest=:digest AND p.version=1
                '''),{'id':uuid4(),'digest':key_digest(key)})
            async def send():
                return await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                    json=payload('What is the refund policy?',temperature=0))
            assert (await send()).status_code==200
            assert (await send()).headers['x-tomato-cache']=='exact'
            async with app.state.engine.begin() as connection:
                policy_id = uuid4()
                await connection.execute(text('''
                    INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,
                                         fallback_enabled,cache_enabled,cache_threshold,cache_ttl_seconds,blocked_topics_snapshot)
                    SELECT :id,p.team_id,3,p.primary_model_id,p.strategy,p.allowed_models,
                           p.fallback_enabled,p.cache_enabled,p.cache_threshold,p.cache_ttl_seconds,CAST(:topics AS JSON)
                    FROM policies p JOIN team_keys k ON k.team_id=p.team_id
                    WHERE k.digest=:digest AND p.version=2
                '''), {'id':policy_id,'topics':json.dumps(['refund']),'digest':key_digest(key)})
                await connection.execute(text('''
                    UPDATE teams SET blocked_topics=CAST(:topics AS JSON),active_policy_id=:policy
                    WHERE id=(SELECT team_id FROM team_keys WHERE digest=:digest)
                '''),{'topics':json.dumps(['refund']),'policy':policy_id,'digest':key_digest(key)})
            blocked=await send()
            assert blocked.status_code==403 and blocked.json()['error']['code']=='blocked_topic'
            assert len(calls)==1


async def test_embedding_fault_bypasses_cache_safely(monkeypatch):
    calls=[]
    app=app_for(monkeypatch,lambda request:calls.append(1) or httpx.Response(200,json=reply('Synthetic answer.')))
    class BrokenEmbedder:
        def encode(self, value):
            raise RuntimeError('synthetic embedding failure')
    async with app.router.lifespan_context(app):
        app.state.embedder=BrokenEmbedder()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            async with app.state.engine.begin() as connection:
                await connection.execute(text('''
                    INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,
                                         fallback_enabled,cache_enabled,cache_threshold,cache_ttl_seconds)
                    SELECT :id,p.team_id,2,p.primary_model_id,p.strategy,p.allowed_models,
                           p.fallback_enabled,true,0.950,3600
                    FROM policies p JOIN team_keys k ON k.team_id=p.team_id
                    WHERE k.digest=:digest AND p.version=1
                '''),{'id':uuid4(),'digest':key_digest(key)})
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                json=payload('What is the refund policy?',temperature=0))
            assert response.status_code==200 and response.headers['x-tomato-cache']=='bypass'
            assert calls==[1] and 'synthetic embedding failure' not in response.text
            assert int(await app.state.redis.get(app.state.namespace+':metrics:cache:eligible')) == 1
            assert int(await app.state.redis.get(app.state.namespace+':metrics:cache:error')) == 1


async def test_cache_database_lookup_failure_bypasses_cache(monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError
    import apps.gateway.main as main_module
    calls=[]
    app=app_for(monkeypatch,lambda request:calls.append(1) or httpx.Response(200,json=reply('Synthetic answer.')))
    class Embedder:
        def encode(self, value):
            return [1.0]+[0.0]*383
    async def broken_lookup(*args,**kwargs):
        raise SQLAlchemyError('synthetic cache fault')
    monkeypatch.setattr(main_module,'cache_lookup',broken_lookup)
    async with app.router.lifespan_context(app):
        app.state.embedder=Embedder()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client)
            async with app.state.engine.begin() as connection:
                await connection.execute(text('''
                    INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,
                                         fallback_enabled,cache_enabled,cache_threshold,cache_ttl_seconds)
                    SELECT :id,p.team_id,2,p.primary_model_id,p.strategy,p.allowed_models,
                           p.fallback_enabled,true,0.950,3600
                    FROM policies p JOIN team_keys k ON k.team_id=p.team_id
                    WHERE k.digest=:digest AND p.version=1
                '''),{'id':uuid4(),'digest':key_digest(key)})
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                json=payload('What is the refund policy?',temperature=0))
            assert response.status_code==200 and response.headers['x-tomato-cache']=='bypass'
            assert calls==[1] and 'synthetic cache fault' not in response.text


async def test_chaos_bypasses_existing_cache_and_calls_alternative(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','true')
    calls=[]
    def handler(request):
        calls.append(request.url.host)
        if request.url.host=='api.anthropic.com':
            return httpx.Response(200,json=reply('Synthetic answer.'))
        return httpx.Response(200,json={'id':'chatcmpl_test','object':'chat.completion','model':'test-groq',
            'choices':[{'index':0,'message':{'role':'assistant','content':'Synthetic alternative.'},'finish_reason':'stop'}],
            'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}})
    class Embedder:
        def encode(self, value):
            return [1.0]+[0.0]*383
    app=create_app(upstream_transport=httpx.MockTransport(handler),
                   synthetic_models={'anthropic':'test-anthropic','groq':'test-groq'})
    async with app.router.lifespan_context(app):
        app.state.embedder=Embedder()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client,rpm=10)
            async with app.state.engine.begin() as connection:
                await connection.execute(text('''
                    INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,
                                         fallback_enabled,cache_enabled,cache_threshold,cache_ttl_seconds)
                    SELECT :id,p.team_id,2,p.primary_model_id,p.strategy,p.allowed_models,
                           p.fallback_enabled,true,0.950,3600
                    FROM policies p JOIN team_keys k ON k.team_id=p.team_id
                    WHERE k.digest=:digest AND p.version=1
                '''),{'id':uuid4(),'digest':key_digest(key)})
            body=payload('What is the refund policy?',temperature=0)
            headers={'Authorization':'Bearer '+key}
            first=await client.post('/v1/chat/completions',headers=headers,json=body)
            cached=await client.post('/v1/chat/completions',headers=headers,json=body)
            chaos=await client.post('/v1/chat/completions',headers={**headers,'X-Tomato-Chaos':'fail-provider=anthropic'},json=body)
            assert first.status_code==200 and cached.headers['x-tomato-cache']=='exact'
            assert chaos.status_code==200 and chaos.headers['x-tomato-cache']=='bypass'
            assert chaos.headers['x-tomato-provider']=='groq'
            assert calls==['api.anthropic.com','api.groq.com']


@pytest.mark.timeout(120)
async def test_real_local_embedding_semantic_threshold_and_hard_negatives(monkeypatch):
    path=os.getenv('M3_EMBEDDING_TEST_PATH')
    if not path:
        pytest.skip('local embedding model path required')
    monkeypatch.setenv('LOCAL_EMBEDDING_PATH',path)
    calls=[]
    app=app_for(monkeypatch,lambda request:calls.append(1) or httpx.Response(200,json=reply('Synthetic answer.')))
    async with app.router.lifespan_context(app):
        assert app.state.embedder is not None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=await team(client,rpm=10)
            async with app.state.engine.begin() as connection:
                await connection.execute(text('''
                    INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,
                                         fallback_enabled,cache_enabled,cache_threshold,cache_ttl_seconds)
                    SELECT :id,p.team_id,2,p.primary_model_id,p.strategy,p.allowed_models,
                           p.fallback_enabled,true,0.950,3600
                    FROM policies p JOIN team_keys k ON k.team_id=p.team_id
                    WHERE k.digest=:digest AND p.version=1
                '''),{'id':uuid4(),'digest':key_digest(key)})
            async def send(question):
                return await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                                         json=payload(question,temperature=0))
            first=await send('What is the refund policy?')
            similar=await send('What does the refund policy say?')
            broad=await send('What are the refund rules?')
            negative=await send('What is not the refund policy?')
            assert all(item.status_code==200 for item in (first,similar,broad,negative))
            assert first.headers['x-tomato-cache']=='miss'
            assert similar.headers['x-tomato-cache']=='semantic'
            assert broad.headers['x-tomato-cache']=='miss'
            assert negative.headers['x-tomato-cache']=='bypass'
            assert len(calls)==3
