"""Consume metadata-only traces with commit-before-acknowledgement semantics."""
import asyncio
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import redis.asyncio as redis
from redis.exceptions import ResponseError
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine
from packages.common.privacy import PrivacyUnavailable, sensitive_identifier
from packages.common.session_correlation import valid_session_ref

FIELDS = {'event_id', 'request_id', 'team_id', 'http_status', 'provider', 'cache_kind',
          'fallback_count', 'latency_ms', 'started_at', 'finished_at'}
OPTIONAL_FIELDS = {'outcome', 'ttft_ms', 'requested_model', 'prompt_version', 'privacy_detected',
                   'upstream_http_wait_ms', 'residual_elapsed_ms', 'guardrail', 'spans', 'cache_eligible',
                   'session_ref', 'guardrail_reason'}
SPAN_STAGES = {'authentication', 'rate_limit', 'prompt', 'privacy_input', 'routing_admission',
               'cache_eligibility', 'embedding', 'cache_lookup', 'cache_budget', 'privacy_cache_output', 'budget_reserve',
               'stream_prefetch', 'provider_attempt', 'settlement', 'privacy_output'}
INSERT_TRACE = text('''INSERT INTO request_traces
    (event_id,request_id,team_id,http_status,provider,cache_kind,fallback_count,latency_ms,started_at,finished_at,
     outcome,ttft_ms,requested_model,prompt_version,privacy_detected,upstream_http_wait_ms,residual_elapsed_ms,guardrail,
     cache_eligible,session_ref,guardrail_reason)
    VALUES (:event_id,:request_id,:team_id,:http_status,:provider,:cache_kind,:fallback_count,:latency_ms,:started_at,:finished_at,
     :outcome,:ttft_ms,:requested_model,:prompt_version,:privacy_detected,:upstream_http_wait_ms,:residual_elapsed_ms,:guardrail,
     :cache_eligible,:session_ref,:guardrail_reason)
    ON CONFLICT DO NOTHING''')
INSERT_SPAN = text('''INSERT INTO trace_spans(event_id,ordinal,stage,start_offset_ms,duration_ms)
    VALUES (:event_id,:ordinal,:stage,:start_offset_ms,:duration_ms) ON CONFLICT DO NOTHING''')


def parse_event(raw):
    if not isinstance(raw, (str, bytes)) or len(raw) > 4096:
        raise ValueError('Invalid trace event')
    try:
        event = json.loads(raw)
        if not isinstance(event, dict) or not FIELDS <= set(event) or set(event) - FIELDS - OPTIONAL_FIELDS:
            raise ValueError()
        for name in OPTIONAL_FIELDS:
            event.setdefault(name, [] if name == 'spans' else None)
        for field in ('event_id', 'request_id'):
            if not isinstance(event[field], str):
                raise ValueError()
            event[field] = UUID(event[field])
        if event['team_id'] is not None:
            if not isinstance(event['team_id'], str):
                raise ValueError()
            event['team_id'] = UUID(event['team_id'])
        if type(event['http_status']) is not int or not 100 <= event['http_status'] <= 599:
            raise ValueError()
        if event['provider'] not in (None, 'anthropic', 'gemini', 'groq'):
            raise ValueError()
        if event['cache_kind'] not in (None, 'miss', 'exact', 'semantic', 'bypass'):
            raise ValueError()
        if event['fallback_count'] not in (None, 0, 1, 2) or isinstance(event['fallback_count'], bool):
            raise ValueError()
        latency = event['latency_ms']
        if type(latency) not in (int, float) or not math.isfinite(latency) or not 0 <= latency <= 86_400_000:
            raise ValueError()
        if event['outcome'] not in (None, 'success', 'http_error', 'stream_error', 'cancelled'):
            raise ValueError()
        ttft = event['ttft_ms']
        if ttft is not None and (type(ttft) not in (int, float) or not math.isfinite(ttft) or not 0 <= ttft <= 86_400_000):
            raise ValueError()
        model = event['requested_model']
        if model is not None and (not isinstance(model, str) or len(model) > 128 or sensitive_identifier(model)):
            raise ValueError()
        version = event['prompt_version']
        if version is not None and (type(version) is not int or not 1 <= version <= 2_147_483_647):
            raise ValueError()
        if event['privacy_detected'] is not None and type(event['privacy_detected']) is not bool:
            raise ValueError()
        if event['cache_eligible'] is not None and type(event['cache_eligible']) is not bool:
            raise ValueError()
        if event['session_ref'] is not None and not valid_session_ref(event['session_ref']):
            raise ValueError()
        if event['guardrail'] not in (None, 'blocked_topic', 'privacy_unavailable'):
            raise ValueError()
        if event['guardrail_reason'] not in (None, *PrivacyUnavailable.CODES):
            raise ValueError()
        spans = event['spans']
        if not isinstance(spans, list) or len(spans) > 24:
            raise ValueError()
        for span in spans:
            if (not isinstance(span, dict) or set(span) != {'stage', 'start_offset_ms', 'duration_ms'}
                    or span['stage'] not in SPAN_STAGES):
                raise ValueError()
            for field in ('start_offset_ms', 'duration_ms'):
                value = span[field]
                if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 86_400_000:
                    raise ValueError()
        for field in ('upstream_http_wait_ms', 'residual_elapsed_ms'):
            duration = event[field]
            if duration is not None and (type(duration) not in (int, float) or not math.isfinite(duration)
                                         or not 0 <= duration <= 86_400_000):
                raise ValueError()
        for field in ('started_at', 'finished_at'):
            event[field] = datetime.fromisoformat(event[field])
            if event[field].utcoffset() is None:
                raise ValueError()
        if event['finished_at'] < event['started_at']:
            raise ValueError()
        return event
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise ValueError('Invalid trace event') from None


async def ensure_group(client, stream, group):
    try:
        await client.xgroup_create(stream, group, id='0', mkstream=True)
    except ResponseError as exc:
        if not str(exc).startswith('BUSYGROUP'):
            raise


def _stream_id(value):
    if isinstance(value, bytes):
        value = value.decode('ascii')
    left, right = value.split('-', 1)
    return int(left), int(right)


async def trim_acknowledged(client, stream, *, retention_days=30, now_ms=None):
    """Trim only entries older than retention and every group's pending frontier."""
    if not 1 <= retention_days <= 3650:
        raise ValueError('Invalid trace retention')
    groups = await client.xinfo_groups(stream)
    if not groups:
        return 0
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    safe = (max(0, now_ms - retention_days * 86_400_000), 0)
    for group in groups:
        name = group.get('name', group.get(b'name'))
        delivered = group.get('last-delivered-id', group.get(b'last-delivered-id'))
        safe = min(safe, _stream_id(delivered))
        pending = await client.xpending(stream, name)
        first_pending = pending.get('min', pending.get(b'min'))
        if first_pending is not None:
            safe = min(safe, _stream_id(first_pending))
    if safe == (0, 0):
        return 0
    return await client.xtrim(stream, minid=f'{safe[0]}-{safe[1]}', approximate=False)


async def prune_traces(conn, cutoff, *, limit=1000):
    if not 1 <= limit <= 10000 or cutoff.utcoffset() is None:
        raise ValueError('Invalid trace retention cutoff')
    result = await conn.execute(text('''DELETE FROM request_traces WHERE event_id IN (
        SELECT event_id FROM request_traces WHERE finished_at < :cutoff
        ORDER BY finished_at,event_id LIMIT :limit)'''), {'cutoff': cutoff, 'limit': limit})
    return result.rowcount


async def dead_letter(client, stream, group, message_id, reason, *, capacity=10000):
    if not 1 <= capacity <= 1_000_000 or reason not in {'invalid_event', 'invalid_reference'}:
        raise ValueError('Invalid dead-letter configuration')
    # Never copy raw event bodies. If the DLQ is full, count the dropped notice.
    await client.eval('''if redis.call('XLEN',KEYS[1]) < tonumber(ARGV[4]) then
        redis.call('XADD',KEYS[1],'*','source_id',ARGV[1],'reason',ARGV[2])
        else redis.call('INCR',KEYS[3]) end
        return redis.call('XACK',KEYS[2],ARGV[3],ARGV[1])''',
        3, stream + ':dlq', stream, stream + ':dlq:drops', message_id, reason, group, capacity)


async def project_message(client, engine, stream, group, message_id, fields):
    raw = fields.get(b'event', fields.get('event'))
    try:
        event = parse_event(raw)
    except ValueError:
        # Do not copy malformed payloads into the dead-letter stream.
        await dead_letter(client, stream, group, message_id, 'invalid_event',
                          capacity=int(os.getenv('TRACE_DLQ_CAPACITY', '10000')))
        return False
    try:
        async with engine.begin() as conn:
            await conn.execute(INSERT_TRACE, event)
            spans = [{'event_id': event['event_id'], 'ordinal': index, **span}
                     for index, span in enumerate(event['spans'])]
            if spans:
                await conn.execute(INSERT_SPAN, spans)
    except IntegrityError:
        pending = await client.xpending_range(stream, group, min=message_id, max=message_id, count=1)
        if pending and pending[0].get('times_delivered', 0) >= 3:
            await dead_letter(client, stream, group, message_id, 'invalid_reference',
                              capacity=int(os.getenv('TRACE_DLQ_CAPACITY', '10000')))
            return False
        raise
    # A crash before XACK replays safely: event and request IDs are unique.
    await client.xack(stream, group, message_id)
    return True


async def project_batch(client, engine, stream, group, messages):
    valid = []
    for message_id, fields in messages:
        raw = fields.get(b'event', fields.get('event'))
        try:
            event = parse_event(raw)
        except ValueError:
            # The single-message path moves malformed data to a payload-free DLQ.
            await project_message(client, engine, stream, group, message_id, fields)
        else:
            valid.append((message_id, event, fields))
    if not valid:
        return
    try:
        async with engine.begin() as conn:
            await conn.execute(INSERT_TRACE, [event for _, event, _ in valid])
            spans = [{'event_id': event['event_id'], 'ordinal': index, **span}
                     for _, event, _ in valid for index, span in enumerate(event['spans'])]
            if spans:
                await conn.execute(INSERT_SPAN, spans)
    except IntegrityError:
        # Isolate invalid references without acknowledging valid uncommitted rows.
        for message_id, _, fields in valid:
            await project_message(client, engine, stream, group, message_id, fields)
        return
    await client.xack(stream, group, *(message_id for message_id, _, _ in valid))


async def serve(client, engine, stream='tomato:trace:stream', group='trace-projectors', stop=None,
                *, reclaim_idle_ms=30_000, block_ms=1000):
    if reclaim_idle_ms < 0 or not 1 <= block_ms <= 5000:
        raise ValueError('Invalid worker timing')
    stop = stop or asyncio.Event()
    consumer = 'worker-' + uuid4().hex
    cursor = '0-0'
    next_trim = time.monotonic() + 60
    while not stop.is_set():
        try:
            await ensure_group(client, stream, group)
            claimed = await client.xautoclaim(stream, group, consumer, min_idle_time=reclaim_idle_ms, start_id=cursor, count=50)
            cursor, messages = claimed[0], claimed[1]
            await project_batch(client, engine, stream, group, messages)
            batches = await client.xreadgroup(group, consumer, {stream: '>'}, count=50, block=block_ms)
            for _, messages in batches:
                await project_batch(client, engine, stream, group, messages)
            if time.monotonic() >= next_trim:
                retention = int(os.getenv('TRACE_RETENTION_DAYS', '30'))
                await trim_acknowledged(client, stream, retention_days=retention)
                async with engine.begin() as conn:
                    await prune_traces(conn, datetime.now(timezone.utc)-timedelta(days=retention))
                next_trim = time.monotonic() + 60
        except (RedisError, SQLAlchemyError, OSError, TimeoutError):
            # Leave unacknowledged records pending for a later reclaim.
            try:
                await asyncio.wait_for(stop.wait(), timeout=1)
            except TimeoutError:
                pass


async def main():
    engine = create_async_engine(os.environ['DATABASE_URL'], pool_pre_ping=True)
    client = redis.from_url(os.environ['REDIS_URL'], socket_connect_timeout=2, socket_timeout=3)
    try:
        await serve(client, engine)
    finally:
        await client.aclose()
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
