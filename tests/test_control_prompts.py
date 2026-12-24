"""Control-plane authentication, prompt administration and tenant boundaries."""
import os
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from apps.control.auth import password_hash, verify_password
from apps.control.main import create_app

pytestmark = pytest.mark.asyncio


async def test_password_hash_is_salted_and_rejects_bad_input():
    first = password_hash('synthetic-password-long-enough')
    second = password_hash('synthetic-password-long-enough')
    assert first != second
    assert verify_password('synthetic-password-long-enough', first)
    assert not verify_password('wrong-password', first)
    assert not verify_password('synthetic-password-long-enough', 'invalid')


async def test_admin_prompt_lifecycle_and_access():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    app = create_app()
    team, other, admin, viewer = uuid4(), uuid4(), uuid4(), uuid4()
    login = 'test-' + admin.hex
    viewer_login = 'test-' + viewer.hex
    password = 'synthetic-password-long-enough'
    schema = {'type': 'object', 'properties': {'item': {'type': 'string', 'maxLength': 20}},
              'required': ['item'], 'additionalProperties': False}
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as conn:
            for identifier in (team, other):
                await conn.execute(text("INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,100,'[]')"), {'id': identifier})
            for identifier, username, role in ((admin, login, 'admin'), (viewer, viewer_login, 'viewer')):
                await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                    VALUES (:id,:login,:hash,:role,:team)'''),
                    {'id': identifier, 'login': username, 'hash': password_hash(password), 'role': role, 'team': team})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://control') as client:
            assert (await client.get('/api/auth/me')).status_code == 401
            invalid_secret = 'synthetic-secret-must-not-appear'
            invalid = await client.post('/api/auth/login', json={'login': login, 'password': invalid_secret, 'extra': invalid_secret})
            assert invalid.status_code == 400 and invalid_secret not in invalid.text
            oversized = await client.post('/api/auth/login', content=b'x' * 262145)
            assert oversized.status_code == 413
            assert (await client.post('/api/auth/login', json={'login': login, 'password': 'wrong'})).status_code == 401
            session = await client.post('/api/auth/login', json={'login': login, 'password': password})
            assert session.status_code == 200
            headers = {'Authorization': 'Bearer ' + session.json()['access_token']}
            assert (await client.get('/api/auth/me', headers=headers)).json()['team_id'] == str(team)
            assert (await client.post('/api/admin/prompts', headers=headers,
                json={'team_id': str(other), 'name': 'refund'})).status_code == 403
            created = await client.post('/api/admin/prompts', headers=headers,
                json={'team_id': str(team), 'name': 'refund-' + team.hex})
            assert created.status_code == 200
            prompt = created.json()['id']
            private = await client.post(f'/api/admin/prompts/{prompt}/versions', headers=headers,
                json={'content': 'Email synthetic.test@example.invalid {{item}}', 'variables_schema': schema})
            assert private.status_code == 400
            version = await client.post(f'/api/admin/prompts/{prompt}/versions', headers=headers,
                json={'content': 'Refund {{item}}', 'variables_schema': schema})
            assert version.status_code == 200
            assert version.json()['version'] == 1
            promoted = await client.post(f'/api/admin/prompts/{prompt}/promote', headers=headers,
                json={'version': 1, 'label': 'production'})
            assert promoted.status_code == 200
            assert (await client.get(f'/api/admin/prompts/{prompt}/versions/1', headers=headers)).status_code == 200
            second = await client.post(f'/api/admin/prompts/{prompt}/versions', headers=headers,
                json={'content': 'Review {{item}}', 'variables_schema': schema})
            assert second.status_code == 200
            async with app.state.engine.begin() as conn:
                models = ['synthetic-a-' + team.hex, 'synthetic-b-' + team.hex]
                for model in models:
                    await conn.execute(text('''INSERT INTO models(id,provider,upstream_model_id,capabilities,enabled)
                        VALUES (:id,'anthropic',:id,'{}',true)'''), {'id': model})
                await conn.execute(text('''INSERT INTO policies(id,team_id,version,primary_model_id,allowed_models)
                    VALUES (:id,:team,1,:model,CAST(:allowed AS JSON))'''),
                    {'id': uuid4(), 'team': team, 'model': models[0], 'allowed': json.dumps(models)})
            draft = await client.post(f'/api/admin/teams/{team}/policies', headers=headers,
                json={'strategy': 'fastest', 'primary_model_id': models[0], 'allowed_models': models,
                      'blocked_topics': ['gambling']})
            assert draft.status_code == 200 and draft.json()['version'] == 2 and not draft.json()['active']
            invalid_task = await client.post(f'/api/admin/teams/{team}/policies', headers=headers,
                json={'strategy': 'best_quality', 'primary_model_id': models[0], 'allowed_models': models,
                      'quality_task': 'synthetic.test@example.invalid', 'quality_prompt_version_id': version.json()['id']})
            assert invalid_task.status_code == 400
            async with app.state.engine.connect() as conn:
                before = (await conn.execute(text('SELECT blocked_topics FROM teams WHERE id=:team'), {'team': team})).scalar_one()
                active = (await conn.execute(text('''SELECT p.version FROM policies p JOIN teams t
                    ON t.active_policy_id=p.id WHERE t.id=:team'''), {'team': team})).scalar_one()
                assert before == [] and active == 1
            activated = await client.post(f'/api/admin/teams/{team}/policies/2/activate', headers=headers)
            assert activated.status_code == 200
            async with app.state.engine.connect() as conn:
                after = (await conn.execute(text('SELECT blocked_topics FROM teams WHERE id=:team'), {'team': team})).scalar_one()
                assert after == ['gambling']
            assert (await client.post(f'/api/admin/teams/{team}/policies/1/activate', headers=headers)).status_code == 200
            async with app.state.engine.connect() as conn:
                restored = (await conn.execute(text('SELECT blocked_topics FROM teams WHERE id=:team'), {'team': team})).scalar_one()
                assert restored == []
            dataset = await client.post('/api/admin/eval/datasets', headers=headers,
                json={'team_id': str(team), 'name': 'synthetic', 'cases': [
                    {'category': 'eligible', 'input': {'message': 'Refund?', 'variables': {'item': 'fixture'}},
                     'expected': {'decision': 'eligible'}}]})
            assert dataset.status_code == 200
            run = await client.post('/api/admin/eval/runs', headers=headers,
                json={'dataset_version_id': dataset.json()['id'],
                      'prompt_version_ids': [version.json()['id'], second.json()['id']], 'model_ids': models})
            assert run.status_code == 202 and run.json()['total_cases'] == 4
            report = await client.get('/api/admin/eval/runs/' + run.json()['run_id'], headers=headers)
            assert report.status_code == 200 and report.json()['total'] == 4
            assert len(report.json()['experiments']) == 4
            approval = {'task': 'synthetic', 'prompt_version_id': version.json()['id'], 'model_id': models[0]}
            assert (await client.post('/api/admin/eval/runs/' + run.json()['run_id'] + '/approve',
                                      headers=headers, json=approval)).status_code == 400
            async with app.state.engine.begin() as conn:
                await conn.execute(text("UPDATE eval_results SET status='RUNNING' WHERE run_id=:run"),
                                   {'run': UUID(run.json()['run_id'])})
                await conn.execute(text("UPDATE eval_results SET status='FAILED' WHERE run_id=:run"),
                                   {'run': UUID(run.json()['run_id'])})
                await conn.execute(text("UPDATE eval_runs SET status='RUNNING' WHERE id=:run"),
                                   {'run': UUID(run.json()['run_id'])})
                await conn.execute(text("UPDATE eval_runs SET status='PARTIAL' WHERE id=:run"),
                                   {'run': UUID(run.json()['run_id'])})
            approved = await client.post('/api/admin/eval/runs/' + run.json()['run_id'] + '/approve',
                                         headers=headers, json=approval)
            assert approved.status_code == 200 and approved.json()['score'] == '0E-9'
            approval['task'] = 'wrong-task'
            assert (await client.post('/api/admin/eval/runs/' + run.json()['run_id'] + '/approve',
                                      headers=headers, json=approval)).status_code == 400
            viewer_session = await client.post('/api/auth/login', json={'login': viewer_login, 'password': password})
            viewer_headers = {'Authorization': 'Bearer ' + viewer_session.json()['access_token']}
            assert (await client.post(f'/api/admin/prompts/{prompt}/promote', headers=viewer_headers,
                json={'version': 1, 'label': 'production'})).status_code == 403
            assert (await client.post('/api/auth/logout', headers=headers)).status_code == 200
            assert (await client.get('/api/auth/me', headers=headers)).status_code == 401
        async with app.state.engine.connect() as conn:
            count = (await conn.execute(text("SELECT COUNT(*) FROM control_audit_events WHERE actor_id=:id AND decision='allow'"),
                                        {'id': admin})).scalar_one()
            assert count == 10
            denied_count = (await conn.execute(text("SELECT COUNT(*) FROM control_audit_events WHERE actor_id=:id AND decision='deny'"),
                                        {'id': admin})).scalar_one()
            assert denied_count >= 1


async def test_trace_metrics_are_scoped_and_use_recorded_events():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    app = create_app()
    team, other, admin = uuid4(), uuid4(), uuid4()
    login, password = 'test-' + admin.hex, 'synthetic-password-long-enough'
    now = datetime.now(timezone.utc)
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as conn:
            for identifier in (team, other):
                await conn.execute(text("INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,100,'[]')"), {'id': identifier})
            await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                VALUES (:id,:login,:hash,'viewer',:team)'''),
                {'id': admin, 'login': login, 'hash': password_hash(password), 'team': team})
            for latency, outcome in ((10, 'success'), (30, 'stream_error')):
                await conn.execute(text('''INSERT INTO request_traces(event_id,request_id,team_id,http_status,
                    cache_kind,cache_eligible,latency_ms,ttft_ms,outcome,started_at,finished_at) VALUES (:event,:request,:team,200,
                    :cache,true,:latency,:latency,:outcome,:now,:now)'''),
                    {'event': uuid4(), 'request': uuid4(), 'team': team, 'outcome': outcome,
                     'cache': 'exact' if latency == 10 else 'miss', 'latency': latency, 'now': now})
            await conn.execute(text('''INSERT INTO request_traces(event_id,request_id,team_id,http_status,
                cache_kind,latency_ms,started_at,finished_at) VALUES (:event,:request,:team,200,'exact',20,:now,:now)'''),
                {'event': uuid4(), 'request': uuid4(), 'team': team, 'now': now})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://control') as client:
            session = await client.post('/api/auth/login', json={'login': login, 'password': password})
            headers = {'Authorization': 'Bearer ' + session.json()['access_token']}
            params = {'team_id': str(team), 'start': (now-timedelta(hours=1)).isoformat(),
                      'end': (now+timedelta(hours=1)).isoformat()}
            response = await client.get('/api/admin/metrics', headers=headers, params=params)
            assert response.status_code == 200
            assert response.json()['requests'] == 3
            assert response.json()['errors'] == 1
            assert response.json()['error_rate'] == pytest.approx(1 / 3)
            assert response.json()['cache_eligible'] == 2 and response.json()['cache_hit_rate_eligible'] == 0.5
            assert response.json()['cache_hits'] == 2 and response.json()['cache_eligibility_unknown'] == 1
            assert response.json()['p50_ms'] == 20
            assert response.json()['p95_ms'] == 29
            assert response.json()['ttft_p50_ms'] == 20
            assert response.json()['ttft_p95_ms'] == 29
            assert len((await client.get('/api/admin/traces', headers=headers, params=params)).json()['items']) == 3
            params['team_id'] = str(other)
            assert (await client.get('/api/admin/metrics', headers=headers, params=params)).status_code == 403
