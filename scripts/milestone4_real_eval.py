"""Disabled-by-default, bounded local harness for a separately approved evaluation.

No provider request is made unless RUN_REAL_EVAL=1 is explicitly set. The
production gateway remains gated; this private loopback harness injects a
destination- and quota-limited transport into a separate local application.
"""
import asyncio
import json
import os
import socket
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

import httpx
import uvicorn
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from apps.eval_worker.worker import authenticate_worker, run_one
from apps.gateway.main import create_app

ANTHROPIC = 'claude-haiku-5-5'
GEMINI = 'gemini-2.5-flash-lite'
MAX_PER_PROVIDER = 60
MAX_INPUT_ESTIMATE = 1024
MAX_OUTPUT = 512


class BoundedEvaluationTransport(httpx.AsyncBaseTransport):
    """Allow only two model destinations, bounded generation and count calls."""

    def __init__(self, anthropic_key, gemini_key, *, counter_transport=None, generation_transport=None):
        self.keys = {'anthropic': anthropic_key, 'gemini': gemini_key}
        self.counter = httpx.AsyncClient(transport=counter_transport or httpx.AsyncHTTPTransport(retries=0), timeout=20)
        self.generation = generation_transport or httpx.AsyncHTTPTransport(retries=0)
        self.count_calls = {'anthropic': 0, 'gemini': 0}
        self.generation_calls = {'anthropic': 0, 'gemini': 0}
        self.input_estimates = {'anthropic': 0, 'gemini': 0}

    async def handle_async_request(self, request):
        url = str(request.url)
        anthropic_url = 'https://api.anthropic.com/v1/messages'
        gemini_base = f'https://generativelanguage.googleapis.com/v1beta/models/{GEMINI}'
        if request.method != 'POST' or url not in (anthropic_url, gemini_base + ':generateContent'):
            raise ValueError('Unexpected provider destination')
        provider = 'anthropic' if url == anthropic_url else 'gemini'
        if self.count_calls[provider] >= MAX_PER_PROVIDER or self.generation_calls[provider] >= MAX_PER_PROVIDER:
            raise ValueError('Approved provider call ceiling exceeded')
        data = json.loads(await request.aread())
        if provider == 'anthropic':
            if data.get('model') != ANTHROPIC or data.get('max_tokens') != MAX_OUTPUT or data.get('stream') or data.get('tools'):
                raise ValueError('Unexpected provider request')
            count_url = anthropic_url + '/count_tokens'
            count_headers = {'x-api-key': self.keys[provider], 'anthropic-version': '2023-06-01'}
            count_payload = {name: value for name, value in data.items() if name not in ('max_tokens', 'stream', 'thinking')}
        else:
            if data.get('generationConfig', {}).get('maxOutputTokens') != MAX_OUTPUT or data.get('tools'):
                raise ValueError('Unexpected provider request')
            count_url = gemini_base + ':countTokens'
            count_headers = {'x-goog-api-key': self.keys[provider]}
            count_payload = {'generateContentRequest': {'model': 'models/' + GEMINI, **data}}
        self.count_calls[provider] += 1
        count_response = await self.counter.post(count_url, headers=count_headers, json=count_payload)
        if count_response.status_code != 200:
            raise ValueError('Provider token count unavailable')
        counts = count_response.json()
        tokens = counts.get('input_tokens' if provider == 'anthropic' else 'totalTokens')
        if type(tokens) is not int or not 1 <= tokens <= MAX_INPUT_ESTIMATE:
            raise ValueError('Provider input estimate exceeds approved limit')
        self.input_estimates[provider] += tokens
        self.generation_calls[provider] += 1
        request.headers['x-api-key' if provider == 'anthropic' else 'x-goog-api-key'] = self.keys[provider]
        return await self.generation.handle_async_request(request)

    async def aclose(self):
        await self.counter.aclose()
        await self.generation.aclose()


def verify_budget_period_caps(periods, team, team_cap, global_cap):
    global_periods = [row for row in periods if row['team_id'] is None]
    team_periods = [row for row in periods if row['team_id'] == team]
    if (any(row['limit_inr'] > global_cap for row in global_periods)
            or any(row['limit_inr'] > team_cap for row in team_periods)):
        raise ValueError('Active budget periods exceed the approved cap')


async def stop_failed_run(engine, team, run_id):
    async with engine.begin() as conn:
        await conn.execute(text('''UPDATE eval_runs SET status='PARTIAL',finished_at=now()
            WHERE id=:run AND team_id=:team AND status='RUNNING'
              AND EXISTS (SELECT 1 FROM eval_results WHERE run_id=:run
                          AND (status IN ('FAILED','INTERRUPTED') OR usage_source='unknown'))
              AND NOT EXISTS (SELECT 1 FROM eval_results WHERE run_id=:run AND status='RUNNING')'''),
            {'run': run_id, 'team': team})


async def verify_run(engine, team, run_id, cap, global_cap):
    """Reject any run that is not exactly the reviewed synthetic fixture matrix."""
    fixture = json.loads(Path('fixtures/refund_evaluation.json').read_text(encoding='utf-8'))
    prompts = json.loads(Path('fixtures/refund_prompt_versions.json').read_text(encoding='utf-8'))
    async with engine.connect() as conn:
        run = (await conn.execute(text('''SELECT r.status,r.dataset_id,d.name,t.budget_inr
            FROM eval_runs r JOIN eval_datasets d ON d.id=r.dataset_id JOIN teams t ON t.id=r.team_id
            WHERE r.id=:run AND r.team_id=:team AND d.team_id=:team AND d.sealed=true'''),
            {'run': run_id, 'team': team})).mappings().one_or_none()
        if not run or run['status'] != 'PENDING' or run['name'] != fixture['name'] or run['budget_inr'] > cap:
            raise ValueError('Run or budget is not eligible')
        cases = (await conn.execute(text('''SELECT id,category,input,expected FROM eval_cases
            WHERE dataset_id=:id ORDER BY ordinal'''), {'id': run['dataset_id']})).mappings().all()
        if ([{name: case[name] for name in ('category', 'input', 'expected')} for case in cases] != fixture['cases']
                or len(cases) != 30):
            raise ValueError('Run dataset differs from reviewed fixtures')
        case_ids = {case['id'] for case in cases}
        rows = (await conn.execute(text('''SELECT r.status,r.model_id,r.case_id,v.id AS version_id,v.content,
            v.variables_schema,t.name AS template_name,t.team_id AS template_team FROM eval_results r
            JOIN prompt_versions v ON v.id=r.prompt_version_id JOIN prompt_templates t ON t.id=v.template_id
            WHERE r.run_id=:run'''), {'run': run_id})).mappings().all()
        if len(rows) != 120 or any(row['status'] != 'PENDING' for row in rows):
            raise ValueError('Run must contain 120 fresh pending cases')
        groups = {}
        for row in rows:
            if (row['model_id'] not in (ANTHROPIC, GEMINI) or row['template_name'] != prompts['name']
                    or row['template_team'] != team or row['case_id'] not in case_ids
                    or row['content'] not in prompts['versions'] or row['variables_schema'] != prompts['variables_schema']):
                raise ValueError('Run prompt or model differs from reviewed fixtures')
            key = (row['version_id'], row['model_id'])
            groups.setdefault(key, set()).add(row['case_id'])
        if (len(groups) != 4 or any(group != case_ids for group in groups.values())
                or len({row['version_id'] for row in rows}) != 2
                or {row['content'] for row in rows} != set(prompts['versions'])):
            raise ValueError('Run does not contain the required 2-by-2 matrix')
        periods = (await conn.execute(text('''SELECT team_id,limit_inr FROM budget_periods
            WHERE (team_id IS NULL OR team_id=:team) AND period_start<=now() AND period_end>now()'''),
            {'team': team})).mappings().all()
        verify_budget_period_caps(periods, team, cap, global_cap)


async def main():
    if os.environ.get('RUN_REAL_EVAL') != '1':
        print('Real evaluation disabled; no provider requests made')
        return
    try:
        run_id = UUID(os.environ['EVAL_RUN_ID'])
        cap = Decimal(os.environ['EVAL_MAX_INR'])
        global_cap = Decimal(os.environ['GLOBAL_BUDGET_INR'])
        if not cap.is_finite() or not global_cap.is_finite() or cap <= 0 or global_cap > cap or global_cap < 0:
            raise ValueError()
        if os.environ.get('EVAL_MAX_CALLS') != '120':
            raise ValueError()
        eval_key = os.environ['EVAL_GATEWAY_KEY']
        anthropic_key, gemini_key = os.environ['ANTHROPIC_API_KEY'], os.environ['GEMINI_API_KEY']
        if not anthropic_key.strip() or not gemini_key.strip():
            raise ValueError()
    except (KeyError, ValueError, InvalidOperation):
        raise RuntimeError('Explicit run, credentials, call ceiling and approved budget cap are required') from None
    engine = create_async_engine(os.environ['DATABASE_URL'], pool_pre_ping=True)
    transport = None
    server_task = None
    listener = None
    try:
        team = await authenticate_worker(engine, eval_key)
        await verify_run(engine, team, run_id, cap, global_cap)
        transport = BoundedEvaluationTransport(anthropic_key, gemini_key)
        os.environ['ENABLE_EVAL_HOOKS'] = 'false'
        app = create_app(upstream_transport=transport, synthetic_models={'anthropic': ANTHROPIC, 'gemini': GEMINI})
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level='critical', lifespan='on'))
        server_task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(45):
                while not server.started:
                    if server_task.done():
                        raise RuntimeError('Local gateway startup failed')
                    await asyncio.sleep(0.05)
            stopped = False
            async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}/v1/', timeout=35) as client:
                for _ in range(120):
                    if not await run_one(engine, client, eval_key, team, run_id=run_id):
                        break
                    async with engine.connect() as conn:
                        failures = (await conn.execute(text('''SELECT count(*) FROM eval_results WHERE run_id=:run
                            AND (status IN ('FAILED','INTERRUPTED') OR usage_source='unknown')'''),
                            {'run': run_id})).scalar_one()
                    if failures:
                        await stop_failed_run(engine, team, run_id)
                        print('Evaluation stopped after an error or uncertain usage')
                        stopped = True
                        break
            async with engine.connect() as conn:
                summary = (await conn.execute(text('''SELECT model_id,count(*) AS attempted,
                    count(*) FILTER (WHERE score->>'correct'='true') AS correct,
                    sum(cost_inr) AS known_cost FROM eval_results
                    WHERE run_id=:run AND status IN ('COMPLETED','FAILED','INTERRUPTED') GROUP BY model_id'''),
                    {'run': run_id})).mappings().all()
            print(json.dumps({'provider_count_calls': transport.count_calls,
                              'provider_generation_calls': transport.generation_calls,
                              'reported_input_estimates': transport.input_estimates,
                              'results': [{**dict(row), 'known_cost': str(row['known_cost']) if row['known_cost'] is not None else None}
                                          for row in summary]}))
            if stopped:
                raise RuntimeError('Evaluation stopped after an error or uncertain usage')
        finally:
            server.should_exit = True
            await asyncio.wait_for(server_task, timeout=10)
    finally:
        if listener is not None:
            listener.close()
        if transport is not None:
            await transport.aclose()
        await engine.dispose()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception:
        # Provider messages, connection strings and request bodies are never printed.
        print('Evaluation did not start or stopped because of an error')
        raise SystemExit(1) from None
