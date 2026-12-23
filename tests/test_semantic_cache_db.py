"""Exercise pgvector cache queries using synthetic text and rolled-back rows."""
import os
import math
from uuid import uuid4
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from apps.gateway.semantic_cache import lookup, store
from scripts.configure_cache import configure

pytestmark = pytest.mark.asyncio


async def test_cache_tenant_scope_expiry_and_similarity():
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("isolated PostgreSQL required")
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                team, other = uuid4(), uuid4()
                for team_id in (team, other):
                    await connection.execute(text("""
                        INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics)
                        VALUES (:id,'synthetic',60,100,'[]')
                    """), {"id":team_id})
                question = "what is the refund policy?"
                vector = [1.0] + [0.0] * 383
                await store(connection, team_id=team, namespace="scope-a", question=question,
                            response={"answer":"synthetic"}, vector=vector, ttl_seconds=60)
                exact = await lookup(connection, team_id=team, namespace="scope-a",
                                     question=question, vector=vector, threshold=0.95)
                assert exact["exact"] and exact["sanitized_response"]["answer"] == "synthetic"
                assert await lookup(connection, team_id=other, namespace="scope-a",
                                    question=question, vector=vector, threshold=0.95) is None
                assert await lookup(connection, team_id=team, namespace="scope-b",
                                    question=question, vector=vector, threshold=0.95) is None
                similar = await lookup(connection, team_id=team, namespace="scope-a",
                    question="what are the refund rules?", vector=vector, threshold=0.95)
                assert similar and not similar["exact"]
                near = [0.98, math.sqrt(1-0.98**2)] + [0.0] * 382
                assert await lookup(connection,team_id=team,namespace="scope-a",
                    question="what are the refund rules?",vector=near,threshold=0.95)
                assert await lookup(connection,team_id=team,namespace="scope-a",
                    question="what are the refund rules?",vector=near,threshold=0.99) is None
                await connection.execute(text("UPDATE semantic_cache SET expires_at=now()-interval '1 second' WHERE team_id=:id"),
                                         {"id":team})
                assert await lookup(connection, team_id=team, namespace="scope-a",
                                    question=question, vector=vector, threshold=0.95) is None
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def test_cache_configuration_creates_new_policy_only_on_apply():
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("isolated PostgreSQL required")
    engine=create_async_engine(os.environ['DATABASE_URL'])
    try:
        async with engine.connect() as connection:
            transaction=await connection.begin()
            try:
                team, model = uuid4(), 'test-cache-'+uuid4().hex
                await connection.execute(text("INSERT INTO teams(id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,100,'[]')"),{'id':team})
                await connection.execute(text("INSERT INTO models(id,provider,upstream_model_id,capabilities,enabled) VALUES (:id,'anthropic',:id,'{}',true)"),{'id':model})
                await connection.execute(text("INSERT INTO policies(id,team_id,version,primary_model_id,allowed_models) VALUES (:id,:team,1,:model,'[]')"),
                                         {'id':uuid4(),'team':team,'model':model})
                assert await configure(connection,team_id=team,enabled=True,threshold=Decimal('0.950'),ttl=60)==2
                assert (await connection.execute(text('SELECT count(*) FROM policies WHERE team_id=:team'),{'team':team})).scalar_one()==1
                assert await configure(connection,team_id=team,enabled=True,threshold=Decimal('0.950'),ttl=60,apply=True)==2
                rows=(await connection.execute(text('SELECT version,cache_enabled,cache_ttl_seconds FROM policies WHERE team_id=:team ORDER BY version'),
                                               {'team':team})).all()
                assert [(row.version,row.cache_enabled) for row in rows]==[(1,False),(2,True)]
                assert rows[1].cache_ttl_seconds==60
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
