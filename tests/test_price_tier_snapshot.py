"""Billing uses actual usage against the tiers visible before each request."""
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from apps.gateway.keys import key_digest
from apps.gateway.main import create_app

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(60)]


async def test_actual_tier_is_pinned_before_provider_call(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','true')
    model='test-tier-'+uuid4().hex
    class SyntheticScanner:
        def request(self, body, topics):
            return body, False
        def response(self, body, topics=()):
            return body
    app=None
    async def handler(request):
        # A late, backdated insertion must not alter the already pinned price view.
        async with app.state.engine.begin() as connection:
            await connection.execute(text('''
                INSERT INTO model_prices(id,model_id,version,input_token_ceiling,input_usd_per_million,
                    output_usd_per_million,source,effective_at)
                VALUES (:id,:model,4,100000,9,9,'synthetic-test-only',:effective)
            '''),{'id':uuid4(),'model':model,'effective':datetime.now(timezone.utc)-timedelta(seconds=10)})
        return httpx.Response(200,json={'id':'msg_synthetic','model':model,
            'content':[{'type':'text','text':'ok'}],'stop_reason':'end_turn',
            'usage':{'input_tokens':3,'output_tokens':2}})
    app=create_app(upstream_transport=httpx.MockTransport(handler),synthetic_models={'anthropic':model},
                   privacy_factory=SyntheticScanner)
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as connection:
            for version,ceiling,input_price,output_price in ((2,100000,'0.1','0.5'),(3,131072,'0.5','2.5')):
                await connection.execute(text('''
                    INSERT INTO model_prices(id,model_id,version,input_token_ceiling,input_usd_per_million,
                        output_usd_per_million,source,effective_at)
                    VALUES (:id,:model,:version,:ceiling,:input,:output,'synthetic-test-only',:effective)
                '''),{'id':uuid4(),'model':model,'version':version,'ceiling':ceiling,'input':input_price,
                      'output':output_price,'effective':datetime.now(timezone.utc)-timedelta(seconds=30)})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=(await client.post('/api/eval/team')).json()['api_key']
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                json={'model':'auto','messages':[{'role':'user','content':'x'*100001}],'max_tokens':30})
            assert response.status_code==200
            async with app.state.engine.connect() as connection:
                row=(await connection.execute(text('''
                    SELECT a.price_snapshot,a.settlement_price,l.charge_inr FROM usage_attempts a
                    JOIN usage_ledger l ON l.attempt_id=a.id JOIN team_keys k ON k.team_id=a.team_id
                    WHERE k.digest=:digest
                '''),{'digest':key_digest(key)})).mappings().one()
            assert row['price_snapshot']['price_version']==3
            assert row['settlement_price']['version']==2
            assert row['charge_inr']==Decimal('0.000001300')


async def test_schema_repair_selects_a_suitable_pinned_tier(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','true')
    model='test-repair-tier-'+uuid4().hex
    class SyntheticScanner:
        def request(self, body, topics):
            return body, False
        def response(self, body, topics=()):
            return body
    calls=[]
    def handler(request):
        calls.append(1)
        answer='x'*100001 if len(calls)==1 else '{"ok":true}'
        return httpx.Response(200,json={'id':'msg_synthetic','model':model,
            'content':[{'type':'text','text':answer}],'stop_reason':'end_turn',
            'usage':{'input_tokens':3,'output_tokens':2}})
    app=create_app(upstream_transport=httpx.MockTransport(handler),synthetic_models={'anthropic':model},
                   privacy_factory=SyntheticScanner)
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as connection:
            for version,ceiling,input_price,output_price in ((2,100000,'0.1','0.5'),(3,131072,'0.5','2.5')):
                await connection.execute(text('''
                    INSERT INTO model_prices(id,model_id,version,input_token_ceiling,input_usd_per_million,
                        output_usd_per_million,source,effective_at)
                    VALUES (:id,:model,:version,:ceiling,:input,:output,'synthetic-test-only',:effective)
                '''),{'id':uuid4(),'model':model,'version':version,'ceiling':ceiling,'input':input_price,
                      'output':output_price,'effective':datetime.now(timezone.utc)-timedelta(seconds=30)})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=(await client.post('/api/eval/team')).json()['api_key']
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},json={
                'model':'auto','messages':[{'role':'user','content':'synthetic'}],'max_tokens':30,
                'response_format':{'type':'json_schema','json_schema':{'name':'result',
                    'schema':{'type':'object','properties':{'ok':{'type':'boolean'}},'required':['ok']}}}})
            assert response.status_code==200 and calls==[1,1]
            async with app.state.engine.connect() as connection:
                rows=(await connection.execute(text('''
                    SELECT a.price_snapshot,a.settlement_price,l.charge_inr FROM usage_attempts a
                    JOIN usage_ledger l ON l.attempt_id=a.id JOIN team_keys k ON k.team_id=a.team_id
                    WHERE k.digest=:digest ORDER BY a.ordinal
                '''),{'digest':key_digest(key)})).mappings().all()
            assert [row['price_snapshot']['price_version'] for row in rows]==[2,3]
            assert [row['settlement_price']['version'] for row in rows]==[2,2]
            assert all(row['charge_inr']==Decimal('0.000001300') for row in rows)
