"""Create a new team cache policy version. Dry-run unless --apply is given."""
import argparse
import asyncio
import os
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


async def configure(connection, *, team_id, enabled, threshold, ttl, apply=False):
    if not threshold.is_finite() or not Decimal(0) <= threshold <= Decimal(1) or threshold.as_tuple().exponent < -3:
        raise ValueError("Threshold must be between 0 and 1 with at most three decimal places")
    if not 1 <= ttl <= 86400:
        raise ValueError("TTL must be between 1 and 86400 seconds")
    owner=(await connection.execute(text("SELECT id FROM teams WHERE id=:id FOR UPDATE"),
                                    {"id":team_id})).scalar_one_or_none()
    if owner is None:
        raise ValueError("Team unavailable")
    policy=(await connection.execute(text("""SELECT * FROM policies WHERE team_id=:team AND id=COALESCE(
        (SELECT active_policy_id FROM teams WHERE id=:team),
        (SELECT id FROM policies WHERE team_id=:team ORDER BY version DESC LIMIT 1))"""),
                                     {"team":team_id})).mappings().one_or_none()
    if policy is None:
        raise ValueError("Team policy unavailable")
    version=(await connection.execute(text("SELECT COALESCE(MAX(version),0)+1 FROM policies WHERE team_id=:team"),
                                      {"team":team_id})).scalar_one()
    if apply:
        policy_id=uuid4()
        await connection.execute(text("""
            INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,fallback_enabled,
                                 quality_task,quality_prompt_version_id,cache_enabled,cache_threshold,cache_ttl_seconds,
                                 blocked_topics_snapshot)
            SELECT :id,team_id,:version,primary_model_id,strategy,allowed_models,fallback_enabled,
                   quality_task,quality_prompt_version_id,:enabled,:threshold,:ttl,blocked_topics_snapshot
            FROM policies WHERE id=:previous
        """), {"id":policy_id,"version":version,"enabled":enabled,"threshold":threshold,
               "ttl":ttl,"previous":policy["id"]})
        await connection.execute(text("UPDATE teams SET active_policy_id=:policy WHERE id=:team"),
                                 {"policy":policy_id,"team":team_id})
    return version


async def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--team',type=UUID,required=True)
    parser.add_argument('--enabled',choices=('true','false'),required=True)
    parser.add_argument('--threshold',type=Decimal,default=Decimal('0.950'))
    parser.add_argument('--ttl',type=int,default=3600)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    engine=create_async_engine(os.environ['DATABASE_URL'],pool_pre_ping=True,
                               connect_args={'timeout':3,'command_timeout':5})
    try:
        async with engine.begin() as connection:
            version=await configure(connection,team_id=args.team,enabled=args.enabled=='true',
                                    threshold=args.threshold,ttl=args.ttl,apply=args.apply)
        print(f"{'Created' if args.apply else 'Dry run: would create'} cache policy version {version}")
    finally:
        await engine.dispose()


if __name__=='__main__':
    asyncio.run(main())
