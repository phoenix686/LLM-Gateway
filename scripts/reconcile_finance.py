"""Inspect and explicitly reconcile uncertain gateway usage.

This tool runs on an operator's private environment, with database and Redis
credentials supplied through their normal environment variables. It never calls
a provider. Usage and INR amounts must be independently verified.
"""
import argparse
import asyncio
import os
from decimal import Decimal
from uuid import UUID, uuid4

import redis.asyncio as redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from apps.gateway.reconciliation import acknowledge_discrepancy, settle_from_statement


def arguments():
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest="command",required=True)
    commands.add_parser("list")
    settle=commands.add_parser("settle")
    settle.add_argument("--attempt",type=UUID,required=True)
    settle.add_argument("--reviewer",type=UUID,required=True)
    settle.add_argument("--tokens",type=int,required=True)
    settle.add_argument("--inr",type=Decimal,required=True)
    settle.add_argument("--apply",action="store_true")
    ack=commands.add_parser("acknowledge")
    ack.add_argument("--attempt",type=UUID,required=True)
    ack.add_argument("--reviewer",type=UUID,required=True)
    ack.add_argument("--apply",action="store_true")
    resume=commands.add_parser("resume")
    resume.add_argument("--apply",action="store_true")
    return parser.parse_args()


async def main(args):
    database=os.getenv("DATABASE_URL")
    if not database:
        raise ValueError("DATABASE_URL must be configured")
    engine=create_async_engine(database,pool_pre_ping=True,connect_args={"timeout":3,"command_timeout":5})
    try:
        if args.command=="list":
            async with engine.connect() as connection:
                rows=(await connection.execute(text("""
                    SELECT id,team_id,request_id,ordinal,status,created_at,actual_model,
                           reserved_tokens,reserved_inr,reservation_exceeded
                    FROM usage_attempts WHERE status IN ('UNKNOWN','POSSIBLY_SENT')
                       OR reservation_exceeded=true
                    ORDER BY created_at LIMIT 100
                """))).mappings().all()
                for row in rows:
                    print(dict(row))
            return
        if not args.apply:
            print("Dry run only. Supply --apply after the usage or review has been independently verified.")
            return
        if args.command=="settle":
            async with engine.begin() as connection:
                changed=await settle_from_statement(connection,attempt_id=args.attempt,reviewer_id=args.reviewer,
                                                    actual_tokens=args.tokens,actual_inr=args.inr)
            print("Statement settlement recorded" if changed else "Statement settlement already recorded")
        elif args.command=="acknowledge":
            async with engine.begin() as connection:
                changed=await acknowledge_discrepancy(connection,attempt_id=args.attempt,reviewer_id=args.reviewer)
            print("Discrepancy review recorded" if changed else "Discrepancy already reviewed")
        else:
            cache=redis.from_url(os.environ["REDIS_URL"],socket_connect_timeout=3,socket_timeout=3)
            marker=uuid4().hex
            pause_key="tomato:accounting:paused"
            try:
                # Atomically stop new global leases before checking active work.
                await cache.set(pause_key,marker)
                active=await cache.eval("""
                    local stamp=redis.call('TIME')
                    local now=tonumber(stamp[1])*1000+math.floor(tonumber(stamp[2])/1000)
                    redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now)
                    return redis.call('ZCARD',KEYS[1])
                """,1,"tomato:global")
                if active:
                    raise ValueError("Active gateway leases remain; admission stays paused")
                async with engine.connect() as connection:
                    pending=(await connection.execute(text("""
                        SELECT (EXISTS (SELECT 1 FROM usage_attempts WHERE status IN ('PREPARED','POSSIBLY_SENT','UNKNOWN'))
                                OR EXISTS (SELECT 1 FROM budget_periods WHERE admission_blocked=true))
                    """))).scalar_one()
                if pending:
                    raise ValueError("Unresolved attempts or blocked periods remain; admission stays paused")
                cleared=await cache.eval("""
                    if redis.call('GET',KEYS[1])==ARGV[1] then
                        return redis.call('DEL',KEYS[1])
                    end
                    return 0
                """,1,pause_key,marker)
                if not cleared:
                    raise ValueError("A newer accounting failure occurred; admission stays paused")
            finally:
                await cache.aclose()
            print("Shared admission pause cleared. Restart gateway processes to clear any local failure latch.")
    finally:
        await engine.dispose()


if __name__=="__main__":
    asyncio.run(main(arguments()))
