import hashlib
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.auth import password_hash
from apps.refund_agent.main import create_app


@pytest.mark.asyncio
async def test_0038_upgrades_existing_sessions_and_attempts(monkeypatch):
    url = os.getenv('MIGRATION_TEST_DATABASE_URL')
    if not url:
        pytest.skip('MIGRATION_TEST_DATABASE_URL must point to an empty disposable database')
    parsed = make_url(url)
    if parsed.host not in ('127.0.0.1', 'localhost', '::1') or not (parsed.database or '').startswith(
        'tomato_migration_test_'
    ):
        pytest.fail('Migration test requires a loopback-only tomato_migration_test_ database')
    if urlsplit(os.getenv('REDIS_URL', '')).hostname not in ('127.0.0.1', 'localhost', '::1'):
        pytest.fail('Migration test requires loopback-only disposable Redis')

    engine = create_async_engine(url)

    def upgrade(revision):
        env = os.environ.copy()
        env['DATABASE_URL'] = url
        subprocess.run([sys.executable, '-m', 'alembic', 'upgrade', revision], env=env, check=True)

    try:
        async with engine.connect() as conn:
            empty = (await conn.execute(text('''
                SELECT NOT EXISTS (
                    SELECT 1 FROM information_schema.tables WHERE table_schema='public'
                )
            '''))).scalar_one()
        if not empty:
            pytest.fail('Migration test database must be empty')
        upgrade('0037')

        team, other_team, customer, order, session = (uuid4() for _ in range(5))
        global_period, team_period = uuid4(), uuid4()
        matching, wrong_team, missing = (uuid4() for _ in range(3))
        request, other_request = uuid4(), uuid4()
        proposal, refund = uuid4(), uuid4()
        old_token = 'demo_synthetic_old_session'
        key = 'tm_synthetic_migration_key'
        password = 'synthetic-migration-password'
        now = datetime.now(timezone.utc)
        async with engine.begin() as conn:
            for identity in (team, other_team):
                await conn.execute(text('''
                    INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics)
                    VALUES (:id,'synthetic migration team',60,100,'[]')
                '''), {'id': identity})
            await conn.execute(text('''
                INSERT INTO team_keys(id,team_id,digest) VALUES (:id,:team,:digest)
            '''), {'id': uuid4(), 'team': team, 'digest': hashlib.sha256(key.encode()).hexdigest()})
            await conn.execute(text('''
                INSERT INTO mock_customers(id,login,password_hash) VALUES (:id,'synthetic-migration',:hash)
            '''), {'id': customer, 'hash': password_hash(password)})
            await conn.execute(text('''
                INSERT INTO mock_orders(id,customer_id,status,paid_paise,delivered_at)
                VALUES (:id,:customer,'delivered',1000,:now)
            '''), {'id': order, 'customer': customer, 'now': now})
            await conn.execute(text('''
                INSERT INTO mock_sessions(id,customer_id,token_digest,expires_at)
                VALUES (:id,:customer,:digest,:expires)
            '''), {'id': session, 'customer': customer,
                   'digest': hashlib.sha256(old_token.encode()).hexdigest(), 'expires': now + timedelta(hours=1)})
            await conn.execute(text('''
                INSERT INTO mock_refund_proposals(id,session_id,order_id,amount_paise,reason,
                    proposal_hash,expires_at,status)
                VALUES (:id,:session,:order,1000,'damaged',:hash,:expires,'APPROVED')
            '''), {'id': proposal, 'session': session, 'order': order, 'hash': 'a' * 64,
                   'expires': now + timedelta(minutes=10)})
            await conn.execute(text('''
                INSERT INTO mock_refunds(id,order_id,session_id,proposal_id,amount_paise)
                VALUES (:id,:order,:session,:proposal,1000)
            '''), {'id': refund, 'order': order, 'session': session, 'proposal': proposal})
            for period, owner in ((global_period, None), (team_period, team)):
                await conn.execute(text('''
                    INSERT INTO budget_periods(id,team_id,period_start,period_end,limit_tokens,limit_inr)
                    VALUES (:id,:team,:start,:end,1000,100)
                '''), {'id': period, 'team': owner, 'start': now - timedelta(days=1),
                       'end': now + timedelta(days=1)})
            for attempt, request_id in ((matching, request), (wrong_team, other_request), (missing, uuid4())):
                await conn.execute(text('''
                    INSERT INTO usage_attempts(id,team_id,team_period_id,global_period_id,
                        reserved_tokens,reserved_inr,status,price_snapshot,request_id,ordinal)
                    VALUES (:id,:team,:tp,:gp,1,1,'PREPARED','{}',:request,1)
                '''), {'id': attempt, 'team': team, 'tp': team_period, 'gp': global_period,
                       'request': request_id})
            for trace_team, request_id, ref in ((team, request, 'a' * 64),
                                                 (other_team, other_request, 'b' * 64)):
                await conn.execute(text('''
                    INSERT INTO request_traces(event_id,request_id,team_id,http_status,latency_ms,
                                               started_at,finished_at,session_ref)
                    VALUES (:id,:request,:team,200,1,:now,:now,:ref)
                '''), {'id': uuid4(), 'request': request_id, 'team': trace_team, 'now': now, 'ref': ref})

        upgrade('0038')
        async with engine.connect() as conn:
            assert (await conn.execute(text('SELECT version_num FROM alembic_version'))).scalar_one() == '0038'
            old = (await conn.execute(text('''
                SELECT team_id,session_ref FROM mock_sessions WHERE id=:id
            '''), {'id': session})).one()
            assert old == (None, None)
            refs = dict((await conn.execute(text('''
                SELECT id,session_ref FROM usage_attempts WHERE id IN (:a,:b,:c)
            '''), {'a': matching, 'b': wrong_team, 'c': missing})).all())
            assert refs == {matching: 'a' * 64, wrong_team: None, missing: None}
            assert (await conn.execute(text('SELECT session_id FROM mock_refunds WHERE id=:id'),
                                       {'id': refund})).scalar_one() == session

        monkeypatch.setenv('DATABASE_URL', url)
        monkeypatch.setenv('REFUND_GATEWAY_KEY', key)
        monkeypatch.setenv('GATEWAY_INTERNAL_URL', 'http://synthetic-gateway/v1/')
        app = create_app(gateway_transport=httpx.MockTransport(
            lambda _request: pytest.fail('Migration test must not call a provider')
        ))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('migration-test', 1234)),
                                         base_url='http://playground') as client:
                response = await client.get('/api/playground/orders', headers={'Authorization': 'Bearer ' + old_token})
                assert response.status_code == 401
                response = await client.post('/api/playground/confirm',
                                             headers={'Authorization': 'Bearer ' + old_token},
                                             json={'proposal_id': str(proposal), 'approve': True})
                assert response.status_code == 401
                response = await client.post('/api/playground/session',
                                             json={'login': 'synthetic-migration', 'password': password})
                assert response.status_code == 200
                new_token = response.json()['token']
                response = await client.get('/api/playground/orders',
                                            headers={'Authorization': 'Bearer ' + new_token})
                assert response.status_code == 200
                assert [item['id'] for item in response.json()['items']] == [str(order)]
                response = await client.post('/api/playground/confirm',
                                             headers={'Authorization': 'Bearer ' + new_token},
                                             json={'proposal_id': str(proposal), 'approve': True})
                assert response.status_code == 409
                async with engine.connect() as conn:
                    new_session = (await conn.execute(text('''
                        SELECT team_id,session_ref FROM mock_sessions WHERE token_digest=:digest
                    '''), {'digest': hashlib.sha256(new_token.encode()).hexdigest()})).one()
                    assert new_session.team_id == team and new_session.session_ref
    finally:
        await engine.dispose()
