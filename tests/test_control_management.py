"""Administrator changes exercised through both control plane and gateway."""
import os
import asyncio
from datetime import datetime, timezone
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from apps.control.auth import password_hash, session_digest
from apps.control.main import create_app as create_control
from apps.gateway.main import create_app as create_gateway
from apps.trace_worker.worker import ensure_group, project_message

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('release_before_update', [False, True])
async def test_team_key_model_and_budget_controls_reach_gateway(monkeypatch, release_before_update):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    calls = []
    started, release = asyncio.Event(), asyncio.Event()
    hold = False
    model = 'test-' + uuid4().hex
    async def upstream(_request):
        calls.append(1)
        if hold:
            started.set()
            await release.wait()
        return httpx.Response(200, json={'id': 'msg_management', 'model': model,
            'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 3, 'output_tokens': 2}})
    gateway = create_gateway(upstream_transport=httpx.MockTransport(upstream), synthetic_models={'anthropic': model})
    control = create_control()
    username, password = 'admin-' + uuid4().hex, 'synthetic-password-long-enough'
    async with gateway.router.lifespan_context(gateway), control.router.lifespan_context(control):
        await control.state.redis.delete('tomato:control:login:' + session_digest('127.0.0.1'))
        async with control.state.engine.begin() as conn:
            await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role)
                VALUES (:id,:login,:hash,'admin')'''),
                {'id': uuid4(), 'login': username, 'hash': password_hash(password)})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control), base_url='http://control') as admin, \
                   httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url='http://gateway') as client:
            login = await admin.post('/api/auth/login', json={'login': username, 'password': password})
            headers = {'Authorization': 'Bearer ' + login.json()['access_token']}
            created = await admin.post('/api/admin/teams', headers=headers,
                json={'name': 'synthetic-team', 'primary_model_id': model, 'allowed_models': [model]})
            assert created.status_code == 200
            team = created.json()['id']
            team_response = await admin.get('/api/admin/teams/' + team, headers=headers)
            assert team_response.status_code == 200
            assert team_response.json()['active_policy_version'] == 1
            assert team_response.json()['active_policy_strategy'] == 'cheapest'
            assert team_response.json()['active_policy_primary_model'] == model
            assert (await admin.get('/api/admin/models/' + model, headers=headers)).status_code == 200
            updated_model = await admin.patch('/api/admin/models/' + model, headers=headers,
                json={'price': {'input_token_ceiling': 131072, 'input_usd_per_million': '0.1',
                                'output_usd_per_million': '0.5', 'source': 'synthetic-test-only',
                                'effective_at': datetime.now(timezone.utc).isoformat()}})
            assert updated_model.status_code == 200 and updated_model.json()['price_version'] is not None
            key_response = await admin.post(f'/api/admin/teams/{team}/keys', headers=headers,
                                            json={'purpose': 'interactive'})
            assert key_response.status_code == 200
            key, key_id = key_response.json()['api_key'], key_response.json()['id']
            key_list = (await admin.get(f'/api/admin/teams/{team}/keys', headers=headers)).text
            assert key not in key_list
            payload = {'model': model, 'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 30}
            gateway_headers = {'Authorization': 'Bearer ' + key}
            assert (await client.post('/v1/chat/completions', json=payload, headers=gateway_headers)).status_code == 200
            health = await admin.get('/api/admin/health/providers', headers=headers)
            assert health.status_code == 200
            observed = (await admin.get('/api/admin/models/' + model, headers=headers)).json()
            assert observed['latency_samples'] >= 1 and observed['latency_observed_at'] is not None
            draft = await admin.post(f'/api/admin/teams/{team}/policies', headers=headers,
                json={'strategy': 'fastest', 'primary_model_id': model, 'allowed_models': [model],
                      'blocked_topics': ['gambling']})
            assert draft.status_code == 200
            entered, release = asyncio.Event(), asyncio.Event()
            original_run = gateway.state.privacy_pool.run
            async def hold_scanner(function, *args, **kwargs):
                if function.__name__ == 'request':
                    entered.set()
                    await release.wait()
                return await original_run(function, *args, **kwargs)
            gateway.state.privacy_pool.run = hold_scanner
            racing_payload = {**payload, 'messages': [{'role': 'user', 'content': 'gambling'}]}
            in_flight = asyncio.create_task(client.post('/v1/chat/completions', json=racing_payload, headers=gateway_headers))
            await asyncio.wait_for(entered.wait(), timeout=10)
            assert (await admin.post(f'/api/admin/teams/{team}/policies/2/activate', headers=headers)).status_code == 200
            active_policy = (await admin.get('/api/admin/teams/' + team, headers=headers)).json()
            assert active_policy['active_policy_version'] == 2
            assert active_policy['active_policy_strategy'] == 'fastest'
            assert active_policy['active_policy_primary_model'] == model
            release.set()
            old_policy_response = await in_flight
            gateway.state.privacy_pool.run = original_run
            assert old_policy_response.status_code == 200
            blocked = await client.post('/v1/chat/completions', json=racing_payload, headers=gateway_headers)
            assert blocked.status_code == 403
            async with gateway.state.engine.connect() as conn:
                version = (await conn.execute(text('''SELECT price_snapshot->>'policy_version' FROM usage_attempts
                    WHERE request_id=:id'''), {'id': UUID(old_policy_response.headers['x-request-id'])})).scalar_one()
                assert version == '1'
            hold = True
            release.clear()
            pending = asyncio.create_task(client.post('/v1/chat/completions', json=payload, headers=gateway_headers))
            await asyncio.wait_for(started.wait(), timeout=10)
            if release_before_update:
                release.set()
            zero = await admin.patch('/api/admin/teams/' + team, headers=headers, json={'budget_inr': '0'})
            assert zero.status_code == 200
            rejected = await client.post('/v1/chat/completions', json=payload, headers=gateway_headers)
            assert rejected.status_code == 429 and rejected.json()['error']['code'] == 'budget_exceeded'
            release.set()
            assert (await pending).status_code == 200
            hold = False
            assert len(calls) == 3
            assert (await admin.patch('/api/admin/teams/' + team, headers=headers, json={'budget_inr': '100'})).status_code == 200
            limited = await admin.post(f'/api/admin/teams/{team}/keys', headers=headers, json={'rpm_limit': 1})
            limited_headers = {'Authorization': 'Bearer ' + limited.json()['api_key']}
            assert (await client.post('/v1/chat/completions', json=payload, headers=limited_headers)).status_code == 200
            assert (await client.post('/v1/chat/completions', json=payload, headers=limited_headers)).status_code == 429
            assert (await admin.post('/api/admin/keys/' + key_id + '/revoke', headers=headers)).status_code == 200
            assert (await client.post('/v1/chat/completions', json=payload, headers=gateway_headers)).status_code == 401
            stream = gateway.state.namespace + ':trace:stream'
            await gateway.state.trace_publisher.queue.join()
            await ensure_group(gateway.state.redis, stream, 'management-test')
            entries = await gateway.state.redis.xreadgroup('management-test', 'worker', {stream: '>'}, count=100)
            for _, messages in entries:
                for identifier, fields in messages:
                    await project_message(gateway.state.redis, gateway.state.engine, stream, 'management-test', identifier, fields)
            trace = await admin.get('/api/admin/traces/' + old_policy_response.headers['x-request-id'],
                                    headers=headers, params={'team_id': team})
            assert trace.status_code == 200
            assert trace.json()['outcome'] == 'success' and len(trace.json()['attempts']) == 1
            assert trace.json()['attempts'][0]['source'] == 'provider_reported'
            assert trace.json()['attempts'][0]['charge_inr'] is not None
            stages = {span['stage'] for span in trace.json()['spans']}
            assert {'authentication', 'privacy_input', 'routing_admission', 'provider_attempt', 'settlement'} <= stages
            blocked_trace = await admin.get('/api/admin/traces/' + blocked.headers['x-request-id'],
                                            headers=headers, params={'team_id': team})
            assert blocked_trace.status_code == 200
            assert blocked_trace.json()['guardrail'] == 'blocked_topic' and blocked_trace.json()['attempts'] == []
