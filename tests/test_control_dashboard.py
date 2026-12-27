import os
import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from apps.control.auth import session_digest
from apps.control.main import create_app
from packages.common.prompts import validate_template

pytestmark = pytest.mark.asyncio


async def test_dashboard_assets_and_unauthenticated_api():
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://control') as client:
        page = await client.get('/admin')
        assert page.status_code == 200
        assert page.headers['cache-control'] == 'no-store'
        assert "frame-ancestors 'none'" in page.headers['content-security-policy']
        assert '/admin-assets/app.js' in page.text
        assert 'If no policy is explicitly active, the latest version is used.' in page.text
        default = re.search(r'<textarea id="version-schema">([^<]+)</textarea>', page.text)
        example = re.search(r'<details class="schema-example">.*?<pre>([^<]+)</pre>', page.text)
        assert default and example
        validate_template('A prompt without variables', json.loads(default.group(1)))
        validate_template('Summarize {{topic}}', json.loads(example.group(1)))
        for path in ('/admin-assets/app.js', '/admin-assets/style.css'):
            response = await client.get(path)
            assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        assert (await client.get('/api/admin/eval/runs', params={'team_id': str(uuid4())})).status_code == 401
        assert (await client.get('/api/admin/metrics/breakdown', params={
            'team_id': str(uuid4()), 'start': '2026-01-01T00:00:00Z', 'end': '2026-01-02T00:00:00Z',
        })).status_code == 401
        assert (await client.get('/api/refund/status')).status_code == 401


async def test_mcp_dashboard_insight_is_authenticated_and_demo_team_scoped(monkeypatch):
    app = create_app()
    route = next(route for route in app.routes if getattr(route, 'path', None) == '/api/admin/mcp/spend-yesterday')
    app.dependency_overrides[route.dependant.dependencies[0].call] = lambda: {'id': uuid4(), 'role': 'admin', 'team_id': None}
    monkeypatch.delenv('MCP_DASHBOARD_DEMO_TOKEN', raising=False)
    monkeypatch.setenv('MCP_INTERNAL_URL', 'http://mcp:8003/mcp')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://control') as client:
        missing = await client.get('/api/admin/mcp/spend-yesterday', params={
            'team_id': '3df488d4-f008-4830-af8b-ef2541a8ef2f'})
        assert missing.status_code == 503
    app.dependency_overrides.clear()


async def test_refund_status_uses_public_link_and_private_health_probe(monkeypatch):
    requested = []
    def upstream(request):
        requested.append(str(request.url))
        return httpx.Response(200, json={'status': 'ok'})

    app = create_app(refund_health_transport=httpx.MockTransport(upstream))
    route = next(route for route in app.routes if getattr(route, 'path', None) == '/api/refund/status')
    app.dependency_overrides[route.dependant.dependencies[0].call] = lambda: {'id': uuid4()}
    monkeypatch.setenv('REFUND_PUBLIC_URL', 'https://refund.example.test')
    monkeypatch.setenv('REFUND_INTERNAL_HEALTH_URL', 'http://refund:8002/healthz')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://control') as client:
        healthy = await client.get('/api/refund/status')
        assert healthy.status_code == 200
        assert healthy.json() == {'available': True, 'url': 'https://refund.example.test',
                                  'message': 'Refund Agent is available.'}
        assert requested == ['http://refund:8002/healthz']
        monkeypatch.setenv('REFUND_PUBLIC_URL', 'http://127.0.0.1:8000')
        invalid = await client.get('/api/refund/status')
        assert invalid.status_code == 200 and invalid.json()['available'] is False
        assert invalid.json()['url'] is None and len(requested) == 1
        monkeypatch.setenv('REFUND_PUBLIC_URL', 'https://refund.example.test')
        monkeypatch.setenv('REFUND_INTERNAL_HEALTH_URL', 'http://127.0.0.1:8000/healthz')
        invalid_health = await client.get('/api/refund/status')
        assert invalid_health.status_code == 200 and invalid_health.json()['available'] is False
        assert invalid_health.json()['url'] is None and len(requested) == 1


async def test_team_summary_uses_effective_policy_and_preserves_explicit_pointer():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    app = create_app(privacy_factory=lambda: None)
    team, other = uuid4(), uuid4()
    admin, viewer, first, latest = (uuid4() for _ in range(4))
    admin_token, viewer_token = 'tc_' + uuid4().hex, 'tc_' + uuid4().hex
    model = 'test-policy-' + uuid4().hex
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as conn:
            for identity in (team, other):
                await conn.execute(text('''INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics)
                    VALUES (:id,'synthetic',60,100,'[]')'''), {'id': identity})
            await conn.execute(text('''INSERT INTO models(id,provider,upstream_model_id,capabilities,enabled)
                VALUES (:id,'anthropic',:id,'{}',true)'''), {'id': model})
            for identity, version, strategy in ((first, 1, 'cheapest'), (latest, 2, 'fastest')):
                await conn.execute(text('''INSERT INTO policies
                    (id,team_id,version,primary_model_id,strategy,allowed_models)
                    VALUES (:id,:team,:version,:model,:strategy,CAST(:allowed AS JSON))'''),
                    {'id': identity, 'team': team, 'version': version, 'model': model, 'strategy': strategy,
                     'allowed': json.dumps([model])})
            for identity, role, owner, token in (
                (admin, 'admin', None, admin_token), (viewer, 'viewer', other, viewer_token),
            ):
                await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                    VALUES (:id,:login,'unused',:role,:team)'''),
                    {'id': identity, 'login': 'policy-summary-' + uuid4().hex, 'role': role, 'team': owner})
                await conn.execute(text('''INSERT INTO control_sessions(id,admin_id,digest,expires_at)
                    VALUES (:id,:admin,:digest,:expires)'''),
                    {'id': uuid4(), 'admin': identity, 'digest': session_digest(token),
                     'expires': datetime.now(timezone.utc) + timedelta(hours=1)})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://control') as client:
            headers = {'Authorization': 'Bearer ' + admin_token}
            endpoint = f'/api/admin/teams/{team}'
            fallback = await client.get(endpoint, headers=headers)
            assert fallback.status_code == 200
            assert fallback.json()['active_policy_id'] is None
            assert (fallback.json()['active_policy_version'], fallback.json()['active_policy_strategy'],
                    fallback.json()['active_policy_primary_model']) == (2, 'fastest', model)
            listing = await client.get(endpoint + '/policies', headers=headers)
            assert [p['version'] for p in listing.json()['items'] if p['active']] == [2]
            assert (await client.get(endpoint, headers={'Authorization': 'Bearer ' + viewer_token})).status_code == 403
            empty = (await client.get(f'/api/admin/teams/{other}', headers=headers)).json()
            assert empty['active_policy_id'] is None and empty['active_policy_version'] is None
            assert (await client.post(endpoint + '/policies/1/activate', headers=headers)).status_code == 200
            active = (await client.get(endpoint, headers=headers)).json()
            assert active['active_policy_id'] == str(first)
            assert (active['active_policy_version'], active['active_policy_strategy'],
                    active['active_policy_primary_model']) == (1, 'cheapest', model)
            listing = await client.get(endpoint + '/policies', headers=headers)
            assert [p['version'] for p in listing.json()['items'] if p['active']] == [1]


async def test_run_list_is_scoped_and_paginated(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    app = create_app(privacy_factory=lambda: None)
    team, other = uuid4(), uuid4()
    admin, dataset, other_dataset, run, other_run = (uuid4() for _ in range(5))
    token = 'tc_' + uuid4().hex
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as conn:
            for identity in (team, other):
                await conn.execute(text('''INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics)
                    VALUES (:id,'synthetic',60,100,'[]')'''), {'id': identity})
            await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                VALUES (:id,:login,'unused','viewer',:team)'''),
                {'id': admin, 'login': 'dashboard-' + uuid4().hex, 'team': team})
            await conn.execute(text('''INSERT INTO control_sessions(id,admin_id,digest,expires_at)
                VALUES (:id,:admin,:digest,:expires)'''),
                {'id': uuid4(), 'admin': admin, 'digest': session_digest(token),
                 'expires': datetime.now(timezone.utc) + timedelta(hours=1)})
            for identity, owner in ((dataset, team), (other_dataset, other)):
                await conn.execute(text('''INSERT INTO eval_datasets(id,team_id,name,version)
                    VALUES (:id,:team,'synthetic',1)'''), {'id': identity, 'team': owner})
            for identity, owner, data in ((run, team, dataset), (other_run, other, other_dataset)):
                await conn.execute(text('''INSERT INTO eval_runs(id,team_id,dataset_id)
                    VALUES (:id,:team,:dataset)'''), {'id': identity, 'team': owner, 'dataset': data})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://control') as client:
            headers = {'Authorization': 'Bearer ' + token}
            response = await client.get('/api/admin/eval/runs', params={'team_id': str(team)}, headers=headers)
            assert response.status_code == 200
            assert [item['id'] for item in response.json()['items']] == [str(run)]
            detail = await client.get(f'/api/admin/eval/runs/{run}', headers=headers)
            assert detail.status_code == 200 and detail.json()['worker_status'] == 'not_seen'
            await app.state.redis.set(f'tomato:eval:worker:{team}:{run}', 'seen', ex=20)
            detail = await client.get(f'/api/admin/eval/runs/{run}', headers=headers)
            assert detail.json()['worker_status'] == 'recent'
            assert (await client.get(f'/api/admin/eval/runs/{other_run}', headers=headers)).status_code == 404
            from redis.exceptions import ConnectionError
            async def unavailable(*_args):
                raise ConnectionError('synthetic outage')
            monkeypatch.setattr(app.state.redis, 'get', unavailable)
            detail = await client.get(f'/api/admin/eval/runs/{run}', headers=headers)
            assert detail.status_code == 200 and detail.json()['worker_status'] == 'unknown'
            assert (await client.get('/api/admin/eval/runs', params={'team_id': str(other)}, headers=headers)).status_code == 403
            assert (await client.get('/api/admin/eval/runs', params={'team_id': str(team), 'limit': 0}, headers=headers)).status_code == 400
            response = await client.get('/api/admin/eval/runs', params={'team_id': str(team), 'offset': 1}, headers=headers)
            assert response.json()['items'] == []


async def test_usage_review_is_admin_only_and_team_scoped():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    app = create_app(privacy_factory=lambda: None)
    team, other = uuid4(), uuid4()
    global_period, team_period, other_period = uuid4(), uuid4(), uuid4()
    identities = [(uuid4(), team, 'admin'), (uuid4(), team, 'viewer'), (uuid4(), other, 'admin')]
    tokens = ['tc_' + uuid4().hex for _ in identities]
    unknown, pending, settled, foreign, released, discrepancy, reviewed = (uuid4() for _ in range(7))
    start = datetime.now(timezone.utc) + timedelta(days=50000, seconds=uuid4().int % 100000)
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as conn:
            for identity in (team, other):
                await conn.execute(text('''INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics)
                    VALUES (:id,'synthetic',60,100,'[]')'''), {'id': identity})
            for period, owner in ((global_period, None), (team_period, team), (other_period, other)):
                await conn.execute(text('''INSERT INTO budget_periods(id,team_id,period_start,period_end,limit_tokens,limit_inr)
                    VALUES (:id,:team,:start,:end,1000,100)'''),
                    {'id': period, 'team': owner, 'start': start, 'end': start + timedelta(days=1)})
            for (identity, owner, role), token in zip(identities, tokens):
                await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                    VALUES (:id,:login,'unused',:role,:team)'''),
                    {'id': identity, 'login': 'usage-' + uuid4().hex, 'role': role, 'team': owner})
                await conn.execute(text('''INSERT INTO control_sessions(id,admin_id,digest,expires_at)
                    VALUES (:id,:admin,:digest,:expires)'''),
                    {'id': uuid4(), 'admin': identity, 'digest': session_digest(token),
                     'expires': datetime.now(timezone.utc) + timedelta(hours=1)})
            for identity, owner, period, status in (
                (unknown, team, team_period, 'UNKNOWN'), (pending, team, team_period, 'POSSIBLY_SENT'),
                (settled, team, team_period, 'SETTLED'), (released, team, team_period, 'RELEASED'),
                (foreign, other, other_period, 'UNKNOWN'),
                (discrepancy, team, team_period, 'RELEASED'), (reviewed, team, team_period, 'RELEASED'),
            ):
                await conn.execute(text('''INSERT INTO usage_attempts
                    (id,team_id,team_period_id,global_period_id,reserved_tokens,reserved_inr,status,price_snapshot)
                    VALUES (:id,:team,:period,:global,0,0,:status,'{}')'''),
                    {'id': identity, 'team': owner, 'period': period, 'global': global_period, 'status': status})
            await conn.execute(text('UPDATE usage_attempts SET reservation_exceeded=true WHERE id IN (:one,:two)'),
                               {'one': discrepancy, 'two': reviewed})
            await conn.execute(text('''INSERT INTO financial_reviews(id,attempt_id,reviewer_id,action)
                VALUES (:id,:attempt,:reviewer,'acknowledged_discrepancy')'''),
                {'id': uuid4(), 'attempt': reviewed, 'reviewer': identities[0][0]})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://control') as client:
            headers = lambda token: {'Authorization': 'Bearer ' + token}
            response = await client.get(f'/api/admin/teams/{team}/usage-review', headers=headers(tokens[0]))
            assert response.status_code == 200
            items = {item['id']: item for item in response.json()['items']}
            assert set(items) == {str(unknown), str(pending), str(settled), str(discrepancy)}
            assert items[str(settled)]['missing_settlement'] is True
            assert items[str(discrepancy)]['needs_discrepancy_review'] is True
            page_one = await client.get(f'/api/admin/teams/{team}/usage-review?limit=2&offset=0', headers=headers(tokens[0]))
            page_two = await client.get(f'/api/admin/teams/{team}/usage-review?limit=2&offset=2', headers=headers(tokens[0]))
            assert {item['id'] for page in (page_one, page_two) for item in page.json()['items']} == set(items)
            assert (await client.get(f'/api/admin/teams/{team}/usage-review', headers=headers(tokens[1]))).status_code == 403
            assert (await client.get(f'/api/admin/teams/{team}/usage-review', headers=headers(tokens[2]))).status_code == 403
            assert (await client.get(f'/api/admin/teams/{team}/usage-review?limit=0', headers=headers(tokens[0]))).status_code == 400
