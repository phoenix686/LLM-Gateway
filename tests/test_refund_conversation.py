import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from apps.refund_agent.conversation import (
    Conversations, ConversationTooLarge, ConversationUnavailable, IDLE_SECONDS, MAX_BYTES,
)

pytestmark = pytest.mark.asyncio


async def test_whole_exchange_eviction_and_byte_limit():
    store = Conversations()
    key = (uuid4(), uuid4(), uuid4())
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    async with store.turn(key, expires) as (entry, generation):
        for index in range(5):
            store.add(key, entry, generation, str(index), 'reply')
        assert [item['content'] for item in store.history(key, entry, generation)[::2]] == ['1', '2', '3', '4']
        store.add(key, entry, generation, 'a' * 4000, 'reply')
        store.add(key, entry, generation, 'b' * 4000, 'reply')
        assert [item['content'][0] for item in store.history(key, entry, generation)[::2]] == ['a', 'b']
        with pytest.raises(ConversationTooLarge):
            store.add(key, entry, generation, 'x' * MAX_BYTES, 'reply')
        assert len(entry.exchanges) == 2


async def test_expiry_reset_and_identity_isolation():
    store = Conversations()
    key = (uuid4(), uuid4(), uuid4())
    other = (key[0], uuid4(), uuid4())
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    async with store.turn(key, expires) as (entry, generation):
        store.add(key, entry, generation, 'first', 'reply')
        async with store.turn(other, expires) as (other_entry, other_generation):
            assert store.history(other, other_entry, other_generation) == []
        store.invalidate(key)
        with pytest.raises(ConversationUnavailable):
            store.add(key, entry, generation, 'old', 'reply')
    async with store.turn(key, expires) as (entry, generation):
        assert store.history(key, entry, generation) == []
        store.add(key, entry, generation, 'second', 'reply')
    entry.last_activity -= IDLE_SECONDS
    store.prune()
    assert key not in store.entries
    async with store.turn(key, expires) as (entry, generation):
        entry.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        with pytest.raises(ConversationUnavailable):
            store.add(key, entry, generation, 'expired', 'reply')


async def test_capacity_and_bounded_concurrent_wait(monkeypatch):
    import apps.refund_agent.conversation as module
    monkeypatch.setattr(module, 'MAX_SESSIONS', 1)
    monkeypatch.setattr(module, 'WAIT_SECONDS', 0.02)
    store = Conversations()
    key = (uuid4(), uuid4(), uuid4())
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    async with store.turn(key, expires):
        with pytest.raises(ConversationUnavailable):
            async with store.turn((uuid4(), uuid4(), uuid4()), expires):
                pass
        async def wait():
            async with store.turn(key, expires):
                pass
        waiting = asyncio.create_task(wait())
        await asyncio.sleep(0)
        with pytest.raises(ConversationUnavailable):
            await waiting
