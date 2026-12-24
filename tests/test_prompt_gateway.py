"""Registry promotion exercised through the authenticated gateway boundary."""
import json
import os

import httpx
import pytest
from sqlalchemy import text

from apps.gateway.keys import key_digest
from apps.gateway.main import create_app
from packages.common.prompts import create_template, create_version, promote

pytestmark = pytest.mark.asyncio


async def test_prompt_promotion_and_team_isolation(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    captured = []

    def upstream(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={'id': 'msg_test', 'model': 'test-anthropic',
            'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 3, 'output_tokens': 2}})

    app = create_app(upstream_transport=httpx.MockTransport(upstream),
                     synthetic_models={'anthropic': 'test-anthropic'})
    schema = {'type': 'object', 'properties': {'item': {'type': 'string', 'maxLength': 50}},
              'required': ['item'], 'additionalProperties': False}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            first = (await client.post('/api/eval/team', json={})).json()['api_key']
            other = (await client.post('/api/eval/team', json={})).json()['api_key']
            async with app.state.engine.begin() as conn:
                team = (await conn.execute(text('SELECT team_id FROM team_keys WHERE digest=:digest'),
                                           {'digest': key_digest(first)})).scalar_one()
                template = await create_template(conn, team, 'prompt-' + team.hex)
                await create_version(conn, team, template, 'First {{item}}', schema, 'test')
                await create_version(conn, team, template, 'Second {{item}}', schema, 'test')
                await promote(conn, team, template, 1, 'production')
            request = {'model': 'auto', 'messages': [{'role': 'user', 'content': 'hello'}],
                       'max_tokens': 30, 'tomato_prompt': {'name': 'prompt-' + team.hex,
                       'variables': {'item': 'synthetic.test@example.invalid'}}}
            response = await client.post('/v1/chat/completions', json=request,
                                         headers={'Authorization': 'Bearer ' + first})
            assert response.status_code == 200
            assert response.headers['x-tomato-prompt-version'] == '1'
            assert response.headers['x-tomato-cache'] == 'bypass'
            assert 'synthetic.test@example.invalid' not in json.dumps(captured)
            assert 'First' in json.dumps(captured)
            async with app.state.engine.begin() as conn:
                await promote(conn, team, template, 2, 'production')
            response = await client.post('/v1/chat/completions', json=request,
                                         headers={'Authorization': 'Bearer ' + first})
            assert response.status_code == 200
            assert response.headers['x-tomato-prompt-version'] == '2'
            assert 'Second' in json.dumps(captured[-1])
            denied = await client.post('/v1/chat/completions', json=request,
                                       headers={'Authorization': 'Bearer ' + other})
            assert denied.status_code == 400
            assert len(captured) == 2
            request['tomato_prompt']['variables'] = {}
            invalid = await client.post('/v1/chat/completions', json=request,
                                        headers={'Authorization': 'Bearer ' + first})
            assert invalid.status_code == 400
            assert len(captured) == 2
