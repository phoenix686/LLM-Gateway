"""Catalog decisions against PostgreSQL using rolled-back synthetic rows."""
import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from apps.gateway.catalog import ModelDenied, RoutingRequest, bootstrap_test_catalog, resolve_routing

pytestmark = pytest.mark.asyncio


async def test_versioned_catalog_filters_and_ranks_by_team_policy():
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("isolated PostgreSQL required")
    engine = create_async_engine(os.environ["DATABASE_URL"])
    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            token = uuid4().hex
            first, second = "test-a-"+token, "test-b-"+token
            team, prompt = uuid4(), uuid4()
            await connection.execute(text(
                "INSERT INTO teams (id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,100,'[]')"
            ), {"id":team})
            for model in (first, second):
                await connection.execute(text("""
                    INSERT INTO models (id,provider,upstream_model_id,capabilities,enabled)
                    VALUES (:id,'anthropic',:id,CAST(:caps AS JSON),true)
                """), {"id":model,"caps":json.dumps({"chat":True,"stream":True,"tools":True})})
            await bootstrap_test_catalog(connection, {first:None, second:None})
            # Immutable price versions are inserted rather than edited.
            for model, input_price, output_price in ((first,"1","9"),(second,"2","1")):
                await connection.execute(text("""
                    INSERT INTO model_prices(id,model_id,version,input_token_ceiling,input_usd_per_million,
                                             output_usd_per_million,source,effective_at)
                    VALUES (:id,:model,2,131072,:input,:output,'synthetic-test-only',:effective)
                """), {"id":uuid4(),"model":model,"input":input_price,"output":output_price,
                       "effective":datetime.now(timezone.utc)-timedelta(seconds=10)})
            await connection.execute(text("""
                INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models)
                VALUES (:id,:team,1,:model,'cheapest',CAST(:allowed AS JSON))
            """), {"id":uuid4(),"team":team,"model":first,"allowed":json.dumps([first,second])})
            async def choose(requested, request):
                return await resolve_routing(connection,team_id=team,requested_model=requested,request=request,
                    configured_models={first,second},configured_providers={"anthropic"},synthetic=True)
            first_choice = await choose("auto",RoutingRequest(800,10))
            assert first_choice.models[0].candidate.model_id == first
            second_choice = await choose("auto",RoutingRequest(100,200))
            assert second_choice.models[0].candidate.model_id == second
            explicit = await choose(first,RoutingRequest(100,200))
            assert explicit.models[0].candidate.model_id == first
            old_version = (await connection.execute(text("SELECT catalog_version FROM models WHERE id=:id"),{"id":first})).scalar_one()
            await connection.execute(text("UPDATE models SET enabled=false WHERE id=:id"),{"id":first})
            new_version = (await connection.execute(text("SELECT catalog_version FROM models WHERE id=:id"),{"id":first})).scalar_one()
            assert new_version == old_version+1
            snapshots = (await connection.execute(text("SELECT count(*) FROM model_catalog_versions WHERE model_id=:id"),{"id":first})).scalar_one()
            assert snapshots >= 2
            with pytest.raises(ModelDenied):
                await choose(first,RoutingRequest(100,10))
            async with connection.begin_nested() as savepoint:
                with pytest.raises(DBAPIError):
                    await connection.execute(text("UPDATE model_prices SET source='altered' WHERE model_id=:id"),{"id":first})
                await savepoint.rollback()
            async with connection.begin_nested() as savepoint:
                with pytest.raises(DBAPIError):
                    await connection.execute(text("UPDATE policies SET strategy='fastest' WHERE team_id=:id"),{"id":team})
                await savepoint.rollback()
        finally:
            await transaction.rollback()
    await engine.dispose()
