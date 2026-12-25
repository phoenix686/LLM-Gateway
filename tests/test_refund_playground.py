import hashlib
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.auth import password_hash, session_digest
from apps.control.main import create_app as create_control
from apps.gateway.main import create_app as create_gateway
from apps.refund_agent.agent import SELECTED_ORDER
from apps.refund_agent.domain import propose_refund
from apps.refund_agent.main import create_app as create_playground
from packages.common.privacy import Sanitized
from scripts.provision_refund_demo import main as provision_demo

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def playground(monkeypatch, *, malicious=False, target_other=False, target_unknown=False, missing_order=False,
                     selected_order=None):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    monkeypatch.setenv('GATEWAY_INTERNAL_URL', 'http://gateway/v1/')
    monkeypatch.setenv('REFUND_GATEWAY_MODEL', 'test-anthropic')
    order_id, other_order = selected_order or uuid4(), uuid4()
    customer, other_customer = uuid4(), uuid4()
    login, other_login = 'synthetic-' + uuid4().hex, 'synthetic-' + uuid4().hex
    password = 'synthetic-password-for-test'
    calls = []
    gateway_errors = []
    session_refs = []

    class ObservedGateway(httpx.AsyncBaseTransport):
        def __init__(self, app):
            self.inner = httpx.ASGITransport(app=app)

        async def handle_async_request(self, request):
            response = await self.inner.handle_async_request(request)
            if request.url.path == '/v1/chat/completions' and response.status_code == 200:
                session_refs.append(response.headers.get('x-tomato-session-ref'))
            if response.status_code >= 400:
                gateway_errors.append((response.status_code, (await response.aread()).decode()))
            return response

    def upstream(request):
        body = json.loads(request.content)
        calls.append(body)
        if missing_order:
            content, stop = [{'type': 'text', 'text': 'Please select a synthetic order so I can help.'}], 'end_turn'
        elif not any(item.get('role') == 'user' and isinstance(item.get('content'), list)
                   and any(part.get('type') == 'tool_result' for part in item['content'])
                   for item in body.get('messages', [])):
            name = 'create_refund' if malicious else 'get_order'
            content = [{'type': 'tool_use', 'id': 'tool_synthetic',
                        'name': name, 'input': {'reference': (
                            'unknown_order' if target_unknown else 'other_order' if target_other else SELECTED_ORDER)}}]
            stop = 'tool_use'
        else:
            content, stop = [{'type': 'text', 'text': 'Synthetic order located.'}], 'end_turn'
        return httpx.Response(200, json={'id': 'msg_synthetic', 'model': 'test-anthropic',
            'content': content, 'stop_reason': stop, 'usage': {'input_tokens': 10, 'output_tokens': 5}})

    gateway = create_gateway(upstream_transport=httpx.MockTransport(upstream),
                             synthetic_models={'anthropic': 'test-anthropic'})
    async with gateway.router.lifespan_context(gateway):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url='http://gateway') as client:
            issued = await client.post('/api/eval/team')
            assert issued.status_code == 200
            monkeypatch.setenv('REFUND_GATEWAY_KEY', issued.json()['api_key'])
        async with gateway.state.engine.begin() as conn:
            for identity, username, order in (
                (customer, login, order_id), (other_customer, other_login, other_order),
            ):
                await conn.execute(text('''
                    INSERT INTO mock_customers (id,login,password_hash) VALUES (:id,:login,:hash)
                '''), {'id': identity, 'login': username, 'hash': password_hash(password)})
                await conn.execute(text('''
                    INSERT INTO mock_orders (id,customer_id,status,paid_paise,delivered_at)
                    VALUES (:id,:customer,'delivered',12345,:delivered)
                '''), {'id': order, 'customer': identity,
                       'delivered': datetime.now(timezone.utc) - timedelta(days=1)})
        app = create_playground(gateway_transport=ObservedGateway(gateway))
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, client=('synthetic-' + uuid4().hex, 1234))
            async with httpx.AsyncClient(transport=transport, base_url='http://playground') as client:
                try:
                    yield client, gateway, calls, gateway_errors, session_refs, (login, other_login, password), (order_id, other_order)
                finally:
                    async with gateway.state.engine.begin() as conn:
                        params = {'a': customer, 'b': other_customer}
                        await conn.execute(text('''DELETE FROM mock_refunds WHERE order_id IN
                            (SELECT id FROM mock_orders WHERE customer_id IN (:a,:b))'''), params)
                        await conn.execute(text('''DELETE FROM mock_refund_proposals WHERE session_id IN
                            (SELECT id FROM mock_sessions WHERE customer_id IN (:a,:b))'''), params)
                        await conn.execute(text('DELETE FROM mock_sessions WHERE customer_id IN (:a,:b)'), params)
                        await conn.execute(text('DELETE FROM mock_orders WHERE customer_id IN (:a,:b)'), params)
                        await conn.execute(text('DELETE FROM mock_customers WHERE id IN (:a,:b)'), params)


async def login(client, username, password):
    response = await client.post('/api/playground/session', json={'login': username, 'password': password})
    assert response.status_code == 200
    return {'Authorization': 'Bearer ' + response.json()['token']}


async def test_playground_gateway_tool_loop_and_explicit_confirmation(monkeypatch):
    async with playground(monkeypatch) as (client, gateway, calls, errors, refs, credentials, orders):
        username, other_username, password = credentials
        order, other_order = orders
        assert (await client.post('/api/playground/chat', json={'message': 'hello'})).status_code == 401
        assert (await client.post('/api/playground/session',
                                  json={'login': username, 'password': 'wrong'})).status_code == 401
        headers = await login(client, username, password)
        other_headers = await login(client, other_username, password)
        listed = await client.get('/api/playground/orders', headers=headers)
        assert listed.status_code == 200 and listed.headers['cache-control'] == 'no-store'
        assert [item['id'] for item in listed.json()['items']] == [str(order)]
        selection = {'message': 'My synthetic order arrived damaged.', 'order_id': str(order),
                     'reason': 'damaged', 'request_refund': True}
        denied = await client.post('/api/playground/chat', headers=other_headers, json=selection)
        assert denied.status_code == 409 and not calls
        response = await client.post('/api/playground/chat', headers=headers, json=selection)
        assert response.status_code == 200, (response.text, len(calls), errors)
        proposal = response.json()['proposal']
        assert proposal['amount_paise'] == 12345 and len(calls) == 2
        assert len(refs) == 2 and refs[0] and refs[0] == refs[1]
        assert 'tool_result' in json.dumps(calls[-1])
        token = 'tc_' + uuid4().hex
        async with gateway.state.engine.connect() as conn:
            assert (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:id'),
                                       {'id': order})).scalar_one() == 0
        async with gateway.state.engine.begin() as conn:
            session = (await conn.execute(text('''SELECT id,team_id,session_ref FROM mock_sessions
                WHERE token_digest=:digest'''), {'digest': hashlib.sha256(headers['Authorization'][7:].encode()).hexdigest()})).mappings().one()
            assert session['session_ref'] == refs[0]
            attempts = (await conn.execute(text('''SELECT status,session_ref FROM usage_attempts
                WHERE team_id=:team AND session_ref=:ref'''),
                {'team': session['team_id'], 'ref': refs[0]})).mappings().all()
            assert len(attempts) == 2 and all(attempt['status'] == 'SETTLED' for attempt in attempts)
            admin = uuid4()
            await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                VALUES (:id,:login,'unused','viewer',:team)'''),
                {'id': admin, 'login': 'refund-viewer-' + uuid4().hex, 'team': session['team_id']})
            await conn.execute(text('''INSERT INTO control_sessions(id,admin_id,digest,expires_at)
                VALUES (:id,:admin,:digest,:expires)'''),
                {'id': uuid4(), 'admin': admin, 'digest': session_digest(token),
                 'expires': datetime.now(timezone.utc) + timedelta(hours=1)})
        control = create_control(privacy_factory=lambda: None)
        async with control.router.lifespan_context(control):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control), base_url='http://control') as api:
                scope = {'team_id': str(session['team_id'])}
                auth = {'Authorization': 'Bearer ' + token}
                before = await api.get('/api/admin/sessions/' + refs[0], params=scope, headers=auth)
                assert before.status_code == 200 and before.json()['confirmed_refunds'] == 0
                assert before.json()['known_cost_per_refund_inr'] is None
                assert before.json()['requests'] == 2 and before.json()['requests_missing_traces'] == 2
                attempt_rows = await api.get('/api/admin/sessions/' + refs[0] + '/attempts', params=scope, headers=auth)
                assert len(attempt_rows.json()['items']) == 2
                assert all(not item['trace_available'] for item in attempt_rows.json()['items'])
                assert (await api.get('/api/admin/sessions/' + refs[0],
                                      params={'team_id': str(uuid4())}, headers=auth)).status_code == 403
                assert (await api.get('/api/admin/sessions/' + refs[0] + '/attempts',
                                      params={'team_id': str(uuid4())}, headers=auth)).status_code == 403
                assert (await api.get('/api/admin/sessions/' + refs[0] + '/attempts',
                                      params={**scope, 'limit': 0}, headers=auth)).status_code == 400
                assert (await client.post('/api/playground/confirm', headers=other_headers,
                                          json={'proposal_id': proposal['proposal_id'], 'approve': True})).status_code == 409
                assert (await client.post('/api/playground/confirm', headers=headers,
                                          json={'proposal_id': proposal['proposal_id'], 'approve': 'yes'})).status_code == 400
                first = await client.post('/api/playground/confirm', headers=headers,
                                          json={'proposal_id': proposal['proposal_id'], 'approve': True})
                second = await client.post('/api/playground/confirm', headers=headers,
                                           json={'proposal_id': proposal['proposal_id'], 'approve': True})
                assert first.status_code == 200 and first.json() == second.json()
                after = await api.get('/api/admin/sessions/' + refs[0], params=scope, headers=auth)
                assert after.json()['confirmed_refunds'] == 1
                assert Decimal(after.json()['known_cost_per_refund_inr']) == Decimal(after.json()['settled_cost_inr'])
        async with gateway.state.engine.connect() as conn:
            assert (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:id'),
                                       {'id': order})).scalar_one() == 1
            assert (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:id'),
                                       {'id': other_order})).scalar_one() == 0


async def test_selected_order_survives_privacy_scanner_false_positive(monkeypatch):
    order = UUID('e323ddcc-fe25-4070-a730-f32d52c3efa2')
    async with playground(monkeypatch, selected_order=order) as (client, gateway, calls, errors, _, credentials, _):
        legacy_ref = 'order_odcdnnmmpocfeahakhdapdcnfcmdopkc'
        original_scan = gateway.state.privacy.scan
        scanned = []

        def scan(value):
            scanned.append(value)
            if legacy_ref in value:
                return Sanitized(value.replace(legacy_ref, '<PERSON>'), True)
            return original_scan(value)

        monkeypatch.setattr(gateway.state.privacy, 'scan', scan)
        headers = await login(client, credentials[0], credentials[2])
        response = await client.post('/api/playground/chat', headers=headers, json={
            'message': 'My synthetic order arrived damaged.', 'order_id': str(order),
            'reason': 'damaged', 'request_refund': True})
        assert response.status_code == 200, (response.text, len(calls), errors)
        assert len(calls) == 2
        assert response.json()['proposal']['amount_paise'] == 12345
        assert any(SELECTED_ORDER in value for value in scanned)
        assert all(legacy_ref not in json.dumps(call) and str(order) not in json.dumps(call) for call in calls)


async def test_synthetic_refund_and_session_survive_playground_restart(monkeypatch):
    async with playground(monkeypatch) as (_, gateway, _, _, _, credentials, orders):
        username, _, password = credentials
        order, _ = orders

        def make_app():
            return create_playground(gateway_transport=httpx.ASGITransport(app=gateway))

        app = make_app()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://playground') as client:
                headers = await login(client, username, password)
                response = await client.post('/api/playground/chat', headers=headers,
                    json={'message': 'My synthetic order arrived damaged.', 'order_id': str(order),
                          'reason': 'damaged', 'request_refund': True})
                assert response.status_code == 200, response.text
                proposal_id = response.json()['proposal']['proposal_id']
                confirmed = await client.post('/api/playground/confirm', headers=headers,
                                              json={'proposal_id': proposal_id, 'approve': True})
                assert confirmed.status_code == 200

        restarted = make_app()
        async with restarted.router.lifespan_context(restarted):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url='http://playground') as client:
                listed = await client.get('/api/playground/orders', headers=headers)
                assert listed.status_code == 200
                assert [item['id'] for item in listed.json()['items']] == [str(order)]
                repeated = await client.post('/api/playground/confirm', headers=headers,
                                             json={'proposal_id': proposal_id, 'approve': True})
                assert repeated.status_code == 200 and repeated.json() == confirmed.json()
        async with gateway.state.engine.connect() as conn:
            count = (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:id'),
                                        {'id': order})).scalar_one()
            assert count == 1


@pytest.mark.parametrize('requested', [True, False])
async def test_model_cannot_invoke_refund_mutation(monkeypatch, requested):
    async with playground(monkeypatch, malicious=True) as (client, gateway, calls, errors, refs, credentials, orders):
        username, _, password = credentials
        headers = await login(client, username, password)
        response = await client.post('/api/playground/chat', headers=headers, json={
            'message': 'Synthetic order arrived damaged.', 'order_id': str(orders[0]),
            'reason': 'damaged', 'request_refund': requested})
        assert response.status_code == 503
        async with gateway.state.engine.connect() as conn:
            assert (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:id'),
                                       {'id': orders[0]})).scalar_one() == 0
            assert (await conn.execute(text('SELECT count(*) FROM mock_refund_proposals WHERE order_id=:id'),
                                       {'id': orders[0]})).scalar_one() == 0


async def test_session_call_limit_blocks_gateway_dispatch(monkeypatch):
    async with playground(monkeypatch) as (client, gateway, calls, errors, refs, credentials, orders):
        username, _, password = credentials
        headers = await login(client, username, password)
        digest = hashlib.sha256(headers['Authorization'][7:].encode()).hexdigest()
        async with gateway.state.engine.begin() as conn:
            await conn.execute(text('UPDATE mock_sessions SET gateway_calls=16 WHERE token_digest=:digest'),
                               {'digest': digest})
        response = await client.post('/api/playground/chat', headers=headers, json={'message': 'Hello'})
        assert response.status_code == 429
        assert calls == []


async def test_logout_revokes_session(monkeypatch):
    async with playground(monkeypatch) as (client, gateway, calls, errors, refs, credentials, orders):
        username, _, password = credentials
        headers = await login(client, username, password)
        async with gateway.state.engine.begin() as conn:
            proposal = await propose_refund(conn, headers['Authorization'][7:], orders[0], 'damaged')
        assert (await client.post('/api/playground/logout', headers=headers)).status_code == 200
        assert (await client.get('/api/playground/orders', headers=headers)).status_code == 401
        assert (await client.post('/api/playground/chat', headers=headers,
                                  json={'message': 'Hello'})).status_code == 401
        assert (await client.post('/api/playground/confirm', headers=headers,
                                  json={'proposal_id': str(proposal['proposal_id']), 'approve': True})).status_code == 401
        async with gateway.state.engine.connect() as conn:
            assert (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:id'),
                                       {'id': orders[0]})).scalar_one() == 0
        assert calls == []

async def test_playground_session_cannot_be_used_with_another_gateway_team(monkeypatch):
    async with playground(monkeypatch) as (client, gateway, calls, errors, refs, credentials, orders):
        headers = await login(client, credentials[0], credentials[2])
        app = client._transport.app
        original = app.state.team_id
        try:
            app.state.team_id = uuid4()
            assert (await client.get('/api/playground/orders', headers=headers)).status_code == 401
            assert (await client.post('/api/playground/chat', headers=headers, json={'message': 'Hello'})).status_code == 401
            assert calls == []
        finally:
            app.state.team_id = original


async def test_model_cannot_read_another_customers_order(monkeypatch):
    async with playground(monkeypatch, target_other=True) as (client, gateway, calls, errors, refs, credentials, orders):
        username, _, password = credentials
        headers = await login(client, username, password)
        response = await client.post('/api/playground/chat', headers=headers, json={'message': 'Look up an order.'})
        assert response.status_code == 200, (response.text, errors)
        assert len(calls) == 1
        assert "couldn't find that order" in response.json()['reply']


async def test_invalid_model_order_reference_cannot_create_a_proposal(monkeypatch):
    async with playground(monkeypatch, target_other=True) as (client, gateway, calls, errors, _, credentials, orders):
        headers = await login(client, credentials[0], credentials[2])
        response = await client.post('/api/playground/chat', headers=headers, json={
            'message': 'My synthetic order arrived damaged.', 'order_id': str(orders[0]),
            'reason': 'damaged', 'request_refund': True})
        assert response.status_code == 200, (response.text, errors)
        assert response.json()['proposal'] is None
        assert "couldn't find that order" in response.json()['reply']
        async with gateway.state.engine.connect() as conn:
            assert (await conn.execute(text('SELECT count(*) FROM mock_refund_proposals WHERE order_id=:id'),
                                       {'id': orders[0]})).scalar_one() == 0


async def test_unknown_order_returns_clarification(monkeypatch):
    async with playground(monkeypatch, target_unknown=True) as (client, gateway, calls, errors, refs, credentials, orders):
        username, _, password = credentials
        headers = await login(client, username, password)
        response = await client.post('/api/playground/chat', headers=headers, json={'message': 'Where is my order?'})
        assert response.status_code == 200, (response.text, errors)
        assert 'select one of your synthetic orders' in response.json()['reply']
        assert response.json()['proposal'] is None
        assert len(calls) == 1


async def test_missing_order_can_be_clarified_without_a_proposal(monkeypatch):
    async with playground(monkeypatch, missing_order=True) as (client, gateway, calls, errors, refs, credentials, orders):
        username, _, password = credentials
        headers = await login(client, username, password)
        response = await client.post('/api/playground/chat', headers=headers, json={'message': 'Where is my order?'})
        assert response.status_code == 200, (response.text, errors)
        assert 'select a synthetic order' in response.json()['reply']
        assert response.json()['proposal'] is None


async def test_login_throttle(monkeypatch):
    monkeypatch.setattr('apps.refund_agent.main.time', SimpleNamespace(time=lambda: 123456780))
    async with playground(monkeypatch) as (client, gateway, calls, errors, refs, credentials, orders):
        username, _, _ = credentials
        for _ in range(10):
            assert (await client.post('/api/playground/session',
                                      json={'login': username, 'password': 'wrong'})).status_code == 401
        response = await client.post('/api/playground/session', json={'login': username, 'password': 'wrong'})
        assert response.status_code == 429


async def test_playground_assets_are_available(monkeypatch):
    async with playground(monkeypatch) as (client, gateway, calls, errors, refs, credentials, orders):
        page = await client.get('/playground')
        script = await client.get('/playground-assets/app.js')
        assert page.status_code == 200 and 'Synthetic orders only' in page.text
        assert "script-src 'self'" in page.headers['content-security-policy']
        assert script.status_code == 200 and 'textContent' in script.text


async def test_provision_demo_creates_synthetic_orders_without_printing_password(monkeypatch, capsys):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL required')
    username, password = 'synthetic-' + uuid4().hex, 'synthetic-private-password'
    monkeypatch.setenv('REFUND_DEMO_LOGIN', username)
    monkeypatch.setenv('REFUND_DEMO_PASSWORD', password)
    engine = create_async_engine(os.environ['DATABASE_URL'])
    try:
        await provision_demo()
        output = capsys.readouterr().out
        assert password not in output and 'Synthetic damaged order:' in output
        async with engine.connect() as conn:
            customer = (await conn.execute(text(
                'SELECT id,password_hash FROM mock_customers WHERE login=:login'),
                {'login': username})).mappings().one()
            assert password not in customer['password_hash']
            assert (await conn.execute(text('SELECT count(*) FROM mock_orders WHERE customer_id=:id'),
                                       {'id': customer['id']})).scalar_one() == 2
    finally:
        async with engine.begin() as conn:
            await conn.execute(text('''DELETE FROM mock_orders WHERE customer_id IN
                (SELECT id FROM mock_customers WHERE login=:login)'''), {'login': username})
            await conn.execute(text('DELETE FROM mock_customers WHERE login=:login'), {'login': username})
        await engine.dispose()
