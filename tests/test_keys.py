import pytest
from sqlalchemy import text
from apps.gateway.keys import issue_key, key_digest, authenticate, revoke


def test_key_generation_and_hash():
    first, digest = issue_key()
    second, _ = issue_key()
    assert first.startswith('tm_') and first != second
    assert digest == key_digest(first) and first not in digest

@pytest.mark.asyncio
async def test_persistent_authentication_and_revocation():
    import os
    from uuid import uuid4
    from sqlalchemy.ext.asyncio import create_async_engine
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('requires isolated local PostgreSQL')
    engine = create_async_engine(os.environ['DATABASE_URL'])
    team_id, key_id = uuid4(), uuid4()
    value, digest = issue_key()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO teams (id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,100,'[]')"), {'id': team_id})
            await conn.execute(text('INSERT INTO team_keys (id,team_id,digest) VALUES (:id,:team,:digest)'), {'id': key_id, 'team': team_id, 'digest': digest})
        async with engine.begin() as conn:
            assert await authenticate(conn, value) == team_id
            assert await revoke(conn, uuid4(), key_id) is False
            assert await revoke(conn, team_id, key_id) is True
        async with engine.begin() as conn:
            assert await authenticate(conn, value) is None
    finally:
        async with engine.begin() as conn:
            await conn.execute(text('DELETE FROM team_keys WHERE id=:id'), {'id': key_id})
            await conn.execute(text('DELETE FROM teams WHERE id=:id'), {'id': team_id})
        await engine.dispose()
