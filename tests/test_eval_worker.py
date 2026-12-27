"""End-to-end durable evaluations using the actual synthetic gateway."""
import os
import asyncio
import json
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from apps.control.evaluations import EvaluationNotFound, create_dataset, create_run
from apps.control.auth import password_hash, session_digest
from apps.control.main import create_app as create_control
from apps.eval_worker.worker import authenticate_worker, claim_case, evaluation_payload, finish_case, main, recover_interrupted, run_one, worker_heartbeat
from apps.gateway.catalog import resolve_routing
from apps.gateway.keys import issue_key, key_digest
from apps.gateway.main import create_app
from apps.gateway.routing import RoutingRequest
from packages.common.prompts import create_template, create_version

pytestmark = pytest.mark.asyncio


async def test_worker_disabled_by_default_without_credentials(monkeypatch, capsys):
    monkeypatch.delenv('EVAL_RUN_ENABLED', raising=False)
    monkeypatch.delenv('EVAL_GATEWAY_KEY', raising=False)
    await main()
    assert capsys.readouterr().out.strip() == 'Evaluation worker is disabled'


async def test_worker_heartbeat_is_scoped_and_stops_on_exit():
    team, run = uuid4(), uuid4()
    published = asyncio.Event()
    calls = []

    class Queue:
        async def set(self, key, value, *, ex):
            calls.append((key, value, ex))
            published.set()

    async with worker_heartbeat(Queue(), team, run):
        await asyncio.wait_for(published.wait(), timeout=1)
    assert calls == [(f'tomato:eval:worker:{team}:{run}', 'seen', 20)]


async def test_enabled_worker_requires_explicit_run_and_call_ceiling(monkeypatch):
    monkeypatch.setenv('EVAL_RUN_ENABLED', 'true')
    monkeypatch.setenv('EVAL_GATEWAY_KEY', 'tm_synthetic')
    monkeypatch.delenv('EVAL_RUN_ID', raising=False)
    monkeypatch.delenv('EVAL_MAX_CALLS', raising=False)
    with pytest.raises(RuntimeError, match='explicit evaluation run and call ceiling'):
        await main()


async def test_evaluation_conditions_translate_for_both_real_model_profiles():
    from apps.gateway.translation import anthropic_request, gemini_request
    common = {'input': {'message': 'synthetic', 'variables': {}}, 'prompt_name': 'synthetic', 'version': 1}
    anthropic = evaluation_payload({**common, 'model_id': 'claude-haiku-5-5',
        'generation_conditions': {'temperature': None, 'max_output_tokens': 512}})
    assert 'temperature' not in anthropic
    assert anthropic_request(anthropic, 'claude-haiku-5-5')['max_tokens'] == 512
    gemini = evaluation_payload({**common, 'model_id': 'gemini-2.5-flash-lite',
        'generation_conditions': {'temperature': 0, 'max_output_tokens': 512}})
    assert gemini_request(gemini)['generationConfig']['temperature'] == 0


async def test_simultaneous_last_cases_finalize_run():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL required')
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.exc import DBAPIError
    engine = create_async_engine(os.environ['DATABASE_URL'])
    team = uuid4()
    models = ['eval-a-' + team.hex, 'eval-b-' + team.hex]
    schema = {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,100,'[]')"), {'id': team})
            for model in models:
                await conn.execute(text("INSERT INTO models(id,provider,upstream_model_id,capabilities,enabled) VALUES (:id,'anthropic',:id,'{}',true)"), {'id': model})
            template = await create_template(conn, team, 'concurrency')
            first, _ = await create_version(conn, team, template, 'first', schema, 'test')
            second, _ = await create_version(conn, team, template, 'second', schema, 'test')
            dataset, _ = await create_dataset(conn, team, 'concurrency', [{'category': 'synthetic',
                'input': {'message': 'hello', 'variables': {}}, 'expected': {'decision': 'eligible'}}])
            async with conn.begin_nested() as savepoint:
                with pytest.raises(DBAPIError):
                    await conn.execute(text('''INSERT INTO eval_cases(id,dataset_id,ordinal,category,input,expected)
                        VALUES (:id,:dataset,99,'synthetic','{}','{}')'''), {'id': uuid4(), 'dataset': dataset})
                await savepoint.rollback()
            run, _ = await create_run(conn, team, dataset, [first, second], models)
            other_team = uuid4()
            await conn.execute(text("INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,100,'[]')"), {'id': other_team})
            other_template = await create_template(conn, other_team, 'private')
            other_prompt, _ = await create_version(conn, other_team, other_template, 'private', schema, 'test')
            original_case = (await conn.execute(text('SELECT id FROM eval_cases WHERE dataset_id=:id'), {'id': dataset})).scalar_one()
            async with conn.begin_nested() as savepoint:
                with pytest.raises(DBAPIError):
                    await conn.execute(text('''INSERT INTO eval_results(id,run_id,case_id,prompt_version_id,model_id)
                        VALUES (:id,:run,:case,:prompt,:model)'''),
                        {'id': uuid4(), 'run': run, 'case': original_case, 'prompt': other_prompt, 'model': models[0]})
                await savepoint.rollback()
            other_dataset, _ = await create_dataset(conn, team, 'other-cases', [{'category': 'synthetic',
                'input': {'message': 'other', 'variables': {}}, 'expected': {'decision': 'clarify'}}])
            other_case = (await conn.execute(text('SELECT id FROM eval_cases WHERE dataset_id=:id'),
                                             {'id': other_dataset})).scalar_one()
            async with conn.begin_nested() as savepoint:
                with pytest.raises(DBAPIError):
                    await conn.execute(text('''INSERT INTO eval_results(id,run_id,case_id,prompt_version_id,model_id)
                        VALUES (:id,:run,:case,:prompt,:model)'''),
                        {'id': uuid4(), 'run': run, 'case': other_case, 'prompt': first, 'model': models[0]})
                await savepoint.rollback()
            ids = (await conn.execute(text('SELECT id FROM eval_results WHERE run_id=:id ORDER BY id'),
                                      {'id': run})).scalars().all()
            async with conn.begin_nested() as savepoint:
                with pytest.raises(DBAPIError):
                    await conn.execute(text('UPDATE eval_results SET model_id=:model WHERE id=:id'),
                                       {'model': 'changed-' + team.hex, 'id': ids[0]})
                await savepoint.rollback()
            async with conn.begin_nested() as savepoint:
                with pytest.raises(DBAPIError):
                    await conn.execute(text('UPDATE eval_runs SET team_id=:team WHERE id=:id'),
                                       {'team': uuid4(), 'id': run})
                await savepoint.rollback()
            for index, identifier in enumerate(ids):
                await conn.execute(text("UPDATE eval_results SET status='RUNNING' WHERE id=:id"), {'id': identifier})
                if index < 2:
                    await conn.execute(text("UPDATE eval_results SET status='COMPLETED' WHERE id=:id"), {'id': identifier})
            await conn.execute(text("UPDATE eval_runs SET status='RUNNING' WHERE id=:id"), {'id': run})
            async with conn.begin_nested() as savepoint:
                with pytest.raises(DBAPIError):
                    await conn.execute(text('DELETE FROM eval_results WHERE id=:id'), {'id': ids[-1]})
                await savepoint.rollback()
        async with engine.connect() as lock_conn:
            transaction = await lock_conn.begin()
            await lock_conn.execute(text('SELECT id FROM eval_runs WHERE id=:id FOR UPDATE'), {'id': run})
            tasks = [asyncio.create_task(finish_case(engine, {'id': identifier, 'run_id': run},
                                                     status='COMPLETED', score={'correct': True}))
                     for identifier in ids[2:]]
            try:
                await asyncio.sleep(0.2)
            finally:
                await transaction.commit()
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
        async with engine.connect() as conn:
            assert (await conn.execute(text('SELECT status FROM eval_runs WHERE id=:id'), {'id': run})).scalar_one() == 'COMPLETED'
    finally:
        await engine.dispose()


async def test_pinned_matrix_runs_through_gateway_and_interruption_is_not_replayed(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    calls = []
    def handler(request):
        calls.append(request.url.host)
        answer = '{"decision":"eligible"}'
        if request.url.host == 'api.anthropic.com':
            return httpx.Response(200, json={'id': 'msg_eval', 'model': 'test-anthropic',
                'content': [{'type': 'text', 'text': answer}], 'stop_reason': 'end_turn',
                'usage': {'input_tokens': 3, 'output_tokens': 2}})
        return httpx.Response(200, json={'id':'chatcmpl_test','object':'chat.completion','model':'test-groq',
            'choices':[{'index':0,'message':{'role':'assistant','content':'{"decision":"ineligible"}'},
                        'finish_reason':'stop'}],
            'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}})
    app = create_app(upstream_transport=httpx.MockTransport(handler),
                     synthetic_models={'anthropic': 'test-anthropic', 'groq': 'test-groq'})
    schema = {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test/') as client:
            team_response = await client.post('/api/eval/team', json={})
            interactive = team_response.json()['api_key']
            service, digest = issue_key()
            async with app.state.engine.begin() as conn:
                team = (await conn.execute(text('SELECT team_id FROM team_keys WHERE digest=:digest'),
                                           {'digest': key_digest(interactive)})).scalar_one()
                await conn.execute(text('INSERT INTO team_keys(id,team_id,digest,purpose) VALUES (:id,:team,:digest,\'evaluation\')'),
                                   {'id': uuid4(), 'team': team, 'digest': digest})
                template = await create_template(conn, team, 'eval-' + team.hex)
                first, _ = await create_version(conn, team, template, 'Return a JSON decision.', schema, 'test')
                second, _ = await create_version(conn, team, template, 'Return the decision as JSON.', schema, 'test')
                dataset, _ = await create_dataset(conn, team, 'cases', [{'category': 'eligible',
                    'input': {'message': 'Synthetic refund scenario', 'variables': {}},
                    'expected': {'decision': 'eligible'}}])
                run, count = await create_run(conn, team, dataset, [first, second], ['test-anthropic', 'test-groq'])
                assert count == 4
                with pytest.raises(EvaluationNotFound):
                    await create_run(conn, uuid4(), dataset, [first, second], ['test-anthropic', 'test-groq'])
            assert await authenticate_worker(app.state.engine, service) == team
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test/v1/') as worker_client:
                for _ in range(4):
                    assert await run_one(app.state.engine, worker_client, service, team)
                assert not await run_one(app.state.engine, worker_client, service, team)
            assert len(calls) == 4
            async with app.state.engine.begin() as conn:
                rows = (await conn.execute(text('SELECT model_id,status,score,cost_inr,usage_source FROM eval_results WHERE run_id=:id'),
                                           {'id': run})).mappings().all()
                assert len(rows) == 4 and all(row['status'] == 'COMPLETED' for row in rows), rows
                assert all(row['score']['correct'] == (row['model_id'] == 'test-anthropic') for row in rows)
                assert all(row['cost_inr'] is not None and row['usage_source'] == 'provider_reported' for row in rows)
                assert (await conn.execute(text('SELECT status FROM eval_runs WHERE id=:id'), {'id': run})).scalar_one() == 'COMPLETED'
                second_run, _ = await create_run(conn, team, dataset, [first, second], ['test-anthropic', 'test-groq'])
            monkeypatch.setenv('EVAL_RUN_ENABLED', 'true')
            monkeypatch.setenv('EVAL_GATEWAY_KEY', service)
            monkeypatch.setenv('EVAL_RUN_ID', str(second_run))
            monkeypatch.setenv('EVAL_MAX_CALLS', '3')
            with pytest.raises(RuntimeError, match='exceeds the configured call ceiling'):
                await main()
            assert len(calls) == 4
            claimed = await claim_case(app.state.engine, team)
            assert claimed['run_id'] == second_run
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test/v1/') as worker_client:
                assert not await run_one(app.state.engine, worker_client, service, team, run_id=run)
                assert len(calls) == 4
            async with app.state.engine.begin() as conn:
                await conn.execute(text("UPDATE eval_results SET started_at=now()-interval '3 minutes' WHERE id=:id"), {'id': claimed['id']})
            assert await recover_interrupted(app.state.engine, team) == 1
            from sqlalchemy.exc import DBAPIError
            async with app.state.engine.begin() as conn:
                assert (await conn.execute(text('SELECT status FROM eval_results WHERE id=:id'), {'id': claimed['id']})).scalar_one() == 'INTERRUPTED'
                async with conn.begin_nested() as savepoint:
                    with pytest.raises(DBAPIError):
                        await conn.execute(text("UPDATE eval_results SET status='PENDING' WHERE id=:id"), {'id': claimed['id']})
                    await savepoint.rollback()
            from scripts.milestone4_real_eval import stop_failed_run
            await stop_failed_run(app.state.engine, team, second_run)
            async with app.state.engine.connect() as conn:
                assert (await conn.execute(text('SELECT status FROM eval_runs WHERE id=:id'), {'id': second_run})).scalar_one() == 'PARTIAL'
            assert await claim_case(app.state.engine, team, second_run) is None
            assert len(calls) == 4
            username, password = 'eval-admin-' + uuid4().hex, 'synthetic-password-long-enough'
            async with app.state.engine.begin() as conn:
                await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                    VALUES (:id,:login,:password,'admin',:team)'''),
                    {'id': uuid4(), 'login': username, 'password': password_hash(password), 'team': team})
            control = create_control()
            async with control.router.lifespan_context(control):
                await control.state.redis.delete('tomato:control:login:' + session_digest('127.0.0.1'))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control), base_url='http://control') as admin:
                    login = await admin.post('/api/auth/login', json={'login': username, 'password': password})
                    headers = {'Authorization': 'Bearer ' + login.json()['access_token']}
                    for model, expected in (('test-anthropic', '1.000000000'), ('test-groq', '0E-9')):
                        approved = await admin.post(f'/api/admin/eval/runs/{run}/approve', headers=headers,
                            json={'task': 'cases', 'prompt_version_id': str(first), 'model_id': model})
                        assert approved.status_code == 200 and approved.json()['score'] == expected
            async with app.state.engine.begin() as conn:
                await conn.execute(text('''INSERT INTO policies(id,team_id,version,primary_model_id,allowed_models,
                    strategy,quality_task,quality_prompt_version_id) VALUES (:id,:team,2,'test-groq',
                    CAST(:allowed AS JSON),'best_quality','cases',:prompt)'''),
                    {'id': uuid4(), 'team': team, 'allowed': json.dumps(['test-anthropic', 'test-groq']), 'prompt': first})
                decision = await resolve_routing(conn, team_id=team, requested_model='auto',
                    request=RoutingRequest(100, 30), configured_models={'test-anthropic', 'test-groq'},
                    configured_providers={'anthropic', 'groq'}, synthetic=True)
                assert decision.models[0].candidate.model_id == 'test-anthropic'


@pytest.mark.timeout(240)
async def test_thirty_case_matrix_records_all_results_and_failures(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    calls = []
    gateway_errors = []

    class ObservedGateway(httpx.ASGITransport):
        async def handle_async_request(self, request):
            response = await super().handle_async_request(request)
            if response.status_code != 200:
                body = await response.aread()
                try:
                    code = json.loads(body).get('error', {}).get('code')
                except (ValueError, AttributeError):
                    code = None
                gateway_errors.append((response.status_code, code))
            return response

    def handler(request):
        calls.append(request.url.host)
        answer = '{"decision":"eligible"}'
        if request.url.host == 'api.anthropic.com':
            return httpx.Response(200, json={'id': 'msg_eval', 'model': 'test-anthropic',
                'content': [{'type': 'text', 'text': answer}], 'stop_reason': 'end_turn',
                'usage': {'input_tokens': 3, 'output_tokens': 2}})
        return httpx.Response(200, json={'id':'chatcmpl_test','object':'chat.completion','model':'test-groq',
            'choices':[{'index':0,'message':{'role':'assistant','content':answer},'finish_reason':'stop'}],
            'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}})
    app = create_app(upstream_transport=httpx.MockTransport(handler),
                     synthetic_models={'anthropic': 'test-anthropic', 'groq': 'test-groq'})
    fixture = json.loads(Path('fixtures/refund_evaluation.json').read_text(encoding='utf-8'))
    prompts = json.loads(Path('fixtures/refund_prompt_versions.json').read_text(encoding='utf-8'))
    from scripts import milestone4_real_eval as harness
    monkeypatch.setattr(harness, 'ANTHROPIC', 'test-anthropic')
    monkeypatch.setattr(harness, 'GROQ', 'test-groq')
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test/') as client:
            interactive = (await client.post('/api/eval/team', json={})).json()['api_key']
        service, digest = issue_key()
        username, password = 'matrix-admin-' + uuid4().hex, 'synthetic-password-long-enough'
        async with app.state.engine.begin() as conn:
            team = (await conn.execute(text('SELECT team_id FROM team_keys WHERE digest=:digest'),
                                       {'digest': key_digest(interactive)})).scalar_one()
            await conn.execute(text("UPDATE teams SET rpm=500 WHERE id=:id"), {'id': team})
            await conn.execute(text("INSERT INTO team_keys(id,team_id,digest,purpose) VALUES (:id,:team,:digest,'evaluation')"),
                               {'id': uuid4(), 'team': team, 'digest': digest})
            await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                VALUES (:id,:login,:password,'admin',:team)'''),
                {'id': uuid4(), 'login': username, 'password': password_hash(password), 'team': team})
        control = create_control()
        async with control.router.lifespan_context(control):
            await control.state.redis.delete('tomato:control:login:' + session_digest('127.0.0.1'))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control), base_url='http://control') as admin:
                login = await admin.post('/api/auth/login', json={'login': username, 'password': password})
                headers = {'Authorization': 'Bearer ' + login.json()['access_token']}
                created = await admin.post('/api/admin/prompts', headers=headers,
                                           json={'team_id': str(team), 'name': prompts['name']})
                assert created.status_code == 200
                prompt_ids = []
                for content in prompts['versions']:
                    version = await admin.post('/api/admin/prompts/' + created.json()['id'] + '/versions',
                        headers=headers, json={'content': content, 'variables_schema': prompts['variables_schema']})
                    assert version.status_code == 200
                    prompt_ids.append(version.json()['id'])
                dataset = await admin.post('/api/admin/eval/datasets', headers=headers,
                    json={'team_id': str(team), 'name': fixture['name'], 'cases': fixture['cases']})
                assert dataset.status_code == 200
                response = await admin.post('/api/admin/eval/runs', headers=headers,
                    json={'dataset_version_id': dataset.json()['id'], 'prompt_version_ids': prompt_ids,
                          'model_ids': ['test-anthropic', 'test-groq']})
                assert response.status_code == 202 and response.json()['total_cases'] == 120
                run = UUID(response.json()['run_id'])
        await harness.verify_run(app.state.engine, team, run, Decimal('1000'), Decimal('1000'))
        with pytest.raises(ValueError):
            await harness.verify_run(app.state.engine, team, run, Decimal('0.01'), Decimal('0.01'))
        async with httpx.AsyncClient(transport=ObservedGateway(app=app), base_url='http://test/v1/') as client:
            for _ in range(120):
                assert await run_one(app.state.engine, client, service, team, run_id=run)
            assert not await run_one(app.state.engine, client, service, team, run_id=run)
        assert len(calls) == 120, gateway_errors
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT model_id,prompt_version_id,count(*) AS total,
                count(*) FILTER (WHERE score->>'correct'='true') AS correct
                FROM eval_results WHERE run_id=:id GROUP BY model_id,prompt_version_id'''),
                {'id': run})).mappings().all()
            assert len(rows) == 4
            assert all(row['total'] == 30 and row['correct'] == 3 for row in rows)
        async with control.router.lifespan_context(control):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control), base_url='http://control') as admin:
                report = await admin.get(f'/api/admin/eval/runs/{run}', headers=headers)
                assert report.status_code == 200 and report.json()['status'] == 'COMPLETED'
                assert len(report.json()['experiments']) == 4
                assert all(group['total'] == 30 and group['accuracy'] == 0.1
                           for group in report.json()['experiments'])
