import asyncio
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from apps.gateway.budgets import BudgetExceeded, InvalidAttempt, mark_possibly_sent, mark_unknown, release_prepared, reserve_attempt, settle_attempt

pytestmark = pytest.mark.asyncio


async def test_concurrent_reservations_and_idempotent_settlement():
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("isolated local PostgreSQL required")
    engine = create_async_engine(os.environ["DATABASE_URL"], pool_size=5)
    team, global_period, team_period = uuid4(), uuid4(), uuid4()
    start = datetime.now(timezone.utc)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("INSERT INTO teams (id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,1,'[]')"), {"id": team})
            for period, owner in ((global_period, None), (team_period, team)):
                await connection.execute(text("""
                    INSERT INTO budget_periods (id,team_id,period_start,period_end,limit_tokens,limit_inr)
                    VALUES (:id,:team,:start,:end,100,1)
                """), {"id": period, "team": owner, "start": start, "end": start + timedelta(days=1)})

        async def attempt():
            identifier = uuid4()
            try:
                async with engine.begin() as connection:
                    await reserve_attempt(connection, attempt_id=identifier, team_id=team, global_period_id=global_period,
                                          team_period_id=team_period, tokens=60, amount_inr=Decimal("0.6"),
                                          price_snapshot={"version": "synthetic"})
                return identifier
            except BudgetExceeded:
                return None

        outcomes = await asyncio.gather(attempt(), attempt())
        winners = [value for value in outcomes if value is not None]
        assert len(winners) == 1
        winner = winners[0]
        async with engine.begin() as connection:
            row = (await connection.execute(text("SELECT reserved_tokens,reserved_inr FROM budget_periods WHERE id=:id"),
                                            {"id": team_period})).one()
            assert row.reserved_tokens == 60 and row.reserved_inr == Decimal("0.6")
            await mark_possibly_sent(connection, winner)
            await mark_unknown(connection, winner)
            assert await settle_attempt(connection, winner, actual_tokens=45, actual_inr=Decimal("0.45"))
            assert not await settle_attempt(connection, winner, actual_tokens=45, actual_inr=Decimal("0.45"))
        async with engine.connect() as connection:
            ledger = (await connection.execute(text("SELECT count(*) FROM usage_ledger WHERE attempt_id=:id"),
                                               {"id": winner})).scalar_one()
            assert ledger == 1
            row = (await connection.execute(text("SELECT spent_tokens,spent_inr,reserved_tokens,reserved_inr FROM budget_periods WHERE id=:id"),
                                            {"id": global_period})).one()
            assert tuple(row) == (45, Decimal("0.45"), 0, Decimal("0"))
        async with engine.begin() as connection:
            prepared = uuid4()
            await reserve_attempt(connection, attempt_id=prepared, team_id=team, global_period_id=global_period,
                                  team_period_id=team_period, tokens=20, amount_inr=Decimal("0.2"), price_snapshot={})
            assert await release_prepared(connection, prepared)
            assert not await release_prepared(connection, prepared)
        async with engine.begin() as connection:
            with pytest.raises(InvalidAttempt):
                await release_prepared(connection, winner)
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM usage_ledger WHERE team_id=:team"), {"team": team})
            await connection.execute(text("DELETE FROM usage_attempts WHERE team_id=:team"), {"team": team})
            await connection.execute(text("DELETE FROM budget_periods WHERE id IN (:g,:t)"), {"g": global_period, "t": team_period})
            await connection.execute(text("DELETE FROM teams WHERE id=:id"), {"id": team})
        await engine.dispose()
async def test_recovery_preserves_possibly_sent_reservation():
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("isolated local PostgreSQL required")
    from apps.gateway.recovery import recover_stale_attempts
    engine = create_async_engine(os.environ["DATABASE_URL"], pool_size=5)
    team, global_period, team_period = uuid4(), uuid4(), uuid4()
    prepared, sent = uuid4(), uuid4()
    start = datetime.now(timezone.utc)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("INSERT INTO teams (id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,2,'[]')"), {"id": team})
            for period, owner in ((global_period, None), (team_period, team)):
                await connection.execute(text("""
                    INSERT INTO budget_periods (id,team_id,period_start,period_end,limit_tokens,limit_inr)
                    VALUES (:id,:team,:start,:end,100,2)
                """), {"id": period, "team": owner, "start": start, "end": start + timedelta(days=1)})
            for attempt in (prepared, sent):
                await reserve_attempt(connection, attempt_id=attempt, team_id=team,
                    global_period_id=global_period, team_period_id=team_period,
                    tokens=20, amount_inr=Decimal("0.2"), price_snapshot={"version":"synthetic"})
            await mark_possibly_sent(connection, sent)
            await connection.execute(text("UPDATE usage_attempts SET updated_at=:old WHERE id IN (:a,:b)"),
                                     {"old": start - timedelta(minutes=5), "a": prepared, "b": sent})
        # Other stale test rows may exist; assert this team's persisted state rather than global counts.
        await recover_stale_attempts(engine, now=start, stale_seconds=180, limit=1000)
        async with engine.connect() as connection:
            rows = (await connection.execute(text("SELECT id,status FROM usage_attempts WHERE id IN (:a,:b)"),
                                             {"a":prepared,"b":sent})).all()
            assert dict(rows)=={prepared:"RELEASED",sent:"UNKNOWN"}
            period = (await connection.execute(text("SELECT reserved_tokens,reserved_inr FROM budget_periods WHERE id=:id"),
                                               {"id":team_period})).one()
            assert period.reserved_tokens==20 and period.reserved_inr==Decimal("0.2")
        async with engine.begin() as connection:
            assert await settle_attempt(connection,sent,actual_tokens=10,actual_inr=Decimal("0.1"))
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM usage_ledger WHERE team_id=:team"), {"team":team})
            await connection.execute(text("DELETE FROM usage_attempts WHERE team_id=:team"), {"team":team})
            await connection.execute(text("DELETE FROM budget_periods WHERE id IN (:g,:t)"), {"g":global_period,"t":team_period})
            await connection.execute(text("DELETE FROM teams WHERE id=:id"), {"id":team})
        await engine.dispose()

async def test_overrun_records_actual_and_blocks_further_admission():
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("isolated local PostgreSQL required")
    from apps.gateway.budgets import ReconciliationRequired
    engine = create_async_engine(os.environ["DATABASE_URL"])
    team, global_period, team_period, attempt = uuid4(), uuid4(), uuid4(), uuid4()
    start = datetime.now(timezone.utc)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("INSERT INTO teams (id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,10,'[]')"), {"id":team})
            for period, owner in ((global_period,None),(team_period,team)):
                await connection.execute(text("""
                    INSERT INTO budget_periods(id,team_id,period_start,period_end,limit_tokens,limit_inr)
                    VALUES (:id,:owner,:start,:end,1000,10)
                """),{"id":period,"owner":owner,"start":start,"end":start+timedelta(days=1)})
            await reserve_attempt(connection,attempt_id=attempt,team_id=team,global_period_id=global_period,
                                  team_period_id=team_period,tokens=10,amount_inr=Decimal("0.1"),price_snapshot={})
            await mark_possibly_sent(connection,attempt)
            await settle_attempt(connection,attempt,actual_tokens=11,actual_inr=Decimal("0.11"))
            row=(await connection.execute(text("SELECT reservation_exceeded FROM usage_attempts WHERE id=:id"),{"id":attempt})).one()
            assert row.reservation_exceeded
        async with engine.begin() as connection:
            with pytest.raises(ReconciliationRequired):
                await reserve_attempt(connection,attempt_id=uuid4(),team_id=team,global_period_id=global_period,
                                      team_period_id=team_period,tokens=1,amount_inr=Decimal("0.01"),price_snapshot={})
            rows=(await connection.execute(text("SELECT admission_blocked FROM budget_periods WHERE id IN (:g,:t)"),
                                           {"g":global_period,"t":team_period})).scalars().all()
            assert rows == [True,True]
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM usage_ledger WHERE team_id=:team"),{"team":team})
            await connection.execute(text("DELETE FROM usage_attempts WHERE team_id=:team"),{"team":team})
            await connection.execute(text("DELETE FROM budget_periods WHERE id IN (:g,:t)"),{"g":global_period,"t":team_period})
            await connection.execute(text("DELETE FROM teams WHERE id=:id"),{"id":team})
        await engine.dispose()

async def test_operator_reconciliation_and_discrepancy_review():
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("isolated local PostgreSQL required")
    from apps.gateway.budgets import hold_uncertain_usage
    from apps.gateway.reconciliation import acknowledge_discrepancy, settle_from_statement
    engine = create_async_engine(os.environ["DATABASE_URL"])
    team, global_period, team_period, attempt, reviewer = (uuid4() for _ in range(5))
    start = datetime.now(timezone.utc)
    async with engine.connect() as connection:
        transaction=await connection.begin()
        try:
            await connection.execute(text("INSERT INTO teams (id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,10,'[]')"),{"id":team})
            for period,owner in ((global_period,None),(team_period,team)):
                await connection.execute(text("""
                    INSERT INTO budget_periods(id,team_id,period_start,period_end,limit_tokens,limit_inr)
                    VALUES (:id,:owner,:start,:end,1000,10)
                """),{"id":period,"owner":owner,"start":start,"end":start+timedelta(days=1)})
            await reserve_attempt(connection,attempt_id=attempt,team_id=team,global_period_id=global_period,
                                  team_period_id=team_period,tokens=100,amount_inr=Decimal("1"),price_snapshot={})
            await mark_possibly_sent(connection,attempt)
            reported={"prompt_tokens":50,"completion_tokens":10,"total_tokens":60,
                      "prompt_tokens_details":{"cache_write_tokens":4}}
            await hold_uncertain_usage(connection,attempt,actual_model="synthetic-model",reported_usage=reported,block_admission=True)
            assert await settle_from_statement(connection,attempt_id=attempt,reviewer_id=reviewer,
                                                actual_tokens=60,actual_inr=Decimal("0.6"))
            assert not await settle_from_statement(connection,attempt_id=attempt,reviewer_id=reviewer,
                                                    actual_tokens=60,actual_inr=Decimal("0.6"))
            row=(await connection.execute(text("SELECT reported_usage,actual_model FROM usage_attempts WHERE id=:id"),{"id":attempt})).one()
            assert row.reported_usage==reported and row.actual_model=="synthetic-model"
            assert await acknowledge_discrepancy(connection,attempt_id=attempt,reviewer_id=reviewer)
            assert not await acknowledge_discrepancy(connection,attempt_id=attempt,reviewer_id=reviewer)
            rows=(await connection.execute(text("SELECT admission_blocked FROM budget_periods WHERE id IN (:g,:t)"),
                                           {"g":global_period,"t":team_period})).scalars().all()
            assert rows==[False,False]
            count=(await connection.execute(text("SELECT count(*) FROM financial_reviews WHERE attempt_id=:id"),{"id":attempt})).scalar_one()
            assert count==2
        finally:
            await transaction.rollback()
    await engine.dispose()

@pytest.mark.parametrize("limiting_cap", ["stored", "configured_money", "configured_tokens"])
async def test_global_budget_is_atomic_across_distinct_teams(limiting_cap):
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("isolated local PostgreSQL required")
    engine=create_async_engine(os.environ["DATABASE_URL"],pool_size=5)
    teams=[uuid4(),uuid4()]
    global_period=uuid4()
    periods=[uuid4(),uuid4()]
    start=datetime.now(timezone.utc)
    try:
        async with engine.begin() as connection:
            for team in teams:
                await connection.execute(text("INSERT INTO teams (id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,10,'[]')"),{"id":team})
            for period,owner in [(global_period,None),*zip(periods,teams)]:
                await connection.execute(text("""
                    INSERT INTO budget_periods(id,team_id,period_start,period_end,limit_tokens,limit_inr)
                    VALUES (:id,:owner,:start,:end,:tokens,:money)
                """),{"id":period,"owner":owner,"start":start,"end":start+timedelta(days=1),
                       "tokens": 200 if owner is None and limiting_cap != "stored" else 100,
                       "money": 2 if owner is None and limiting_cap != "stored" else 1})
        async def reserve_for(index):
            try:
                async with engine.begin() as connection:
                    await reserve_attempt(connection,attempt_id=uuid4(),team_id=teams[index],
                        global_period_id=global_period,team_period_id=periods[index],
                        tokens=60,amount_inr=Decimal("0.6"),price_snapshot={},
                        global_limit_inr=Decimal("1") if limiting_cap == "configured_money" else None,
                        global_token_limit=100 if limiting_cap == "configured_tokens" else None)
                return True
            except BudgetExceeded:
                return False
        assert sum(await asyncio.gather(reserve_for(0),reserve_for(1))) == 1
        async with engine.connect() as connection:
            row=(await connection.execute(text("SELECT reserved_tokens,reserved_inr FROM budget_periods WHERE id=:id"),
                                           {"id":global_period})).one()
            assert row.reserved_tokens==60 and row.reserved_inr==Decimal("0.6")
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM usage_attempts WHERE team_id IN (:a,:b)"),{"a":teams[0],"b":teams[1]})
            await connection.execute(text("DELETE FROM budget_periods WHERE id IN (:g,:a,:b)"),
                                     {"g":global_period,"a":periods[0],"b":periods[1]})
            await connection.execute(text("DELETE FROM teams WHERE id IN (:a,:b)"),{"a":teams[0],"b":teams[1]})
        await engine.dispose()
