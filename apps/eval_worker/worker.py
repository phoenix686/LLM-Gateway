"""Evaluate pinned synthetic cases without replaying possibly sent requests."""
import asyncio
import hashlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from uuid import UUID
from uuid import uuid4

import httpx
import redis.asyncio as redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

logger = logging.getLogger(__name__)


@asynccontextmanager
async def worker_heartbeat(queue, team_id, run_id):
    async def publish():
        while True:
            try:
                await queue.set(f'tomato:eval:worker:{team_id}:{run_id}', 'seen', ex=20)
            except (RedisError, OSError, TimeoutError):
                logger.warning('Evaluation worker heartbeat unavailable')
            await asyncio.sleep(5)

    task = asyncio.create_task(publish())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def authenticate_worker(engine, key):
    if not isinstance(key, str) or not key.startswith('tm_') or len(key) > 128:
        raise RuntimeError('Invalid evaluation credential')
    async with engine.connect() as conn:
        team = (await conn.execute(text('''SELECT k.team_id FROM team_keys k JOIN teams t ON t.id=k.team_id
            WHERE k.digest=:digest AND k.purpose='evaluation' AND k.revoked_at IS NULL AND t.enabled=true'''),
            {'digest': hashlib.sha256(key.encode()).hexdigest()})).scalar_one_or_none()
    if team is None:
        raise RuntimeError('Invalid evaluation credential')
    return team


async def claim_case(engine, team_id, run_id=None):
    async with engine.begin() as conn:
        result = (await conn.execute(text('''SELECT r.id,r.run_id,r.model_id,c.input,c.expected,
                v.version,t.name AS prompt_name,m.capabilities
            FROM eval_results r JOIN eval_runs run ON run.id=r.run_id
            JOIN eval_cases c ON c.id=r.case_id AND c.dataset_id=run.dataset_id
            JOIN prompt_versions v ON v.id=r.prompt_version_id
            JOIN prompt_templates t ON t.id=v.template_id AND t.team_id=run.team_id
            JOIN models m ON m.id=r.model_id
            WHERE run.team_id=:team AND run.status IN ('PENDING','RUNNING') AND r.status='PENDING'
              AND (CAST(:run AS UUID) IS NULL OR run.id=:run)
            ORDER BY run.created_at,r.id FOR UPDATE OF r SKIP LOCKED LIMIT 1'''),
            {'team': team_id, 'run': run_id})).mappings().one_or_none()
        if result is None:
            return None
        capabilities = result['capabilities'] if isinstance(result['capabilities'], dict) else {}
        conditions = {'temperature': 0 if capabilities.get('sampling') is True else None,
                      'max_output_tokens': 512}
        await conn.execute(text("""UPDATE eval_results SET status='RUNNING',started_at=now(),
            generation_conditions=CAST(:conditions AS JSON) WHERE id=:id"""),
            {'id': result['id'], 'conditions': json.dumps(conditions)})
        await conn.execute(text("UPDATE eval_runs SET status='RUNNING' WHERE id=:id AND status='PENDING'"),
                           {'id': result['run_id']})
        return {**dict(result), 'generation_conditions': conditions}


async def finish_case(engine, case, *, status, score=None, latency_ms=None, request_id=None):
    async with engine.begin() as conn:
        cost, source = None, 'unknown' if status == 'INTERRUPTED' else None
        if request_id is not None:
            row = (await conn.execute(text('''SELECT SUM(l.charge_inr) AS cost,
                count(*) FILTER (WHERE a.status <> 'SETTLED') AS unsettled,
                count(*) FILTER (WHERE l.source <> 'provider_reported') AS other_sources
                FROM usage_attempts a LEFT JOIN usage_ledger l ON l.attempt_id=a.id
                WHERE a.request_id=:request'''), {'request': request_id})).mappings().one()
            if row['cost'] is not None and not row['unsettled']:
                cost, source = row['cost'], 'provider_statement' if row['other_sources'] else 'provider_reported'
            elif row['unsettled']:
                source = 'unknown'
        await conn.execute(text('''UPDATE eval_results SET status=:status,score=CAST(:score AS JSON),
            latency_ms=:latency,cost_inr=:cost,usage_source=:source,request_id=:request,finished_at=now()
            WHERE id=:id AND status='RUNNING' '''), {'status': status,
            'score': json.dumps(score) if score is not None else None, 'latency': latency_ms,
            'cost': cost, 'source': source, 'request': request_id, 'id': case['id']})
        await update_run(conn, case['run_id'])


async def update_run(conn, run_id):
    # Serialize finalization, then evaluate the result set in a fresh statement
    # snapshot so simultaneous last completions cannot leave the run RUNNING.
    await conn.execute(text('SELECT id FROM eval_runs WHERE id=:run FOR UPDATE'), {'run': run_id})
    await conn.execute(text('''UPDATE eval_runs SET
        status=CASE WHEN EXISTS(SELECT 1 FROM eval_results WHERE run_id=:run AND status IN ('FAILED','INTERRUPTED'))
                    THEN 'PARTIAL' ELSE 'COMPLETED' END, finished_at=now()
        WHERE id=:run AND status='RUNNING'
          AND NOT EXISTS(SELECT 1 FROM eval_results WHERE run_id=:run AND status IN ('PENDING','RUNNING'))'''),
        {'run': run_id})


async def recover_interrupted(engine, team_id, run_id=None):
    async with engine.begin() as conn:
        rows = (await conn.execute(text('''UPDATE eval_results SET status='INTERRUPTED',finished_at=now(),usage_source='unknown'
            WHERE id IN (SELECT r.id FROM eval_results r JOIN eval_runs run ON run.id=r.run_id
                WHERE run.team_id=:team AND r.status='RUNNING' AND r.started_at < now()-interval '2 minutes'
                  AND (CAST(:run AS UUID) IS NULL OR run.id=:run))
            RETURNING run_id'''), {'team': team_id, 'run': run_id})).scalars().all()
        for run_id in set(rows):
            await update_run(conn, run_id)
        return len(rows)


def evaluation_payload(case):
    payload = {'model': case['model_id'], 'messages': [{'role': 'user', 'content': case['input']['message']}],
               'max_tokens': case['generation_conditions']['max_output_tokens'],
               'tomato_prompt': {'name': case['prompt_name'], 'version': case['version'],
                                 'variables': case['input']['variables']}}
    if case['generation_conditions']['temperature'] is not None:
        payload['temperature'] = case['generation_conditions']['temperature']
    return payload


async def run_one(engine, client, key, team_id, run_id=None):
    case = await claim_case(engine, team_id, run_id)
    if case is None:
        return False
    payload = evaluation_payload(case)
    start = time.monotonic()
    try:
        response = await client.post('/chat/completions', json=payload, headers={'Authorization': 'Bearer ' + key}, timeout=30)
    except httpx.RequestError:
        await finish_case(engine, case, status='INTERRUPTED', latency_ms=(time.monotonic()-start)*1000)
        return True
    latency = (time.monotonic()-start)*1000
    try:
        request_id = UUID(response.headers['x-request-id'])
    except (KeyError, ValueError):
        request_id = None
    if response.status_code != 200:
        await finish_case(engine, case, status='FAILED', latency_ms=latency, request_id=request_id)
        return True
    try:
        data = response.json()
        output = json.loads(data['choices'][0]['message']['content'], parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        correct = isinstance(output, dict) and output == case['expected']
        score = {'correct': correct}
        status = 'COMPLETED'
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        score, status = {'correct': False, 'reason': 'invalid_output'}, 'FAILED'
    await finish_case(engine, case, status=status, score=score, latency_ms=latency, request_id=request_id)
    return True


async def main():
    if os.environ.get('EVAL_RUN_ENABLED', 'false').lower() != 'true':
        print('Evaluation worker is disabled')
        return
    key = os.environ['EVAL_GATEWAY_KEY']
    try:
        run_id = UUID(os.environ['EVAL_RUN_ID'])
        max_calls = int(os.environ['EVAL_MAX_CALLS'])
        if not 1 <= max_calls <= 400:
            raise ValueError()
    except (KeyError, ValueError):
        raise RuntimeError('An explicit evaluation run and call ceiling are required') from None
    engine = create_async_engine(os.environ['DATABASE_URL'], pool_pre_ping=True)
    queue = redis.from_url(os.environ['REDIS_URL'], socket_connect_timeout=2, socket_timeout=3)
    try:
        team = await authenticate_worker(engine, key)
        async with engine.connect() as conn:
            total = (await conn.execute(text('''SELECT count(*) FROM eval_results r
                JOIN eval_runs run ON run.id=r.run_id WHERE run.id=:run AND run.team_id=:team'''),
                {'run': run_id, 'team': team})).scalar_one()
        if not 1 <= total <= max_calls:
            raise RuntimeError('Evaluation run is unavailable or exceeds the configured call ceiling')
        consumer = 'eval-' + uuid4().hex
        async with worker_heartbeat(queue, team, run_id), httpx.AsyncClient(
            base_url=os.environ['GATEWAY_INTERNAL_URL'], timeout=30
        ) as client:
            while True:
                await recover_interrupted(engine, team, run_id)
                if not await run_one(engine, client, key, team, run_id):
                    async with engine.connect() as conn:
                        status = (await conn.execute(text('SELECT status FROM eval_runs WHERE id=:run AND team_id=:team'),
                                                     {'run': run_id, 'team': team})).scalar_one_or_none()
                    if status is None:
                        raise RuntimeError('Evaluation run is unavailable')
                    if status in ('COMPLETED', 'PARTIAL', 'FAILED'):
                        print('Evaluation run finished')
                        return
                    try:
                        try:
                            await queue.xgroup_create('tomato:eval:stream', 'eval-workers', id='0', mkstream=True)
                        except ResponseError as exc:
                            if not str(exc).startswith('BUSYGROUP'):
                                raise
                        notifications = await queue.xreadgroup('eval-workers', consumer,
                            {'tomato:eval:stream': '>'}, count=20, block=1000)
                        for _, messages in notifications:
                            for message_id, _fields in messages:
                                # The notification is a wake-up only; DB polling is authoritative.
                                await queue.xack('tomato:eval:stream', 'eval-workers', message_id)
                    except (RedisError, OSError, TimeoutError):
                        await asyncio.sleep(2)
    finally:
        await queue.aclose()
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
