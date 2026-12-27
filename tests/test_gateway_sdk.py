import json
import os
import time
from types import SimpleNamespace
import httpx
import pytest
from openai import AsyncOpenAI
from sqlalchemy import text
from uuid import uuid4
from apps.gateway.main import create_app
from apps.gateway.keys import key_digest

pytestmark = pytest.mark.asyncio

def sse(items):
    return ''.join('data: '+json.dumps(item)+'\n\n' for item in items)

def upstream(request):
    data=json.loads(request.content)
    anthropic=request.url.host=='api.anthropic.com'
    groq=request.url.host=='api.groq.com'
    stream=bool(data.get('stream'))
    if anthropic:
        if stream:
            events=[{'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3}}},
                    {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'hel'}},
                    {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'lo'}},
                    {'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':{'output_tokens':2}},
                    {'type':'message_stop'}]
            return httpx.Response(200,text=sse(events),headers={'content-type':'text/event-stream'})
        return httpx.Response(200,json={'id':'msg_test','model':'test-anthropic','content':[{'type':'text','text':'hello'}],'stop_reason':'end_turn','usage':{'input_tokens':3,'output_tokens':2}})
    if groq:
        if stream:
            events=[{'id':'chatcmpl_test','model':'test-groq','choices':[{'index':0,'delta':{'role':'assistant'},'finish_reason':None}]},
                    {'id':'chatcmpl_test','model':'test-groq','choices':[{'index':0,'delta':{'content':'hel'},'finish_reason':None}]},
                    {'id':'chatcmpl_test','model':'test-groq','choices':[{'index':0,'delta':{'content':'lo'},'finish_reason':None}]},
                    {'id':'chatcmpl_test','model':'test-groq','choices':[{'index':0,'delta':{},'finish_reason':'stop'}]},
                    {'id':'chatcmpl_test','model':'test-groq','choices':[], 'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}}]
            return httpx.Response(200,text=sse(events)+'data: [DONE]\n\n',headers={'content-type':'text/event-stream'})
        return httpx.Response(200,json={'id':'chatcmpl_test','model':'test-groq','choices':[{'index':0,'message':{'role':'assistant','content':'hello'},'finish_reason':'stop'}], 'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}})
    raise AssertionError('Unexpected synthetic upstream host')

async def test_gateway_sdk(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('local PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','true')
    app=create_app(upstream_transport=httpx.MockTransport(upstream),synthetic_models={'anthropic':'test-anthropic','groq':'test-groq'})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as http:
            assert (await http.get('/api/eval/providers')).json()=={'providers':['anthropic','groq']}
            response=await http.post('/api/eval/team')
            assert response.status_code==200
            key=response.json()['api_key']
            messages=[{'role':'user','content':'synthetic'}]
            async with AsyncOpenAI(base_url='http://test/v1',api_key=key,http_client=http,max_retries=0) as sdk:
                for model in ('auto','test-groq'):
                    result=await sdk.chat.completions.create(model=model,messages=messages)
                    assert result.choices[0].message.content=='hello'
                    assert result.usage.total_tokens==5
                    stream=await sdk.chat.completions.create(model=model,messages=messages,stream=True,stream_options={'include_usage':True})
                    chunks=[chunk async for chunk in stream]
                    assert ''.join(c.choices[0].delta.content or '' for c in chunks if c.choices)=='hello'
                    assert len({c.id for c in chunks})==1
                    assert chunks[-1].usage.total_tokens==5
                    assert chunks[-2].choices[0].finish_reason=='stop'
                async with app.state.engine.begin() as conn:
                    await conn.execute(text('UPDATE team_keys SET revoked_at=CURRENT_TIMESTAMP WHERE digest=:digest'),{'digest':key_digest(key)})
                response=await http.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},json={'model':'auto','messages':messages})
                assert response.status_code==401
def tool_upstream(request):
    data=json.loads(request.content)
    anthropic=request.url.host=='api.anthropic.com'
    if 'tool_result' in json.dumps(data) or any(message['role']=='tool' for message in data['messages']):
        return upstream(request)
    if anthropic:
        return httpx.Response(200,json={'id':'msg_tool','model':'test-anthropic','content':[{'type':'tool_use','id':'call_test','name':'lookup','input':{'id':1}}],'stop_reason':'tool_use','usage':{'input_tokens':3,'output_tokens':2}})
    return httpx.Response(200,json={'id':'chatcmpl_tool','model':'test-groq','choices':[{'index':0,
        'message':{'role':'assistant','content':None,'tool_calls':[{'id':'call_test','type':'function',
        'function':{'name':'lookup','arguments':'{"id":1}'}}]},'finish_reason':'tool_calls'}],
        'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}})

@pytest.mark.parametrize('model',['test-anthropic','test-groq'])
async def test_tool_round_trip(monkeypatch,model):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('local PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','true')
    app=create_app(upstream_transport=httpx.MockTransport(tool_upstream),synthetic_models={'anthropic':'test-anthropic','groq':'test-groq'})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as http:
            key=(await http.post('/api/eval/team',json={})).json()['api_key']
            messages=[{'role':'user','content':'lookup synthetic id'}]
            tools=[{'type':'function','function':{'name':'lookup','parameters':{'type':'object','properties':{'id':{'type':'integer'}}}}}]
            async with AsyncOpenAI(base_url='http://test/v1',api_key=key,http_client=http,max_retries=0) as sdk:
                result=await sdk.chat.completions.create(model=model,messages=messages,tools=tools)
                call=result.choices[0].message.tool_calls[0]
                assert json.loads(call.function.arguments)=={'id':1}
                assert result.choices[0].finish_reason=='tool_calls'
                messages.append({'role':'assistant','content':None,'tool_calls':[call.model_dump(exclude_none=True)]})
                messages.append({'role':'tool','tool_call_id':call.id,'content':'found'})
                final=await sdk.chat.completions.create(model=model,messages=messages,tools=tools)
                assert final.choices[0].message.content=='hello'
async def test_disabled_hooks_and_invalid_requests(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('local infrastructure required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','false')
    calls=[]
    def handler(request):
        calls.append(request)
        return upstream(request)
    app=create_app(upstream_transport=httpx.MockTransport(handler),synthetic_models={'anthropic':'test-anthropic'})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            assert (await client.get('/api/eval/providers')).status_code==404
            assert (await client.post('/api/eval/team')).status_code==404
            valid={'model':'auto','messages':[{'role':'user','content':'synthetic'}]}
            assert (await client.post('/v1/chat/completions',json=valid)).status_code==401
            valid['n']=2
            response=await client.post('/v1/chat/completions',json=valid)
            assert response.status_code==400
            assert response.json()['error']['code']=='invalid_request_error'
            assert not calls


async def test_evaluator_team_issuance_limit(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('local PostgreSQL and Redis required')
    import apps.gateway.main as main
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    monkeypatch.setenv('TEST_TEAM_CREATION_RPM', '1')
    monkeypatch.setattr(main, 'time', SimpleNamespace(time=lambda: 123456780, monotonic=time.monotonic))
    app = create_app(upstream_transport=httpx.MockTransport(upstream),
                     synthetic_models={'anthropic': 'test-anthropic'})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            assert (await client.post('/api/eval/team')).status_code == 200
            response = await client.post('/api/eval/team')
            assert response.status_code == 429
            assert response.json()['error']['code'] == 'rate_limit_exceeded'


async def test_authenticated_invalid_request_counts_toward_key_rate(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('local PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    calls = []
    app = create_app(upstream_transport=httpx.MockTransport(lambda request: calls.append(request) or upstream(request)),
                     synthetic_models={'anthropic': 'test-anthropic'})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            key = (await client.post('/api/eval/team', json={'rpm': 1})).json()['api_key']
            headers = {'Authorization': 'Bearer ' + key}
            body = {'model': 'auto', 'messages': [{'role': 'user', 'content': 'synthetic'}], 'n': 2}
            invalid = await client.post('/v1/chat/completions', headers=headers, json=body)
            assert invalid.status_code == 400
            body.pop('n')
            limited = await client.post('/v1/chat/completions', headers=headers, json=body)
            assert limited.status_code == 429 and limited.json()['error']['code'] == 'rate_limit_exceeded'
            second_key = (await client.post('/api/eval/team', json={'rpm': 1})).json()['api_key']
            second_headers = {'Authorization': 'Bearer ' + second_key, 'Content-Type': 'application/json'}
            malformed = await client.post('/v1/chat/completions', headers=second_headers, content='{"model":')
            assert malformed.status_code == 400
            assert (await client.post('/v1/chat/completions', headers=second_headers, json=body)).status_code == 429
            assert not calls
@pytest.mark.parametrize('model',['test-anthropic','test-groq'])
async def test_streamed_tool_round_trip(monkeypatch,model):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('local infrastructure required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','true')
    def handler(request):
        data=json.loads(request.content)
        if 'tool_result' in json.dumps(data) or any(message['role']=='tool' for message in data['messages']):
            return upstream(request)
        if request.url.host=='api.anthropic.com':
            frames=[{'type':'message_start','message':{'model':'test-anthropic','usage':{'input_tokens':3}}},
                {'type':'content_block_start','index':0,'content_block':{'type':'tool_use','id':'call_test','name':'lookup','input':{}}},
                {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':'{"id":'}},
                {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':'1}'}},
                {'type':'message_delta','delta':{'stop_reason':'tool_use'},'usage':{'output_tokens':2}},
                {'type':'message_stop'}]
        else:
            frames=[{'id':'chatcmpl_tool','model':'test-groq','choices':[{'index':0,'delta':{'role':'assistant',
                'tool_calls':[{'index':0,'id':'call_test','type':'function','function':{'name':'lookup','arguments':''}}]},'finish_reason':None}]},
                {'id':'chatcmpl_tool','model':'test-groq','choices':[{'index':0,'delta':{'tool_calls':[{'index':0,
                'function':{'arguments':'{"id":'}}]},'finish_reason':None}]},
                {'id':'chatcmpl_tool','model':'test-groq','choices':[{'index':0,'delta':{'tool_calls':[{'index':0,
                'function':{'arguments':'1}'}}]},'finish_reason':None}]},
                {'id':'chatcmpl_tool','model':'test-groq','choices':[{'index':0,'delta':{},'finish_reason':'tool_calls'}]},
                {'id':'chatcmpl_tool','model':'test-groq','choices':[], 'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}}]
            return httpx.Response(200,text=sse(frames)+'data: [DONE]\n\n',headers={'content-type':'text/event-stream'})
        return httpx.Response(200,text=sse(frames),headers={'content-type':'text/event-stream'})
    app=create_app(upstream_transport=httpx.MockTransport(handler),synthetic_models={'anthropic':'test-anthropic','groq':'test-groq'})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as http:
            key=(await http.post('/api/eval/team')).json()['api_key']
            async with AsyncOpenAI(base_url='http://test/v1',api_key=key,http_client=http,max_retries=0) as sdk:
                messages=[{'role':'user','content':'lookup synthetic id'}]
                tools=[{'type':'function','function':{'name':'lookup','parameters':{'type':'object'}}}]
                stream=await sdk.chat.completions.create(model=model,messages=messages,tools=tools,stream=True)
                chunks=[c async for c in stream]
                calls=[call for c in chunks for choice in c.choices for call in choice.delta.tool_calls or []]
                args=''.join(call.function.arguments or '' for call in calls)
                assert json.loads(args)=={'id':1}
                assert chunks[-1].choices[0].finish_reason=='tool_calls'
                messages.extend([{'role':'assistant','content':None,'tool_calls':[{'type':'function','id':calls[0].id,'function':{'name':calls[0].function.name,'arguments':args}}]},{'role':'tool','tool_call_id':calls[0].id,'content':'found'}])
                final=await sdk.chat.completions.create(model=model,messages=messages,tools=tools)
                assert final.choices[0].message.content=='hello'

async def test_team_policy_isolation_and_persistence(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('local infrastructure required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','true')
    make_app=lambda:create_app(upstream_transport=httpx.MockTransport(upstream),synthetic_models={'anthropic':'test-anthropic','groq':'test-groq'})
    app=make_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as http:
            first=(await http.post('/api/eval/team',json={'rpm':60,'budget_inr':100})).json()['api_key']
            second=(await http.post('/api/eval/team')).json()['api_key']
            assert first!=second
        async with app.state.engine.begin() as conn:
            team=(await conn.execute(text('SELECT team_id FROM team_keys WHERE digest=:digest'),{'digest':key_digest(second)})).scalar_one()
            await conn.execute(text("""
                    INSERT INTO policies (id,team_id,version,primary_model_id,allowed_models,strategy)
                    VALUES (:id,:team,2,'test-groq',CAST(:allowed AS JSON),'cheapest')
                    """), {'id':uuid4(),'team':team,'allowed':json.dumps(['test-groq'])})
            settings=(await conn.execute(text('SELECT rpm,budget_inr FROM teams JOIN team_keys ON teams.id=team_keys.team_id WHERE digest=:digest'),{'digest':key_digest(first)})).one()
            assert settings.rpm==60 and settings.budget_inr==100
    restarted=make_app()
    async with restarted.router.lifespan_context(restarted):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted),base_url='http://test') as http:
            payload={'model':'unknown-name','messages':[{'role':'user','content':'synthetic'}]}
            for key,expected in ((first,'anthropic'),(second,'groq')):
                response=await http.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},json=payload)
                assert response.status_code==200
                assert response.headers['X-Tomato-Provider']==expected

async def test_exact_evaluator_contract_and_persistence(monkeypatch):
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("local PostgreSQL and Redis required")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    monkeypatch.setenv("TEST_DEFAULT_BUDGET_INR", "73")
    app = create_app(upstream_transport=httpx.MockTransport(upstream),
                     synthetic_models={"anthropic": "test-anthropic", "groq": "test-groq"})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/eval/providers")
            assert response.status_code == 200
            assert response.json() == {"providers": ["anthropic", "groq"]}
            issued = []
            for body in (None, {}, {"rpm": 0, "budget_inr": 0, "blocked_topics": ["synthetic"]}):
                response = await client.post("/api/eval/team", **({} if body is None else {"json": body}))
                assert response.status_code == 200
                assert set(response.json()) == {"api_key"}
                issued.append(response.json()["api_key"])
            assert len(set(issued)) == 3
            async with app.state.engine.connect() as conn:
                for index, key in enumerate(issued):
                    record = (await conn.execute(text(
                        "SELECT t.rpm,t.budget_inr,t.blocked_topics FROM teams t "
                        "JOIN team_keys k ON k.team_id=t.id WHERE k.digest=:digest"
                    ), {"digest": key_digest(key)})).one()
                    if index < 2:
                        assert record.rpm == 60 and record.budget_inr == 73
                    else:
                        assert record.rpm == 0 and record.budget_inr == 0
                        assert record.blocked_topics == ["synthetic"]
                ids = (await conn.execute(text(
                    "SELECT count(DISTINCT team_id) FROM team_keys WHERE digest IN (:a,:b,:c)"
                ), dict(zip(("a", "b", "c"), map(key_digest, issued))))).scalar_one()
                assert ids == 3
            for index, key in enumerate(issued):
                response = await client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + key},
                    json={"model":"auto", "messages":[{"role":"user", "content":"synthetic"}]})
                assert response.status_code == (429 if index == 2 else 200)
