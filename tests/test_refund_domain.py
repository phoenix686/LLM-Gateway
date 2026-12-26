import asyncio
import hashlib
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from apps.refund_agent.domain import (
    RefundUnavailable, claim_gateway_call, confirm_refund, create_session, get_order, propose_refund,
)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def shop():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated local PostgreSQL required')
    engine = create_async_engine(os.environ['DATABASE_URL'], pool_size=5)
    now = datetime.now(timezone.utc)
    alice, bob = uuid4(), uuid4()
    orders = {name: uuid4() for name in ('damaged', 'old', 'future', 'cancelled', 'unpaid', 'bob')}
    async with engine.begin() as conn:
        for customer in (alice, bob):
            await conn.execute(text('INSERT INTO mock_customers (id) VALUES (:id)'), {'id': customer})
        for name, customer, status, paid, delivered in (
            ('damaged', alice, 'delivered', 12345, now - timedelta(days=2)),
            ('old', alice, 'delivered', 100, now - timedelta(days=8)),
            ('future', alice, 'delivered', 100, now + timedelta(days=1)),
            ('cancelled', alice, 'cancelled', 500, None),
            ('unpaid', alice, 'cancelled', 0, None),
            ('bob', bob, 'delivered', 750, now - timedelta(days=1)),
        ):
            await conn.execute(text('''
                INSERT INTO mock_orders (id, customer_id, status, paid_paise, delivered_at)
                VALUES (:id, :customer, :status, :paid, :delivered)
            '''), {'id': orders[name], 'customer': customer, 'status': status,
                   'paid': paid, 'delivered': delivered})
        tokens = [await create_session(conn, customer, now=now) for customer in (alice, bob, alice)]
    try:
        yield engine, now, orders, tokens
    finally:
        async with engine.begin() as conn:
            params = {'alice': alice, 'bob': bob}
            await conn.execute(text('''DELETE FROM mock_refunds WHERE order_id IN
                (SELECT id FROM mock_orders WHERE customer_id IN (:alice,:bob))'''), params)
            await conn.execute(text('''DELETE FROM mock_refund_proposals WHERE session_id IN
                (SELECT id FROM mock_sessions WHERE customer_id IN (:alice,:bob))'''), params)
            await conn.execute(text('DELETE FROM mock_sessions WHERE customer_id IN (:alice,:bob)'), params)
            await conn.execute(text('DELETE FROM mock_orders WHERE customer_id IN (:alice,:bob)'), params)
            await conn.execute(text('DELETE FROM mock_customers WHERE id IN (:alice,:bob)'), params)
        await engine.dispose()


async def test_confirmed_refund_is_exact_and_idempotent(shop):
    engine, now, orders, (alice, _, _) = shop
    async with engine.begin() as conn:
        assert (await get_order(conn, alice, orders['damaged'], now=now))['paid_paise'] == 12345
        proposal = await propose_refund(conn, alice, orders['damaged'], 'damaged', now=now)
        assert proposal['amount_paise'] == 12345
    async with engine.begin() as conn:
        first = await confirm_refund(conn, alice, proposal['proposal_id'], True, now=now)
    async with engine.begin() as conn:
        second = await confirm_refund(conn, alice, proposal['proposal_id'], True, now=now)
        count = (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:order_id'),
                                    {'order_id': orders['damaged']})).scalar_one()
    assert first == second and first['amount_paise'] == 12345 and count == 1


@pytest.mark.parametrize(('name', 'reason'), [
    ('old', 'damaged'), ('future', 'damaged'), ('unpaid', 'cancelled'),
    ('cancelled', 'damaged'), ('damaged', 'cancelled'),
])
async def test_ineligible_order_is_not_refunded(shop, name, reason):
    engine, now, orders, (alice, _, _) = shop
    with pytest.raises(RefundUnavailable):
        async with engine.begin() as conn:
            await propose_refund(conn, alice, orders[name], reason, now=now)
    async with engine.connect() as conn:
        assert (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:order_id'),
                                   {'order_id': orders[name]})).scalar_one() == 0


async def test_cancelled_paid_order_can_be_denied(shop):
    engine, now, orders, (alice, _, _) = shop
    async with engine.begin() as conn:
        proposal = await propose_refund(conn, alice, orders['cancelled'], 'cancelled', now=now)
        result = await confirm_refund(conn, alice, proposal['proposal_id'], False, now=now)
        assert result == {'status': 'DENIED'}
        assert await confirm_refund(conn, alice, proposal['proposal_id'], False, now=now) == result
    with pytest.raises(RefundUnavailable):
        async with engine.begin() as conn:
            await confirm_refund(conn, alice, proposal['proposal_id'], True, now=now)
    async with engine.connect() as conn:
        assert (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:order_id'),
                                   {'order_id': orders['cancelled']})).scalar_one() == 0


async def test_paid_cancellation_and_window_boundary_are_eligible(shop):
    engine, now, orders, (alice, _, _) = shop
    async with engine.begin() as conn:
        proposal = await propose_refund(conn, alice, orders['cancelled'], 'cancelled', now=now)
        result = await confirm_refund(conn, alice, proposal['proposal_id'], True, now=now)
        assert result['amount_paise'] == 500
        await conn.execute(text('UPDATE mock_orders SET delivered_at=:delivered WHERE id=:id'),
                           {'id': orders['damaged'], 'delivered': now - timedelta(days=7)})
        boundary = await propose_refund(conn, alice, orders['damaged'], 'damaged', now=now)
        assert boundary['amount_paise'] == 12345


async def test_cross_customer_and_cross_session_are_denied(shop):
    engine, now, orders, (alice, bob, other_alice) = shop
    with pytest.raises(RefundUnavailable):
        async with engine.begin() as conn:
            await get_order(conn, alice, orders['bob'], now=now)
    with pytest.raises(RefundUnavailable):
        async with engine.begin() as conn:
            await propose_refund(conn, alice, uuid4(), 'damaged', now=now)
    async with engine.begin() as conn:
        proposal = await propose_refund(conn, alice, orders['damaged'], 'damaged', now=now)
    for token in (bob, other_alice, 'demo_invalid'):
        with pytest.raises(RefundUnavailable):
            async with engine.begin() as conn:
                await confirm_refund(conn, token, proposal['proposal_id'], True, now=now)


async def test_expired_or_changed_proposal_cannot_refund(shop):
    engine, now, orders, (alice, _, _) = shop
    async with engine.begin() as conn:
        proposal = await propose_refund(conn, alice, orders['damaged'], 'damaged', now=now)
    with pytest.raises(RefundUnavailable):
        async with engine.begin() as conn:
            await confirm_refund(conn, alice, proposal['proposal_id'], True, now=now + timedelta(minutes=10))
    async with engine.begin() as conn:
        await conn.execute(text('UPDATE mock_orders SET paid_paise=100 WHERE id=:id'),
                           {'id': orders['damaged']})
    with pytest.raises(RefundUnavailable):
        async with engine.begin() as conn:
            await confirm_refund(conn, alice, proposal['proposal_id'], True, now=now)
    async with engine.begin() as conn:
        await conn.execute(text('UPDATE mock_orders SET paid_paise=12345 WHERE id=:id'),
                           {'id': orders['damaged']})
        await conn.execute(text('UPDATE mock_refund_proposals SET amount_paise=1 WHERE id=:id'),
                           {'id': proposal['proposal_id']})
    with pytest.raises(RefundUnavailable):
        async with engine.begin() as conn:
            await confirm_refund(conn, alice, proposal['proposal_id'], True, now=now)


async def test_explicit_decision_and_session_expiry_are_required(shop):
    engine, now, orders, (alice, _, _) = shop
    async with engine.begin() as conn:
        proposal = await propose_refund(conn, alice, orders['damaged'], 'damaged', now=now)
    with pytest.raises(ValueError):
        async with engine.begin() as conn:
            await confirm_refund(conn, alice, proposal['proposal_id'], 'yes', now=now)
    with pytest.raises(RefundUnavailable):
        async with engine.begin() as conn:
            await get_order(conn, alice, orders['damaged'], now=now + timedelta(hours=1))


async def test_confirmation_waits_for_inflight_revocation(shop):
    engine, _, orders, (alice, _, _) = shop
    async with engine.begin() as conn:
        proposal = await propose_refund(conn, alice, orders['damaged'], 'damaged')
    async with engine.connect() as conn:
        transaction = await conn.begin()
        await conn.execute(text('UPDATE mock_sessions SET revoked_at=now() WHERE token_digest=:digest'),
                           {'digest': hashlib.sha256(alice.encode()).hexdigest()})
        async def confirm():
            try:
                async with engine.begin() as other:
                    return await confirm_refund(other, alice, proposal['proposal_id'], True)
            except RefundUnavailable:
                return None
        pending = asyncio.create_task(confirm())
        try:
            await asyncio.sleep(0.1)
            assert not pending.done()
        finally:
            await transaction.commit()
        assert await pending is None
    async with engine.connect() as conn:
        assert (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:id'),
                                   {'id': orders['damaged']})).scalar_one() == 0


async def test_confirmation_rechecks_session_expiry_after_lock_wait(shop):
    engine, _, orders, (alice, _, _) = shop
    async with engine.begin() as conn:
        proposal = await propose_refund(conn, alice, orders['damaged'], 'damaged')
    async with engine.connect() as conn:
        transaction = await conn.begin()
        # The uncommitted row remains locked; setting it safely in the past
        # avoids relying on synchronized database and application clocks.
        await conn.execute(text('''UPDATE mock_sessions SET expires_at=clock_timestamp()-interval '5 seconds'
            WHERE token_digest=:digest'''), {'digest': hashlib.sha256(alice.encode()).hexdigest()})
        async def confirm():
            try:
                async with engine.begin() as other:
                    return await confirm_refund(other, alice, proposal['proposal_id'], True)
            except RefundUnavailable:
                return None
        pending = asyncio.create_task(confirm())
        try:
            await asyncio.sleep(0.1)
            assert not pending.done()
        finally:
            await transaction.commit()
        assert await pending is None
    async with engine.connect() as conn:
        assert (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:id'),
                                   {'id': orders['damaged']})).scalar_one() == 0


async def test_gateway_claim_requires_expected_verified_identity(shop):
    engine, _, _, (alice, _, _) = shop
    digest = hashlib.sha256(alice.encode()).hexdigest()
    async with engine.connect() as conn:
        session = (await conn.execute(text('SELECT id,customer_id FROM mock_sessions WHERE token_digest=:digest'),
                                      {'digest': digest})).one()
    with pytest.raises(RefundUnavailable):
        async with engine.begin() as conn:
            await claim_gateway_call(conn, alice, identity=(uuid4(), session.customer_id, session.id))
    async with engine.connect() as conn:
        assert (await conn.execute(text('SELECT gateway_calls FROM mock_sessions WHERE id=:id'),
                                   {'id': session.id})).scalar_one() == 0


async def test_proposal_and_confirmation_require_expected_team(shop):
    engine, _, orders, (alice, _, _) = shop
    with pytest.raises(RefundUnavailable):
        async with engine.begin() as conn:
            await propose_refund(conn, alice, orders['damaged'], 'damaged', expected_team=uuid4())
    async with engine.begin() as conn:
        proposal = await propose_refund(conn, alice, orders['damaged'], 'damaged')
    with pytest.raises(RefundUnavailable):
        async with engine.begin() as conn:
            await confirm_refund(conn, alice, proposal['proposal_id'], True, expected_team=uuid4())
    async with engine.connect() as conn:
        assert (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:id'),
                                   {'id': orders['damaged']})).scalar_one() == 0


async def test_concurrent_proposals_cannot_refund_the_same_order_twice(shop):
    engine, now, orders, (alice, _, second_session) = shop
    async with engine.begin() as conn:
        first = await propose_refund(conn, alice, orders['damaged'], 'damaged', now=now)
        second = await propose_refund(conn, second_session, orders['damaged'], 'damaged', now=now)

    async def confirm(token, proposal):
        try:
            async with engine.begin() as conn:
                return await confirm_refund(conn, token, proposal['proposal_id'], True, now=now)
        except RefundUnavailable:
            return None

    results = await asyncio.gather(confirm(alice, first), confirm(second_session, second))
    assert len([result for result in results if result is not None]) == 1
    async with engine.connect() as conn:
        assert (await conn.execute(text('SELECT count(*) FROM mock_refunds WHERE order_id=:order_id'),
                                   {'order_id': orders['damaged']})).scalar_one() == 1


async def test_concurrent_gateway_calls_cannot_exceed_session_limit(shop):
    engine, now, orders, (alice, _, _) = shop
    digest = hashlib.sha256(alice.encode()).hexdigest()
    async with engine.begin() as conn:
        await conn.execute(text('UPDATE mock_sessions SET gateway_calls=15 WHERE token_digest=:digest'),
                           {'digest': digest})

    async def claim():
        try:
            async with engine.begin() as conn:
                return await claim_gateway_call(conn, alice, now=now)
        except RefundUnavailable:
            return None

    results = await asyncio.gather(claim(), claim())
    assert len([result for result in results if result is not None]) == 1
    async with engine.connect() as conn:
        assert (await conn.execute(text('SELECT gateway_calls FROM mock_sessions WHERE token_digest=:digest'),
                                   {'digest': digest})).scalar_one() == 16
