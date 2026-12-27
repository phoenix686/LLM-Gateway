"""Synthetic gateway traffic through Redis to idempotent trace projection."""
import json
import os
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from apps.control.auth import session_digest
from apps.control.main import create_app as create_control
from apps.gateway.keys import key_digest
from apps.gateway.main import create_app
from apps.gateway.trace_publisher import TracePublisher
from apps.trace_worker.worker import ensure_group, parse_event, project_batch, project_message, prune_traces, serve, trim_acknowledged
from packages.common.session_correlation import derive_session_ref

pytestmark = pytest.mark.asyncio


async def test_invalid_trace_uuid_and_deep_json_fail_safely():
    event = {'event_id': 42, 'request_id': str(uuid4()), 'team_id': None,
             'http_status': 401, 'provider': None, 'cache_kind': None, 'fallback_count': None,
             'latency_ms': 1.0, 'started_at': '2026-01-01T00:00:00+00:00',
             'finished_at': '2026-01-01T00:00:00+00:00'}
    with pytest.raises(ValueError):
        parse_event(json.dumps(event))
    event['event_id'] = str(uuid4())
    event['session_ref'] = 'a' * 64
    assert parse_event(json.dumps(event))['session_ref'] == event['session_ref']
    event['session_ref'] = 'not-a-reference'
    with pytest.raises(ValueError):
        parse_event(json.dumps(event))
    with pytest.raises(ValueError):
        parse_event('[' * 1500 + ']' * 1500)


async def test_cache_hit_timing_stages_are_accepted_by_trace_worker():
    event = {'event_id': str(uuid4()), 'request_id': str(uuid4()), 'team_id': None,
             'http_status': 200, 'provider': None, 'cache_kind': 'exact', 'fallback_count': 0,
             'latency_ms': 2.0, 'started_at': '2026-01-01T00:00:00+00:00',
             'finished_at': '2026-01-01T00:00:00+00:00',
             'spans': [{'stage': stage, 'start_offset_ms': 0, 'duration_ms': 1}
                       for stage in ('cache_budget', 'privacy_cache_output')]}
    assert len(parse_event(json.dumps(event))['spans']) == 2


async def test_trace_worker_accepts_only_bounded_privacy_reason_codes():
    event = {'event_id': str(uuid4()), 'request_id': str(uuid4()), 'team_id': None,
             'http_status': 503, 'provider': None, 'cache_kind': None, 'fallback_count': None,
             'latency_ms': 2.0, 'started_at': '2026-01-01T00:00:00+00:00',
             'finished_at': '2026-01-01T00:00:00+00:00',
             'guardrail': 'privacy_unavailable', 'guardrail_reason': 'analysis_timeout'}
    parsed = parse_event(json.dumps(event))
    assert parsed['guardrail_reason'] == 'analysis_timeout'
    event['guardrail_reason'] = 'PAN 4111111111111111'
    with pytest.raises(ValueError, match='Invalid trace event'):
        parse_event(json.dumps(event))


async def test_publisher_is_bounded_and_counts_drops():
    publisher = TracePublisher(None, 'unused', capacity=1)
    publisher.submit({'event_id': 'first'})
    publisher.submit({'event_id': 'second'})
    assert publisher.queue.qsize() == 1
    assert publisher.dropped == 1


async def test_trace_stream_capacity_drops_new_events_without_trimming_pending():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated Redis required')
    import redis.asyncio as redis
    client = redis.from_url(os.environ['REDIS_URL'])
    stream = 'tomato:test:bounded:' + uuid4().hex
    publisher = TracePublisher(client, stream, capacity=2, stream_capacity=1)
    try:
        publisher.start()
        publisher.submit({'event_id': 'first'})
        publisher.submit({'event_id': 'second'})
        await publisher.queue.join()
        assert await client.xlen(stream) == 1
        assert publisher.dropped == 1
        await publisher.close()
        assert int(await client.get(stream + ':drops')) == 1
    finally:
        if publisher.task and not publisher.task.done():
            await publisher.close()
        await client.aclose()


async def test_dead_letter_capacity_counts_overflow_without_copying_payloads(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated Redis required')
    import redis.asyncio as redis
    monkeypatch.setenv('TRACE_DLQ_CAPACITY', '1')
    client = redis.from_url(os.environ['REDIS_URL'])
    stream, group = 'tomato:test:dlq:' + uuid4().hex, 'test-group'
    secret = 'synthetic.test@example.invalid'
    try:
        await ensure_group(client, stream, group)
        for _ in range(2):
            await client.xadd(stream, {'event': json.dumps({'body': secret})})
        messages = (await client.xreadgroup(group, 'worker', {stream: '>'}, count=2))[0][1]
        for identifier, fields in messages:
            assert not await project_message(client, None, stream, group, identifier, fields)
        assert await client.xlen(stream + ':dlq') == 1
        assert int(await client.get(stream + ':dlq:drops')) == 1
        assert (await client.xpending(stream, group))['pending'] == 0
        assert secret.encode() not in repr(await client.xrange(stream + ':dlq')).encode()
    finally:
        await client.aclose()


async def test_http_wait_and_residual_are_measured_separately(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    async def handler(_request):
        await asyncio.sleep(0.08)
        return httpx.Response(200, json={'id': 'msg_timing', 'model': 'test-anthropic',
            'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 3, 'output_tokens': 2}})
    app = create_app(upstream_transport=httpx.MockTransport(handler),
                     synthetic_models={'anthropic': 'test-anthropic'})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            key = (await client.post('/api/eval/team', json={})).json()['api_key']
            response = await client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + key},
                json={'model': 'test-anthropic', 'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 30})
            assert response.status_code == 200
        await app.state.trace_publisher.queue.join()
        events = await app.state.redis.xrange(app.state.namespace + ':trace:stream')
        trace = next(json.loads(values[b'event']) for _, values in events
                     if json.loads(values[b'event'])['request_id'] == response.headers['x-request-id'])
        assert trace['upstream_http_wait_ms'] >= 70
        assert trace['residual_elapsed_ms'] >= 0
        assert trace['upstream_http_wait_ms'] + trace['residual_elapsed_ms'] == pytest.approx(trace['latency_ms'])


async def test_trace_outage_does_not_block_gateway_or_accounting(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    def handler(_request):
        return httpx.Response(200, json={'id': 'msg_trace', 'model': 'test-anthropic',
            'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 3, 'output_tokens': 2}})
    class UnavailableTraceRedis:
        def __init__(self):
            self.writes = 0
        async def eval(self, *args, **kwargs):
            self.writes += 1
            raise OSError('synthetic trace outage')
        async def incrby(self, *args, **kwargs):
            raise OSError('synthetic trace outage')
    app = create_app(upstream_transport=httpx.MockTransport(handler),
                     synthetic_models={'anthropic': 'test-anthropic'})
    async with app.router.lifespan_context(app):
        unavailable = UnavailableTraceRedis()
        app.state.trace_publisher.redis = unavailable
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            key = (await client.post('/api/eval/team', json={})).json()['api_key']
            response = await client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + key},
                json={'model': 'test-anthropic', 'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 30})
            assert response.status_code == 200
        await app.state.trace_publisher.queue.join()
        assert unavailable.writes == 1
        assert app.state.trace_publisher.dropped == 1
        async with app.state.engine.connect() as conn:
            ledger = (await conn.execute(text('''SELECT count(*) FROM usage_ledger l JOIN usage_attempts a
                ON a.id=l.attempt_id WHERE a.request_id=:id'''),
                {'id': UUID(response.headers['x-request-id'])})).scalar_one()
            assert ledger == 1


async def test_gateway_trace_is_safe_and_projection_idempotent(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    namespace = 'tomato:test:trace:' + uuid4().hex
    def handler(_request):
        return httpx.Response(200, json={'id': 'msg_trace', 'model': 'test-anthropic',
            'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 3, 'output_tokens': 2}})
    app = create_app(upstream_transport=httpx.MockTransport(handler),
                     synthetic_models={'anthropic': 'test-anthropic'}, test_namespace=namespace)
    async with app.router.lifespan_context(app):
        stream, group = namespace + ':trace:stream', 'test-group'
        await ensure_group(app.state.redis, stream, group)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            key = (await client.post('/api/eval/team', json={})).json()['api_key']
            samples = ['synthetic.test@example.invalid', '+91 98765 43210', '1234 5678 9012', 'ABCDE1234F']
            responses = []
            for index, secret in enumerate(samples):
                headers = {'Authorization': 'Bearer ' + key}
                if index == 0:
                    headers['X-Tomato-Session-ID'] = 'refund-session-1'
                response = await client.post('/v1/chat/completions', headers=headers,
                    json={'model': 'auto', 'messages': [{'role': 'user', 'content': secret}], 'max_tokens': 30})
                assert response.status_code == 200
                responses.append(response)
            invalid_session = await client.post('/v1/chat/completions',
                headers={'Authorization': 'Bearer ' + key, 'X-Tomato-Session-ID': '1234-5678-9012'},
                json={'model': 'auto', 'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 30})
            assert invalid_session.status_code == 400
            denied = await client.post('/v1/chat/completions', headers={'Authorization': 'Bearer invalid'},
                json={'model': 'auto', 'messages': [{'role': 'user', 'content': samples[0]}]})
            assert denied.status_code == 401
        await app.state.trace_publisher.queue.join()
        batches = await app.state.redis.xreadgroup(group, 'test-worker', {stream: '>'}, count=10)
        messages = batches[0][1]
        assert len(messages) == 6
        assert all(secret.encode() not in repr(messages).encode() for secret in samples)
        assert b'1234-5678-9012' not in repr(messages).encode()
        assert key.encode() not in repr(messages).encode()
        for identifier, fields in messages:
            await project_message(app.state.redis, app.state.engine, stream, group, identifier, fields)
            await project_message(app.state.redis, app.state.engine, stream, group, identifier, fields)
        session_ref = None
        async with app.state.engine.connect() as conn:
            for response in responses:
                rows = (await conn.execute(text('SELECT * FROM request_traces WHERE request_id=:id'),
                                           {'id': UUID(response.headers['x-request-id'])})).mappings().all()
                assert len(rows) == 1 and rows[0]['http_status'] == 200 and rows[0]['team_id']
                assert rows[0]['privacy_detected'] is True
                if response is responses[0]:
                    session_ref = derive_session_ref(rows[0]['team_id'], 'refund-session-1')
                assert rows[0]['session_ref'] == (session_ref if response is responses[0] else None)
                assert all(secret not in repr(rows) for secret in samples)
            invalid_rows = (await conn.execute(text('SELECT session_ref,http_status FROM request_traces WHERE request_id=:id'),
                {'id': UUID(invalid_session.headers['x-request-id'])})).mappings().all()
            assert len(invalid_rows) == 1 and invalid_rows[0]['session_ref'] is None and invalid_rows[0]['http_status'] == 400
            denied_rows = (await conn.execute(text('SELECT team_id FROM request_traces WHERE request_id=:id'),
                                       {'id': UUID(denied.headers['x-request-id'])})).all()
            assert len(denied_rows) == 1 and denied_rows[0][0] is None
        assert responses[0].headers['x-tomato-session-ref'] == session_ref
        bad_id = await app.state.redis.xadd(stream, {'event': json.dumps({'body': samples[0]})})
        received = await app.state.redis.xreadgroup(group, 'test-worker', {stream: '>'}, count=1)
        assert received[0][1][0][0] == bad_id
        assert not await project_message(app.state.redis, app.state.engine, stream, group, bad_id, received[0][1][0][1])
        dlq = await app.state.redis.xrange(stream + ':dlq')
        assert samples[0].encode() not in repr(dlq).encode()


async def test_trace_api_excludes_synthetic_conversation_and_upstream_error(caplog, monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    prompt_marker, output_marker, error_marker, argument_marker, result_marker = (
        'tracepromptmarker', 'traceoutputmarker', 'traceerrormarker',
        'toolargumentmarker', 'toolresultmarker',
    )
    namespace = 'tomato:test:trace-boundary:' + uuid4().hex
    upstream_requests = []

    def handler(request):
        upstream_requests.append(request.content)
        if b'triggerupstreamfailure' in request.content:
            return httpx.Response(400, json={'error': {'message': error_marker}})
        return httpx.Response(200, json={'id': 'msg_synthetic', 'model': 'test-anthropic',
            'content': [{'type': 'text', 'text': output_marker}], 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 3, 'output_tokens': 2}})

    gateway = create_app(upstream_transport=httpx.MockTransport(handler),
                         synthetic_models={'anthropic': 'test-anthropic'}, test_namespace=namespace)
    control = create_control(privacy_factory=lambda: None)
    async with gateway.router.lifespan_context(gateway), control.router.lifespan_context(control):
        stream, group = namespace + ':trace:stream', 'trace-boundary'
        await ensure_group(gateway.state.redis, stream, group)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url='http://gateway') as client:
            key = (await client.post('/api/eval/team', json={})).json()['api_key']
            headers = {'Authorization': 'Bearer ' + key}
            good = await client.post('/v1/chat/completions', headers=headers,
                json={'model': 'auto', 'messages': [{'role': 'user', 'content': prompt_marker}], 'max_tokens': 30})
            bad = await client.post('/v1/chat/completions', headers=headers,
                json={'model': 'auto', 'messages': [{'role': 'user', 'content': 'triggerupstreamfailure'}],
                      'max_tokens': 30})
            tool = await client.post('/v1/chat/completions', headers=headers, json={
                'model': 'auto', 'messages': [
                    {'role': 'user', 'content': 'run the synthetic lookup'},
                    {'role': 'assistant', 'content': None, 'tool_calls': [{
                        'id': 'call_synthetic', 'type': 'function', 'function': {
                            'name': 'lookup', 'arguments': json.dumps({'value': argument_marker}),
                        },
                    }]},
                    {'role': 'tool', 'tool_call_id': 'call_synthetic', 'content': result_marker},
                ], 'max_tokens': 30,
            })
            assert good.status_code == 200 and output_marker in good.text
            assert bad.status_code >= 400 and error_marker not in bad.text
            assert tool.status_code == 200
            assert argument_marker.encode() in upstream_requests[-1]
            assert result_marker.encode() in upstream_requests[-1]
        await gateway.state.trace_publisher.queue.join()
        messages = (await gateway.state.redis.xreadgroup(group, 'reader', {stream: '>'}, count=10))[0][1]
        assert len(messages) == 3
        markers = (prompt_marker, output_marker, error_marker, argument_marker, result_marker, key)
        for marker in markers:
            assert marker.encode() not in repr(messages).encode()
            assert marker not in caplog.text
        for identifier, fields in messages:
            assert await project_message(gateway.state.redis, gateway.state.engine, stream, group, identifier, fields)
        token = 'tc_' + uuid4().hex
        async with control.state.engine.begin() as conn:
            team = (await conn.execute(text('SELECT team_id FROM team_keys WHERE digest=:digest'),
                                       {'digest': key_digest(key)})).scalar_one()
            actor = uuid4()
            await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                VALUES (:id,:login,'unused','viewer',:team)'''),
                {'id': actor, 'login': 'trace-viewer-' + uuid4().hex, 'team': team})
            await conn.execute(text('''INSERT INTO control_sessions(id,admin_id,digest,expires_at)
                VALUES (:id,:admin,:digest,:expires)'''),
                {'id': uuid4(), 'admin': actor, 'digest': session_digest(token),
                 'expires': datetime.now(timezone.utc) + timedelta(hours=1)})
            rows = (await conn.execute(text('SELECT * FROM request_traces WHERE team_id=:team'),
                                       {'team': team})).mappings().all()
            for marker in markers:
                assert marker not in repr(rows)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control), base_url='http://control') as client:
            for response in (good, bad, tool):
                detail = await client.get('/api/admin/traces/' + response.headers['x-request-id'],
                    params={'team_id': str(team)}, headers={'Authorization': 'Bearer ' + token})
                assert detail.status_code == 200
                for marker in markers:
                    assert marker not in detail.text
        for marker in markers:
            assert marker not in caplog.text


async def test_pending_trace_is_reclaimed_after_projection_failure(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    import redis.asyncio as redis
    from sqlalchemy.ext.asyncio import create_async_engine
    from datetime import datetime, timezone
    client = redis.from_url(os.environ['REDIS_URL'])
    engine = create_async_engine(os.environ['DATABASE_URL'])
    stream = 'tomato:test:reclaim:' + uuid4().hex
    group = 'test-group'
    try:
        await ensure_group(client, stream, group)
        now = datetime.now(timezone.utc).isoformat()
        event = {'event_id': str(uuid4()), 'request_id': str(uuid4()), 'team_id': None,
                 'http_status': 401, 'provider': None, 'cache_kind': None, 'fallback_count': None,
                 'latency_ms': 1.0, 'started_at': now, 'finished_at': now}
        await client.xadd(stream, {'event': json.dumps(event)})
        delivery = await client.xreadgroup(group, 'worker-crashed', {stream: '>'}, count=1)
        identifier, fields = delivery[0][1][0]
        class BrokenEngine:
            def begin(self):
                raise RuntimeError('synthetic storage outage')
        with pytest.raises(RuntimeError):
            await project_message(client, BrokenEngine(), stream, group, identifier, fields)
        assert (await client.xpending(stream, group))['pending'] == 1
        claimed = await client.xautoclaim(stream, group, 'replacement', min_idle_time=0, start_id='0-0', count=1)
        assert claimed[1][0][0] == identifier
        assert await project_message(client, engine, stream, group, identifier, claimed[1][0][1])
        assert (await client.xpending(stream, group))['pending'] == 0
    finally:
        await engine.dispose()
        await client.aclose()


async def test_retention_never_trims_pending_entries():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated Redis required')
    import redis.asyncio as redis
    client = redis.from_url(os.environ['REDIS_URL'])
    stream = 'tomato:test:trim:' + uuid4().hex
    group = 'test-group'
    try:
        await ensure_group(client, stream, group)
        for identifier in ('1-0', '2-0', '3-0'):
            await client.xadd(stream, {'event': 'synthetic'}, id=identifier)
        deliveries = await client.xreadgroup(group, 'worker', {stream: '>'}, count=3)
        first = deliveries[0][1][0][0]
        await client.xack(stream, group, first)
        assert await trim_acknowledged(client, stream, retention_days=1, now_ms=200_000_000) == 1
        remaining = await client.xrange(stream)
        assert [item[0] for item in remaining] == [b'2-0', b'3-0']
        assert (await client.xpending(stream, group))['pending'] == 2
    finally:
        await client.aclose()


async def test_database_trace_retention_deletes_only_expired_rows():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL required')
    from datetime import datetime, timezone
    from sqlalchemy.ext.asyncio import create_async_engine
    engine = create_async_engine(os.environ['DATABASE_URL'])
    old, recent = uuid4(), uuid4()
    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            try:
                for event, year in ((old, 2001), (recent, 2003)):
                    when = datetime(year, 1, 1, tzinfo=timezone.utc)
                    await conn.execute(text('''INSERT INTO request_traces(event_id,request_id,http_status,
                        latency_ms,started_at,finished_at) VALUES (:event,:request,200,1,:when,:when)'''),
                        {'event': event, 'request': uuid4(), 'when': when})
                await prune_traces(conn, datetime(2002, 1, 1, tzinfo=timezone.utc))
                remaining = (await conn.execute(text('SELECT event_id FROM request_traces WHERE event_id IN (:old,:recent)'),
                                                {'old': old, 'recent': recent})).scalars().all()
                assert remaining == [recent]
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def test_batch_replay_after_commit_before_ack_is_idempotent():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    from datetime import datetime, timezone
    import redis.asyncio as redis
    from redis.exceptions import ConnectionError as RedisConnectionError
    from sqlalchemy.ext.asyncio import create_async_engine
    client = redis.from_url(os.environ['REDIS_URL'])
    engine = create_async_engine(os.environ['DATABASE_URL'])
    stream, group = 'tomato:test:batch:' + uuid4().hex, 'batch-test'
    request_ids = [uuid4(), uuid4()]
    try:
        await ensure_group(client, stream, group)
        now = datetime.now(timezone.utc).isoformat()
        for request_id in request_ids:
            event = {'event_id': str(uuid4()), 'request_id': str(request_id), 'team_id': None,
                     'http_status': 401, 'provider': None, 'cache_kind': None, 'fallback_count': None,
                     'latency_ms': 1.0, 'started_at': now, 'finished_at': now}
            await client.xadd(stream, {'event': json.dumps(event)})
        messages = (await client.xreadgroup(group, 'worker', {stream: '>'}, count=2))[0][1]
        class AckFailure:
            async def xack(self, *args):
                raise RedisConnectionError('synthetic acknowledgement outage')
        with pytest.raises(RedisConnectionError):
            await project_batch(AckFailure(), engine, stream, group, messages)
        assert (await client.xpending(stream, group))['pending'] == 2
        await project_batch(client, engine, stream, group, messages)
        assert (await client.xpending(stream, group))['pending'] == 0
        async with engine.connect() as conn:
            count = (await conn.execute(text('SELECT count(*) FROM request_traces WHERE request_id IN (:a,:b)'),
                                        {'a': request_ids[0], 'b': request_ids[1]})).scalar_one()
            assert count == 2
    finally:
        await engine.dispose()
        await client.aclose()


async def test_running_worker_recovers_after_trace_database_outage(monkeypatch):
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL and Redis required')
    from sqlalchemy.exc import OperationalError
    monkeypatch.setenv('ENABLE_EVAL_HOOKS', 'true')
    namespace = 'tomato:test:worker:' + uuid4().hex
    def handler(_request):
        return httpx.Response(200, json={'id': 'msg_trace', 'model': 'test-anthropic',
            'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 3, 'output_tokens': 2}})
    app = create_app(upstream_transport=httpx.MockTransport(handler),
                     synthetic_models={'anthropic': 'test-anthropic'}, test_namespace=namespace)
    async with app.router.lifespan_context(app):
        stream, group = namespace + ':trace:stream', 'recovery-test'
        await ensure_group(app.state.redis, stream, group)
        class TemporarilyUnavailable:
            available = False
            def begin(self):
                if not self.available:
                    raise OperationalError('synthetic', {}, Exception('offline'))
                return app.state.engine.begin()
        storage = TemporarilyUnavailable()
        stop = asyncio.Event()
        task = asyncio.create_task(serve(app.state.redis, storage, stream, group, stop,
                                         reclaim_idle_ms=0, block_ms=50))
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                key = (await client.post('/api/eval/team', json={})).json()['api_key']
                response = await client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + key},
                    json={'model': 'test-anthropic', 'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 30})
                assert response.status_code == 200
            await app.state.trace_publisher.queue.join()
            async with asyncio.timeout(10):
                while (await app.state.redis.xpending(stream, group))['pending'] != 1:
                    await asyncio.sleep(0.05)
            storage.available = True
            async with asyncio.timeout(10):
                while True:
                    async with app.state.engine.connect() as conn:
                        count = (await conn.execute(text('SELECT count(*) FROM request_traces WHERE request_id=:id'),
                                                   {'id': UUID(response.headers['x-request-id'])})).scalar_one()
                    if count and (await app.state.redis.xpending(stream, group))['pending'] == 0:
                        break
                    await asyncio.sleep(0.05)
            assert (await app.state.redis.xpending(stream, group))['pending'] == 0
        finally:
            stop.set()
            await asyncio.wait_for(task, 5)
