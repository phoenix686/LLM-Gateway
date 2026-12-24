"""Trusted service-key restrictions at the actual gateway boundary."""
import os
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from apps.gateway.keys import issue_key, key_digest
from apps.gateway.main import create_app

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('purpose', ['evaluation', 'shadow'])
async def test_service_keys_bypass_cache_and_cannot_fallback(monkeypatch, purpose):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    calls = []
    fail = False
    def handler(request):
        calls.append(request.url.host)
        if fail:
            return httpx.Response(503, json={'error': 'synthetic'})
        return httpx.Response(200, json={'id': 'msg_service', 'model': 'test-anthropic',
            'content': [{'type': 'text', 'text': 'synthetic'}], 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 3, 'output_tokens': 2}})
    app = create_app(upstream_transport=httpx.MockTransport(handler),
                     synthetic_models={'anthropic': 'test-anthropic', 'gemini': 'test-gemini'})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            interactive = (await client.post('/api/eval/team', json={})).json()['api_key']
            service, digest = issue_key()
            async with app.state.engine.begin() as conn:
                team = (await conn.execute(text('SELECT team_id FROM team_keys WHERE digest=:digest'),
                                           {'digest': key_digest(interactive)})).scalar_one()
                await conn.execute(text('INSERT INTO team_keys(id,team_id,digest,purpose) VALUES (:id,:team,:digest,:purpose)'),
                    {'id': uuid4(), 'team': team, 'digest': digest, 'purpose': purpose})
                baseline = (await conn.execute(text('SELECT latency_samples,latency_observed_at FROM models WHERE id=:id'),
                                               {'id': 'test-anthropic'})).one()
            headers = {'Authorization': 'Bearer ' + service}
            body = {'model': 'auto', 'messages': [{'role': 'user', 'content': 'what is the refund policy?'}],
                    'temperature': 0, 'max_tokens': 30}
            assert (await client.post('/v1/chat/completions', headers=headers, json=body)).status_code == 400
            assert len(calls) == 0
            body['model'] = 'test-anthropic'
            response = await client.post('/v1/chat/completions', headers=headers, json=body)
            assert response.status_code == 200 and response.headers['x-tomato-cache'] == 'bypass'
            assert len(calls) == 1
            fail = True
            response = await client.post('/v1/chat/completions', headers=headers, json=body)
            assert response.status_code == 503
            assert len(calls) == 2
            async with app.state.engine.connect() as conn:
                after = (await conn.execute(text('SELECT latency_samples,latency_observed_at FROM models WHERE id=:id'),
                                            {'id': 'test-anthropic'})).one()
                assert after == baseline
