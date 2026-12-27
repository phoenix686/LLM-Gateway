"""Safety guards for the disabled real-evaluation harness, with mock transports only."""
import httpx
import pytest
import os
from decimal import Decimal
from uuid import uuid4
from sqlalchemy import text

from scripts import milestone4_real_eval as harness
from apps.gateway.keys import issue_key, key_digest
from apps.gateway.main import create_app

pytestmark = pytest.mark.asyncio


async def test_harness_checks_team_and_global_budget_caps_separately():
    team = uuid4()
    limits = [{'team_id': None, 'limit_inr': Decimal('4')},
              {'team_id': team, 'limit_inr': Decimal('4.5')}]
    harness.verify_budget_period_caps(limits, team, Decimal('5'), Decimal('4'))
    harness.verify_budget_period_caps([], team, Decimal('5'), Decimal('4'))

    with pytest.raises(ValueError, match='approved cap'):
        harness.verify_budget_period_caps(
            [{'team_id': None, 'limit_inr': Decimal('4.1')},
             {'team_id': team, 'limit_inr': Decimal('4.5')}],
            team, Decimal('5'), Decimal('4'))

    with pytest.raises(ValueError, match='approved cap'):
        harness.verify_budget_period_caps(
            [{'team_id': None, 'limit_inr': Decimal('4')},
             {'team_id': team, 'limit_inr': Decimal('5.1')}],
            team, Decimal('5'), Decimal('4'))


async def test_real_evaluation_harness_is_disabled_without_opt_in(monkeypatch, capsys):
    monkeypatch.delenv('RUN_REAL_EVAL', raising=False)
    await harness.main()
    assert 'no provider requests made' in capsys.readouterr().out


async def test_real_evaluation_harness_requires_explicit_limits_before_network(monkeypatch):
    monkeypatch.setenv('RUN_REAL_EVAL', '1')
    monkeypatch.delenv('EVAL_RUN_ID', raising=False)
    with pytest.raises(RuntimeError, match='Explicit run, credentials, call ceiling and approved budget cap'):
        await harness.main()


@pytest.mark.parametrize('provider', ['anthropic', 'groq'])
async def test_harness_preflight_and_generation_limits_use_mock_http(monkeypatch, provider):
    monkeypatch.setattr(harness, 'MAX_PER_PROVIDER', 1)
    count_requests, generation_requests = [], []
    def count(request):
        count_requests.append(request.url.path)
        return httpx.Response(200, json={'input_tokens': 12})
    def generate(request):
        generation_requests.append(request.url.path)
        return httpx.Response(200, json={'synthetic': True})
    transport = harness.BoundedEvaluationTransport('synthetic-anthropic', 'synthetic-groq',
        counter_transport=httpx.MockTransport(count), generation_transport=httpx.MockTransport(generate))
    if provider == 'anthropic':
        url = 'https://api.anthropic.com/v1/messages'
        body = {'model': harness.ANTHROPIC, 'messages': [{'role': 'user', 'content': 'synthetic'}],
                'max_tokens': 512}
    else:
        url = 'https://api.groq.com/openai/v1/chat/completions'
        body = {'model': harness.GROQ, 'messages': [{'role': 'user', 'content': 'synthetic'}],
                'max_tokens': 512, 'stream': False}
    try:
        result = await transport.handle_async_request(httpx.Request('POST', url, json=body))
        assert result.status_code == 200
        assert transport.count_calls[provider] == (1 if provider == 'anthropic' else 0)
        assert transport.generation_calls[provider] == 1
        with pytest.raises(ValueError):
            await transport.handle_async_request(httpx.Request('POST', url, json=body))
        assert len(count_requests) == (1 if provider == 'anthropic' else 0)
        assert len(generation_requests) == 1
        with pytest.raises(ValueError):
            await transport.handle_async_request(httpx.Request('POST', 'https://unexpected.invalid/', json=body))
    finally:
        await transport.aclose()


async def test_harness_rejects_oversized_count_before_generation():
    generated = []
    def count(_request):
        return httpx.Response(200, json={'input_tokens': 1025})
    def generate(request):
        generated.append(request)
        return httpx.Response(200, json={})
    transport = harness.BoundedEvaluationTransport('synthetic', 'synthetic',
        counter_transport=httpx.MockTransport(count), generation_transport=httpx.MockTransport(generate))
    try:
        request = httpx.Request('POST', 'https://api.anthropic.com/v1/messages', json={
            'model': harness.ANTHROPIC, 'messages': [{'role': 'user', 'content': 'synthetic'}], 'max_tokens': 512})
        with pytest.raises(ValueError):
            await transport.handle_async_request(request)
        assert not generated and transport.count_calls['anthropic'] == 1
        assert transport.generation_calls['anthropic'] == 0
    finally:
        await transport.aclose()


async def test_groq_local_input_bound_blocks_generation_without_provider_count_endpoint():
    generated = []
    transport = harness.BoundedEvaluationTransport('synthetic', 'synthetic',
        counter_transport=httpx.MockTransport(lambda _: httpx.Response(500)),
        generation_transport=httpx.MockTransport(lambda request: generated.append(request) or httpx.Response(200)))
    try:
        request = httpx.Request('POST', 'https://api.groq.com/openai/v1/chat/completions', json={
            'model': harness.GROQ, 'messages': [{'role': 'user', 'content': 'x' * 2000}],
            'max_tokens': 512, 'stream': False})
        with pytest.raises(ValueError, match='input estimate'):
            await transport.handle_async_request(request)
        assert not generated and transport.count_calls['groq'] == 0
    finally:
        await transport.aclose()


async def test_bounded_transport_runs_through_actual_gateway_with_mock_upstreams(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    monkeypatch.setattr(harness, 'ANTHROPIC', 'test-anthropic')
    monkeypatch.setattr(harness, 'GROQ', 'test-groq')
    counts, generated = [], []
    def count(request):
        counts.append(request.url.host)
        return httpx.Response(200, json={'input_tokens': 50})
    def generate(request):
        generated.append(request.url.host)
        if request.url.host == 'api.anthropic.com':
            return httpx.Response(200, json={'id': 'msg_synthetic', 'model': 'test-anthropic',
                'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn',
                'usage': {'input_tokens': 3, 'output_tokens': 2}})
        return httpx.Response(200, json={'id':'chatcmpl_test','object':'chat.completion','model':'test-groq',
            'choices':[{'index':0,'message':{'role':'assistant','content':'ok'},'finish_reason':'stop'}],
            'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}})
    bounded = harness.BoundedEvaluationTransport('synthetic-anthropic', 'synthetic-groq',
        counter_transport=httpx.MockTransport(count), generation_transport=httpx.MockTransport(generate))
    app = create_app(upstream_transport=bounded,
                     synthetic_models={'anthropic': 'test-anthropic', 'groq': 'test-groq'})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            interactive = (await client.post('/api/eval/team', json={})).json()['api_key']
            service, digest = issue_key()
            async with app.state.engine.begin() as conn:
                team = (await conn.execute(text('SELECT team_id FROM team_keys WHERE digest=:digest'),
                                           {'digest': key_digest(interactive)})).scalar_one()
                await conn.execute(text("INSERT INTO team_keys(id,team_id,digest,purpose) VALUES (:id,:team,:digest,'evaluation')"),
                                   {'id': uuid4(), 'team': team, 'digest': digest})
            for model in ('test-anthropic', 'test-groq'):
                response = await client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + service},
                    json={'model': model, 'messages': [{'role': 'user', 'content': 'synthetic'}], 'max_tokens': 512})
                assert response.status_code == 200 and response.headers['x-tomato-cache'] == 'bypass'
    assert len(counts) == 1 and len(generated) == 2
