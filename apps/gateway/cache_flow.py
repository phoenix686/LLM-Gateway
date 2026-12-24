"""Cache integration helpers; financial admission remains PostgreSQL-owned."""
from datetime import datetime, timezone
from redis.exceptions import RedisError
from sqlalchemy import text

from .budgets import ReconciliationRequired
from .execution import AdmissionRejected
from .pricing import ensure_periods
from .semantic_cache import EMBEDDING_VERSION, eligible, scope_hash


async def candidate(context, *, privacy_found):
    if context.body.get("response_format"):
        return None
    question = eligible(context.body, privacy_found=privacy_found, chaos=context.chaos)
    if not question:
        return None
    async with context.app.state.engine.connect() as connection:
        policy = (await connection.execute(text("""
            SELECT cache_enabled,cache_threshold,cache_ttl_seconds FROM policies
            WHERE team_id=:team AND version=:version
        """), {"team":context.team_id,"version":context.routing.policy_version})).mappings().one_or_none()
    if not policy or not policy["cache_enabled"]:
        return None
    namespace = scope_hash(body=context.body, model_id=context.routing.models[0].candidate.model_id,
                           policy_version=context.routing.policy_version,
                           embedding_version=getattr(context.app.state.embedder, 'version', EMBEDDING_VERSION))
    return question, namespace, float(policy["cache_threshold"]), policy["cache_ttl_seconds"]


async def count(context, name):
    try:
        await context.app.state.redis.incr(f"{context.namespace}:metrics:cache:{name}")
    except RedisError:
        pass


async def check_hit_budget(context):
    """A cache hit costs no provider tokens but must respect exhausted budgets."""
    async with context.app.state.engine.begin() as connection:
        global_id, team_id = await ensure_periods(connection, team_id=context.team_id,
            global_limit_inr=context.global_limit, global_token_limit=context.global_token_limit,
            now=datetime.now(timezone.utc))
        for period_id in (global_id, team_id):
            row = (await connection.execute(text("SELECT * FROM budget_periods WHERE id=:id FOR UPDATE"),
                                             {"id":period_id})).mappings().one()
            if row["admission_blocked"]:
                raise ReconciliationRequired()
            token_limit = min(row["limit_tokens"], context.global_token_limit) if period_id == global_id else row["limit_tokens"]
            money_limit = min(row["limit_inr"], context.global_limit) if period_id == global_id else row["limit_inr"]
            if row["spent_tokens"] + row["reserved_tokens"] >= token_limit:
                raise AdmissionRejected(429,"token_budget_exceeded","Token budget exceeded")
            if row["spent_inr"] + row["reserved_inr"] >= money_limit:
                raise AdmissionRejected(429,"budget_exceeded","Team budget exceeded")
