"""Conservative recovery of interrupted attempts, without replaying provider calls."""
import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .budgets import InvalidAttempt, release_prepared


async def recover_stale_attempts(engine, *, now=None, stale_seconds=180, limit=100):
    if stale_seconds < 120 or limit < 1 or limit > 1000:
        raise ValueError("Recovery limits are invalid")
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=stale_seconds)
    async with engine.connect() as connection:
        rows = (await connection.execute(text("""
            SELECT id,status FROM usage_attempts
            WHERE status IN ('PREPARED','POSSIBLY_SENT') AND updated_at <= :cutoff
            ORDER BY updated_at,id LIMIT :limit
            """), {"cutoff": cutoff, "limit": limit})).mappings().all()
    released = 0
    unknown = 0
    for row in rows:
        async with engine.begin() as connection:
            if row["status"] == "PREPARED":
                try:
                    released += bool(await release_prepared(connection, row["id"], stale_before=cutoff))
                except InvalidAttempt:
                    # A concurrent process advanced the state after the candidate scan.
                    continue
            else:
                result = await connection.execute(text("""
                    UPDATE usage_attempts SET status='UNKNOWN',updated_at=now()
                    WHERE id=:id AND status='POSSIBLY_SENT' AND updated_at <= :cutoff
                    RETURNING id
                    """), {"id": row["id"], "cutoff": cutoff})
                unknown += result.scalar_one_or_none() is not None
    return released, unknown


async def recovery_worker(engine, stop: asyncio.Event, *, interval_seconds=30):
    while not stop.is_set():
        try:
            await recover_stale_attempts(engine)
            async with engine.begin() as connection:
                await connection.execute(text("""
                    DELETE FROM semantic_cache WHERE id IN (
                        SELECT id FROM semantic_cache WHERE expires_at <= now()
                        ORDER BY expires_at LIMIT 100
                    )
                """))
        except SQLAlchemyError:
            # Existing reservations are durable; a later scan can safely retry.
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except TimeoutError:
            pass
