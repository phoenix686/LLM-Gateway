"""Trusted tenant-scoped routing state for provider-specific tool messages."""
import os

from sqlalchemy import text


class InvalidToolOrigin(Exception):
    pass


async def resolve_tool_origin(connection, *, team_id, messages):
    call_ids = [call["id"] for message in messages for call in (message.get("tool_calls") or [])]
    if not call_ids:
        return None
    origins = set()
    unknown = False
    for call_id in call_ids:
        origin = (await connection.execute(text("""
            SELECT model_id,actual_model FROM tool_call_origins
            WHERE team_id=:team AND call_id=:call AND expires_at > now()
        """), {"team": team_id, "call": call_id})).one_or_none()
        if origin is None:
            unknown = True
        else:
            origins.add((origin.model_id, origin.actual_model))
    if unknown and origins:
        raise InvalidToolOrigin("Tool history mixes known and unknown provider origins")
    if not origins:
        # External OpenAI-compatible histories have no gateway origin record.
        # Their initial dispatch follows the requested model or policy, with no fallback.
        return None
    if len(origins) != 1:
        raise InvalidToolOrigin("Tool calls have incompatible provider origins")
    return origins.pop()



async def record_tool_origins(connection, *, team_id, model_id, actual_model, call_ids):
    if not call_ids:
        return
    ttl = int(os.getenv("TOOL_ORIGIN_TTL_SECONDS", "86400"))
    if ttl <= 0 or ttl > 604800:
        raise InvalidToolOrigin("Tool origin retention is invalid")
    if not actual_model or len(actual_model) > 128:
        raise InvalidToolOrigin("Provider model is unavailable")
    if len(set(call_ids)) != len(call_ids) or any(not call_id or len(call_id) > 256 for call_id in call_ids):
        raise InvalidToolOrigin("Provider tool call IDs are invalid")
    for call_id in call_ids:
        result = await connection.execute(text("""
            INSERT INTO tool_call_origins(team_id,call_id,model_id,actual_model,expires_at)
            VALUES (:team,:call,:model,:actual,now()+make_interval(secs => :ttl))
            ON CONFLICT DO NOTHING RETURNING call_id
        """), {"team":team_id,"call":call_id,"model":model_id,"actual":actual_model,"ttl":ttl})
        if result.scalar_one_or_none() is None:
            raise InvalidToolOrigin("Provider reused a tool call ID")
