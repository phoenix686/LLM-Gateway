"""Redis-backed rate limits, owner-scoped leases, and circuit breakers.

Lua scripts keep each state transition atomic across gateway replicas. Keys must
contain trusted internal identifiers, never raw API keys or user input.
"""
import secrets


RATE_LIMIT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('PEXPIRE', KEYS[1], ARGV[1]) end
return count
"""

ACQUIRE_LEASE = """
if #KEYS > 1 and redis.call('EXISTS', KEYS[2]) == 1 then return -1 end
local now
if ARGV[1] == 'server' then
  local stamp = redis.call('TIME')
  now = tonumber(stamp[1]) * 1000 + math.floor(tonumber(stamp[2]) / 1000)
else now = tonumber(ARGV[1]) end
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then return 0 end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[4])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[3]) * 2)
return 1
"""

RENEW_LEASE = """
if not redis.call('ZSCORE', KEYS[1], ARGV[1]) then return 0 end
local now
if ARGV[2] == 'server' then
  local stamp = redis.call('TIME')
  now = tonumber(stamp[1]) * 1000 + math.floor(tonumber(stamp[2]) / 1000)
else now = tonumber(ARGV[2]) end
if tonumber(redis.call('ZSCORE', KEYS[1], ARGV[1])) <= now then
  redis.call('ZREM', KEYS[1], ARGV[1])
  return 0
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[1])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[3]) * 2)
return 1
"""

BREAKER_ADMIT = """
local state = redis.call('HGET', KEYS[1], 'state') or 'closed'
if state == 'closed' then return 1 end
local now
if ARGV[1] == 'server' then
  local stamp = redis.call('TIME')
  now = tonumber(stamp[1]) * 1000 + math.floor(tonumber(stamp[2]) / 1000)
else now = tonumber(ARGV[1]) end
local until_at = tonumber(redis.call('HGET', KEYS[1], 'until') or '0')
if state == 'open' and now < until_at then return 0 end
if state == 'half_open' and now < until_at then return 0 end
redis.call('HSET', KEYS[1], 'state', 'half_open', 'owner', ARGV[2], 'until', now + tonumber(ARGV[3]))
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[4]))
return 2
"""

BREAKER_COMPLETE = """
local state = redis.call('HGET', KEYS[1], 'state') or 'closed'
local now
if ARGV[4] == 'server' then
  local stamp = redis.call('TIME')
  now = tonumber(stamp[1]) * 1000 + math.floor(tonumber(stamp[2]) / 1000)
else now = tonumber(ARGV[4]) end
if ARGV[1] == 'probe' then
  if state ~= 'half_open' or redis.call('HGET', KEYS[1], 'owner') ~= ARGV[2] then return 0 end
  if tonumber(redis.call('HGET', KEYS[1], 'until') or '0') <= now then return 0 end
elseif state ~= 'closed' then
  return 0
end
if ARGV[3] == 'success' then
  redis.call('HSET', KEYS[1], 'state', 'closed', 'failures', 0)
  redis.call('HDEL', KEYS[1], 'owner', 'until')
else
  local failures = redis.call('HINCRBY', KEYS[1], 'failures', 1)
  if state == 'half_open' or failures >= tonumber(ARGV[5]) then
    redis.call('HSET', KEYS[1], 'state', 'open', 'until', now + tonumber(ARGV[6]))
    redis.call('HDEL', KEYS[1], 'owner')
  end
end
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[7]))
return 1
"""


async def consume_rate_limit(redis, key: str, limit: int, *, window_ms: int = 60000) -> bool:
    if limit < 0 or window_ms <= 0:
        raise ValueError("Invalid rate limit")
    count = await redis.eval(RATE_LIMIT, 1, key, window_ms)
    return count <= limit


class FinancialAdmissionPaused(Exception):
    pass


async def acquire_lease(redis, key: str, limit: int, now_ms: int | None, ttl_ms: int,
                        *, owner: str | None = None, pause_key: str | None = None) -> str | None:
    if limit < 0 or ttl_ms <= 0:
        raise ValueError("Invalid lease limits")
    owner = owner or secrets.token_urlsafe(24)
    keys = [key, pause_key] if pause_key else [key]
    result = await redis.eval(ACQUIRE_LEASE, len(keys), *keys,
                              "server" if now_ms is None else now_ms, limit, ttl_ms, owner)
    if result == -1:
        raise FinancialAdmissionPaused()
    return owner if result == 1 else None


async def renew_lease(redis, key: str, owner: str, now_ms: int, ttl_ms: int) -> bool:
    return bool(await redis.eval(RENEW_LEASE, 1, key, owner, "server" if now_ms is None else now_ms, ttl_ms))


async def release_lease(redis, key: str, owner: str) -> bool:
    return bool(await redis.zrem(key, owner))


async def breaker_admit(redis, key: str, now_ms: int, *, probe_ms: int = 10000,
                        retention_ms: int = 300000) -> tuple[str, str | None]:
    owner = secrets.token_urlsafe(24)
    result = await redis.eval(BREAKER_ADMIT, 1, key, "server" if now_ms is None else now_ms, owner, probe_ms, retention_ms)
    return ("closed", None) if result == 1 else ("probe", owner) if result == 2 else ("open", None)


async def breaker_complete(redis, key: str, mode: str, owner: str | None, success: bool,
                           now_ms: int, *, threshold: int = 3, cooldown_ms: int = 30000,
                           retention_ms: int = 300000) -> bool:
    if mode not in ("closed", "probe") or threshold <= 0:
        raise ValueError("Invalid breaker transition")
    return bool(await redis.eval(BREAKER_COMPLETE, 1, key, mode, owner or "",
                                 "success" if success else "failure", "server" if now_ms is None else now_ms, threshold,
                                 cooldown_ms, retention_ms))


BREAKER_ABANDON = """
if redis.call('HGET', KEYS[1], 'state') ~= 'half_open'
    or redis.call('HGET', KEYS[1], 'owner') ~= ARGV[1] then return 0 end
local now
if ARGV[2] == 'server' then
  local stamp = redis.call('TIME')
  now = tonumber(stamp[1]) * 1000 + math.floor(tonumber(stamp[2]) / 1000)
else now = tonumber(ARGV[2]) end
redis.call('HSET', KEYS[1], 'state', 'open', 'until', now)
redis.call('HDEL', KEYS[1], 'owner')
return 1
"""


async def breaker_abandon(redis, key: str, owner: str, now_ms: int) -> bool:
    """Release a probe when no upstream outcome exists without changing health."""
    return bool(await redis.eval(BREAKER_ABANDON, 1, key, owner, "server" if now_ms is None else now_ms))
