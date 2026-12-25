"""Control-plane authentication, prompt administration and tenant boundaries."""
import os
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from apps.control.auth import password_hash, verify_password
from apps.control.main import create_app
from apps.gateway.budgets import mark_possibly_sent, reserve_attempt, settle_attempt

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
            no_variables = {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}
            third = await client.post(f'/api/admin/prompts/{prompt}/versions', headers=headers,
                json={'content': 'Review this request', 'variables_schema': no_variables})
            assert third.status_code == 200 and third.json()['version'] == 3
            saved = await client.get(f'/api/admin/prompts/{prompt}/versions/3', headers=headers)
            assert saved.status_code == 200 and saved.json()['variables_schema'] == no_variables
            inferred = {'type': 'object', 'properties': {'topic': {'type': 'string', 'maxLength': 4096}},
                        'required': ['topic'], 'additionalProperties': False}
            fourth = await client.post(f'/api/admin/prompts/{prompt}/versions', headers=headers,
                json={'content': 'Summarize {{topic}} about {{topic}}', 'variables_schema': inferred})
            assert fourth.status_code == 200 and fourth.json()['version'] == 4
            saved_inferred = await client.get(f'/api/admin/prompts/{prompt}/versions/4', headers=headers)
            assert saved_inferred.status_code == 200 and saved_inferred.json()['variables_schema'] == inferred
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
            async with app.state.engine.connect() as conn:
                scores = (await conn.execute(text('''SELECT team_id,task,prompt_version_id,model_id,run_id
                    FROM approved_model_scores WHERE run_id=:run'''),
                    {'run': UUID(run.json()['run_id'])})).mappings().all()
            assert len(scores) == 1
            assert dict(scores[0]) == {'team_id': team, 'task': 'synthetic',
                'prompt_version_id': UUID(version.json()['id']), 'model_id': models[0],
                'run_id': UUID(run.json()['run_id'])}
            for change in ({'prompt_version_id': str(uuid4())}, {'model_id': 'unknown-model'}):
                assert (await client.post('/api/admin/eval/runs/' + run.json()['run_id'] + '/approve',
                    headers=headers, json={**approval, **change})).status_code == 400
            approval['task'] = 'wrong-task'
            assert (await client.post('/api/admin/eval/runs/' + run.json()['run_id'] + '/approve',
                                      headers=headers, json=approval)).status_code == 400
            viewer_session = await client.post('/api/auth/login', json={'login': viewer_login, 'password': password})
            viewer_headers = {'Authorization': 'Bearer ' + viewer_session.json()['access_token']}
            assert (await client.post('/api/admin/eval/runs/' + run.json()['run_id'] + '/approve',
                headers=viewer_headers, json={**approval, 'task': 'synthetic'})).status_code == 403
            assert (await client.post(f'/api/admin/prompts/{prompt}/promote', headers=viewer_headers,
                json={'version': 1, 'label': 'production'})).status_code == 403
            assert (await client.post('/api/auth/logout', headers=headers)).status_code == 200
            assert (await client.get('/api/auth/me', headers=headers)).status_code == 401
        async with app.state.engine.connect() as conn:
            count = (await conn.execute(text("SELECT COUNT(*) FROM control_audit_events WHERE actor_id=:id AND decision='allow'"),
                                        {'id': admin})).scalar_one()
            assert count == 12
            denied_count = (await conn.execute(text("SELECT COUNT(*) FROM control_audit_events WHERE actor_id=:id AND decision='deny'"),
                                        {'id': admin})).scalar_one()
            assert denied_count >= 1

    restarted = create_app()
    async with restarted.router.lifespan_context(restarted):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url='http://control') as client:
            session = await client.post('/api/auth/login', json={'login': login, 'password': password})
            assert session.status_code == 200
            headers = {'Authorization': 'Bearer ' + session.json()['access_token']}
            saved = await client.get(f'/api/admin/prompts/{prompt}/versions/1', headers=headers)
            assert saved.status_code == 200 and saved.json()['content'] == 'Refund {{item}}'
            report = await client.get('/api/admin/eval/runs/' + run.json()['run_id'], headers=headers)
            assert report.status_code == 200
            assert report.json()['status'] == 'PARTIAL'
            assert report.json()['total'] == 4 and report.json()['failed'] == 4
            results = await client.get('/api/admin/eval/runs/' + run.json()['run_id'] + '/results', headers=headers)
            assert results.status_code == 200 and len(results.json()['items']) == 4
            assert all(item['status'] == 'FAILED' for item in results.json()['items'])
        async with restarted.state.engine.connect() as conn:
            active_version = (await conn.execute(text('''SELECT active_version_id FROM prompt_deployments
                WHERE template_id=:id AND label='production' '''), {'id': UUID(prompt)})).scalar_one()
            score_count = (await conn.execute(text('''SELECT count(*) FROM approved_model_scores
                WHERE run_id=:run AND team_id=:team'''),
                {'run': UUID(run.json()['run_id']), 'team': team})).scalar_one()
            assert active_version == UUID(version.json()['id']) and score_count == 1


async def test_trace_metrics_are_scoped_and_use_recorded_events():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    app = create_app()
    team, other, admin, global_admin = uuid4(), uuid4(), uuid4(), uuid4()
    login, password = 'test-' + admin.hex, 'synthetic-password-long-enough'
    global_login = 'metrics-' + global_admin.hex
    now = datetime.now(timezone.utc)
    session_request_ids = [uuid4(), uuid4()]
    global_period, team_period = uuid4(), uuid4()
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as conn:
            for identifier in (team, other):
                await conn.execute(text("INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,100,'[]')"), {'id': identifier})
            await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                VALUES (:id,:login,:hash,'viewer',:team)'''),
                {'id': admin, 'login': login, 'hash': password_hash(password), 'team': team})
            await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                VALUES (:id,:login,:hash,'admin',NULL)'''),
                {'id': global_admin, 'login': global_login, 'hash': password_hash(password)})
            session_ref = 'a' * 64
            for request_id, (latency, outcome) in zip(session_request_ids, ((10, 'success'), (30, 'stream_error'))):
                await conn.execute(text('''INSERT INTO request_traces(event_id,request_id,team_id,http_status,
                    provider,requested_model,cache_kind,cache_eligible,latency_ms,ttft_ms,outcome,session_ref,started_at,finished_at) VALUES (:event,:request,:team,200,
                    :provider,:model,:cache,true,:latency,:latency,:outcome,:session_ref,:now,:now)'''),
                    {'event': uuid4(), 'request': request_id, 'team': team, 'outcome': outcome,
                     'provider': 'anthropic' if latency == 10 else 'gemini',
                     'model': 'model-one' if latency == 10 else 'model-two',
                     'cache': 'exact' if latency == 10 else 'miss', 'latency': latency,
                     'session_ref': session_ref, 'now': now})
            await conn.execute(text('''INSERT INTO request_traces(event_id,request_id,team_id,http_status,
                cache_kind,guardrail,latency_ms,started_at,finished_at)
                VALUES (:event,:request,:team,429,'exact','blocked_topic',20,:now,:now)'''),
                {'event': uuid4(), 'request': uuid4(), 'team': team, 'now': now})
            for period_id, owner in ((global_period, None), (team_period, team)):
                await conn.execute(text('''INSERT INTO budget_periods
                    (id,team_id,period_start,period_end,limit_tokens,limit_inr)
                    VALUES (:id,:team,:start,:end,100,1)'''),
                    {'id': period_id, 'team': owner, 'start': now - timedelta(hours=1),
                     'end': now + timedelta(days=1)})
        async with app.state.engine.begin() as conn:
            settled_attempt = uuid4()
            await reserve_attempt(conn, attempt_id=settled_attempt, team_id=team,
                global_period_id=global_period, team_period_id=team_period, tokens=10,
                amount_inr=Decimal('0.2'), price_snapshot={}, request_id=session_request_ids[0], ordinal=1)
            await mark_possibly_sent(conn, settled_attempt)
            await settle_attempt(conn, settled_attempt, actual_tokens=2, actual_inr=Decimal('0.123'))
            await reserve_attempt(conn, attempt_id=uuid4(), team_id=team,
                global_period_id=global_period, team_period_id=team_period, tokens=10,
                amount_inr=Decimal('0.2'), price_snapshot={}, request_id=session_request_ids[1], ordinal=1)
            partial_attempt = uuid4()
            await reserve_attempt(conn, attempt_id=partial_attempt, team_id=team,
                global_period_id=global_period, team_period_id=team_period, tokens=10,
                amount_inr=Decimal('0.2'), price_snapshot={}, request_id=session_request_ids[1], ordinal=2)
            await conn.execute(text('''INSERT INTO usage_ledger
                (id,team_id,attempt_id,charge_tokens,charge_inr,source)
                VALUES (:id,:team,:attempt,NULL,NULL,'synthetic')'''),
                {'id': uuid4(), 'team': team, 'attempt': partial_attempt})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://control') as client:
            session = await client.post('/api/auth/login', json={'login': login, 'password': password})
            headers = {'Authorization': 'Bearer ' + session.json()['access_token']}
            params = {'team_id': str(team), 'start': (now-timedelta(hours=1)).isoformat(),
                      'end': (now+timedelta(hours=1)).isoformat()}
            response = await client.get('/api/admin/metrics', headers=headers, params=params)
            assert response.status_code == 200
            assert response.json()['requests'] == 3
            assert response.json()['errors'] == 2
            assert response.json()['error_rate'] == pytest.approx(2 / 3)
            assert response.json()['guardrail_rate'] == pytest.approx(1 / 3)
            assert response.json()['cache_eligible'] == 2 and response.json()['cache_hit_rate_eligible'] == 0.5
            assert response.json()['cache_hits'] == 2 and response.json()['cache_eligibility_unknown'] == 1
            assert response.json()['p50_ms'] == 20
            assert response.json()['p95_ms'] == 29
            assert response.json()['ttft_p50_ms'] == 20
            assert response.json()['ttft_p95_ms'] == 29
            assert Decimal(response.json()['spend_inr']) == Decimal('0.123')
            breakdown = await client.get('/api/admin/metrics/breakdown', headers=headers, params=params)
            assert breakdown.status_code == 200
            data = breakdown.json()
            assert len(data['series']) == 24
            assert sum(bucket['requests'] for bucket in data['series']) == 3
            assert sum(bucket['errors'] for bucket in data['series']) == 2
            assert next(bucket for bucket in data['series'] if bucket['requests'])['error_rate'] == pytest.approx(2 / 3)
            assert any(bucket['error_rate'] is None for bucket in data['series'])
            assert sum(model['requests'] for model in data['models']) == 3
            assert sum(Decimal(model['spend_inr']) for model in data['spend_by_actual_model']) == Decimal('0.123')
            denied = await client.get('/api/admin/metrics/breakdown', headers=headers,
                                      params={**params, 'team_id': str(other)})
            assert denied.status_code == 403
            empty_metrics = await client.get('/api/admin/metrics', headers=headers, params={
                'team_id': str(team), 'start': (now + timedelta(hours=2)).isoformat(),
                'end': (now + timedelta(hours=3)).isoformat()})
            assert empty_metrics.status_code == 200 and empty_metrics.json()['guardrail_rate'] is None
            assert len((await client.get('/api/admin/traces', headers=headers, params=params)).json()['items']) == 3
            filtered_model = await client.get('/api/admin/traces', headers=headers, params={**params, 'model': 'model-one'})
            assert [item['request_id'] for item in filtered_model.json()['items']] == [str(session_request_ids[0])]
            session_traces = await client.get('/api/admin/traces', headers=headers,
                params={**params, 'session_ref': session_ref})
            assert session_traces.status_code == 200
            assert len(session_traces.json()['items']) == 2
            filtered = await client.get('/api/admin/traces', headers=headers, params={
                **params, 'session_ref': session_ref, 'status': 200, 'provider': 'gemini', 'cache': 'miss'})
            assert filtered.status_code == 200
            assert [item['request_id'] for item in filtered.json()['items']] == [str(session_request_ids[1])]
            filtered = await client.get('/api/admin/traces', headers=headers,
                                        params={**params, 'status': 429, 'cache': 'exact'})
            assert filtered.status_code == 200 and len(filtered.json()['items']) == 1
            assert filtered.json()['items'][0]['http_status'] == 429
            filtered = await client.get('/api/admin/traces', headers=headers,
                                        params={**params, 'provider': 'anthropic', 'cache': 'miss'})
            assert filtered.status_code == 200 and filtered.json()['items'] == []
            for name, invalid in (('status', 99), ('provider', 'unknown'), ('cache', 'invalid')):
                assert (await client.get('/api/admin/traces', headers=headers,
                                         params={**params, name: invalid})).status_code == 400
            first_page = await client.get('/api/admin/traces', headers=headers,
                                          params={**params, 'cache': 'exact', 'limit': 1})
            second_page = await client.get('/api/admin/traces', headers=headers,
                                           params={**params, 'cache': 'exact', 'limit': 1, 'offset': 1})
            assert len(first_page.json()['items']) == len(second_page.json()['items']) == 1
            assert first_page.json()['items'][0]['request_id'] != second_page.json()['items'][0]['request_id']
            summary = await client.get('/api/admin/sessions/' + session_ref, headers=headers,
                                       params={'team_id': str(team)})
            assert summary.status_code == 200
            assert summary.json()['requests'] == 2
            assert summary.json()['successful_requests'] == 1
            assert summary.json()['errors'] == 1
            assert summary.json()['attempts'] == 3
            assert summary.json()['unsettled_attempts'] == 2
            assert Decimal(summary.json()['settled_cost_inr']) == Decimal('0.123')
            assert summary.json()['confirmed_refunds'] is None
            assert summary.json()['known_cost_per_refund_inr'] is None
            assert (await client.get('/api/admin/sessions/' + session_ref, headers=headers,
                                     params={'team_id': str(other)})).status_code == 403
            assert (await client.get('/api/admin/traces', headers=headers,
                params={**params, 'team_id': str(other), 'provider': 'gemini'})).status_code == 403
            assert (await client.get('/metrics', headers=headers)).status_code == 403
            assert (await client.get('/api/admin/health/traces', headers=headers)).status_code == 403
            admin_session = await client.post('/api/auth/login',
                json={'login': global_login, 'password': password})
            admin_headers = {'Authorization': 'Bearer ' + admin_session.json()['access_token']}
            health = await client.get('/api/admin/health/traces', headers=admin_headers)
            assert health.status_code == 200
            assert {'stream_length', 'reported_drops', 'dlq_length', 'dlq_dropped_notices', 'groups'} <= health.json().keys()
            metrics_response = await client.get('/metrics', headers=admin_headers)
            assert metrics_response.status_code == 200
            assert metrics_response.headers['content-type'].startswith('text/plain; version=0.0.4')
            assert 'tomato_request_traces_retained' in metrics_response.text
            assert 'tomato_usage_ledger_settled_inr' in metrics_response.text
            assert str(team) not in metrics_response.text
            params['team_id'] = str(other)
            assert (await client.get('/api/admin/metrics', headers=headers, params=params)).status_code == 403
