"""Application-level Milestone 2 tests with deterministic upstream failures."""
import asyncio
import json
import os
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from apps.gateway.keys import key_digest
from apps.gateway.main import create_app
from apps.gateway.pricing import ensure_periods

pytestmark = pytest.mark.asyncio
MESSAGES = [{"role": "user", "content": "synthetic"}]


def anthropic_reply():
    return {"id": "msg_test", "model": "test-anthropic",
            "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 3, "output_tokens": 2}}


def groq_reply():
    return {"id": "chatcmpl_test", "object": "chat.completion", "model": "test-groq",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}


def fixtures(monkeypatch, handler):
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("isolated PostgreSQL and Redis required")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    return create_app(upstream_transport=httpx.MockTransport(handler),
                      synthetic_models={"anthropic": "test-anthropic", "groq": "test-groq"})


async def issue(client, **kwargs):
    response = await client.post("/api/eval/team", json=kwargs)
    assert response.status_code == 200
    return response.json()["api_key"]


async def send(client, key, *, model="auto", headers=None):
    return await client.post("/v1/chat/completions",
        headers={"Authorization": "Bearer " + key, **(headers or {})},
        json={"model": model, "messages": MESSAGES, "max_tokens": 30})


@pytest.mark.parametrize("setting", ["GLOBAL_BUDGET_INR", "GLOBAL_TOKEN_BUDGET",
                                      "GATEWAY_MAX_INFLIGHT", "TEAM_MAX_INFLIGHT",
                                      "PROVIDER_MAX_INFLIGHT"])
async def test_invalid_admission_configuration_fails_closed(monkeypatch, setting):
    calls = []
    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=anthropic_reply())
    monkeypatch.setenv(setting, "invalid")
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            key = await issue(client)
            response = await send(client, key)
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "dependency_unavailable"
            assert calls == []


@pytest.mark.parametrize("failed,expected", [("anthropic", "groq"), ("groq", "anthropic")])
async def test_chaos_fallback_and_accounting(monkeypatch, failed, expected):
    calls = []
    def handler(request):
        name = "anthropic" if request.url.host == "api.anthropic.com" else "groq"
        calls.append(name)
        return httpx.Response(200, json=anthropic_reply() if name == "anthropic" else groq_reply())
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            key = await issue(client)
            response = await send(client, key, headers={"X-Tomato-Chaos": "fail-provider=" + failed})
            assert response.status_code == 200
            assert response.headers["X-Tomato-Provider"] == expected
            assert response.headers["X-Tomato-Chaos-Excluded"] == failed
            if failed == "anthropic":
                assert response.headers["X-Tomato-Fallback-Count"] == "1"
            assert calls == [expected]
            invalid = await send(client, key, headers={"X-Tomato-Chaos": "fail-provider=unknown"})
            assert invalid.status_code == 400 and invalid.json()["error"]["code"] == "invalid_chaos"
        async with app.state.engine.connect() as connection:
            team = (await connection.execute(text("SELECT team_id FROM team_keys WHERE digest=:digest"),
                                              {"digest": key_digest(key)})).scalar_one()
            attempts = (await connection.execute(text(
                "SELECT status,price_snapshot FROM usage_attempts WHERE team_id=:team"), {"team": team})).mappings().all()
            assert len(attempts) == 1 and attempts[0]["status"] == "SETTLED"
            assert attempts[0]["price_snapshot"]["provider"] == expected
        assert not await app.state.redis.keys(app.state.namespace + ":breaker:*")


async def test_retry_creates_separate_reservations_and_holds_unknown(monkeypatch):
    calls = []
    def handler(request):
        calls.append(request.url.host)
        if len(calls) == 1:
            return httpx.Response(503, json={"message": "synthetic private error"})
        return httpx.Response(200, json=anthropic_reply())
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            key = await issue(client)
            response = await send(client, key)
            assert response.status_code == 200 and len(calls) == 2
            assert "synthetic private error" not in response.text
        async with app.state.engine.connect() as connection:
            rows = (await connection.execute(text("""
                SELECT a.status, a.reserved_tokens, a.actual_tokens FROM usage_attempts a
                JOIN team_keys k ON k.team_id=a.team_id WHERE k.digest=:digest ORDER BY a.created_at
            """), {"digest": key_digest(key)})).mappings().all()
            assert [row["status"] for row in rows] == ["UNKNOWN", "SETTLED"]
            assert rows[0]["reserved_tokens"] > 0 and rows[1]["actual_tokens"] == 5


async def test_zero_budget_and_per_key_rpm(monkeypatch):
    calls = []
    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=anthropic_reply())
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            zero = await issue(client, rpm=5, budget_inr=0)
            result = await send(client, zero)
            assert result.status_code == 429 and not calls
            assert result.json()["error"]["code"] == "budget_exceeded"
            zero_rpm = await issue(client, rpm=0, budget_inr=100)
            result = await send(client, zero_rpm)
            assert result.status_code == 429 and result.json()["error"]["code"] == "rate_limit_exceeded"
            assert not calls
            key = await issue(client, rpm=2)
            assert (await send(client, key)).status_code == 200
            assert (await send(client, key)).status_code == 200
            result = await send(client, key)
            assert result.status_code == 429
            assert result.json()["error"]["code"] == "rate_limit_exceeded"
            assert 1 <= int(result.headers["retry-after"]) <= 60
            assert len(calls) == 2
            other = await issue(client, rpm=2)
            assert (await send(client, other)).status_code == 200
            assert len(calls) == 3


async def test_global_budget_blocks_evaluator_teams_before_upstream(monkeypatch):
    calls = []
    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=anthropic_reply())
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            keys = [await issue(client, budget_inr=100) for _ in range(2)]
            async with app.state.engine.begin() as conn:
                team = (await conn.execute(text("SELECT team_id FROM team_keys WHERE digest=:digest"),
                                           {"digest": key_digest(keys[0])})).scalar_one()
                period, _ = await ensure_periods(conn, team_id=team, global_limit_inr=Decimal("500"),
                                                  global_token_limit=100000000, now=datetime.now(timezone.utc))
                original = (await conn.execute(text(
                    "SELECT limit_inr FROM budget_periods WHERE id=:id FOR UPDATE"),
                    {"id": period})).scalar_one()
                await conn.execute(text("UPDATE budget_periods SET limit_inr=0 WHERE id=:id"), {"id": period})
            try:
                for key in keys:
                    response = await send(client, key)
                    assert response.status_code == 429
                    assert response.json()["error"]["code"] == "budget_exceeded"
                assert calls == []
            finally:
                async with app.state.engine.begin() as conn:
                    await conn.execute(text("UPDATE budget_periods SET limit_inr=:limit WHERE id=:id"),
                                       {"limit": original, "id": period})


@pytest.mark.parametrize(("setting", "error_code"), [
    ("GLOBAL_BUDGET_INR", "budget_exceeded"),
    ("GLOBAL_TOKEN_BUDGET", "token_budget_exceeded"),
])
async def test_lowered_global_setting_limits_existing_period(monkeypatch, setting, error_code):
    calls = []
    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=anthropic_reply())
    monkeypatch.setenv("GLOBAL_BUDGET_INR", "500")
    monkeypatch.setenv("GLOBAL_TOKEN_BUDGET", "100000000")
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            keys = [await issue(client, budget_inr=100) for _ in range(2)]
            assert (await send(client, keys[0])).status_code == 200
            monkeypatch.setenv(setting, "0")
            for key in keys:
                response = await send(client, key)
                assert response.status_code == 429
                assert response.json()["error"]["code"] == error_code
            assert len(calls) == 1
            monkeypatch.setenv(setting, "500" if setting == "GLOBAL_BUDGET_INR" else "100000000")
            assert (await send(client, keys[1])).status_code == 200
            assert len(calls) == 2


async def test_team_concurrency_and_cancel_release(monkeypatch):
    started = asyncio.Event()
    never = asyncio.Event()
    async def handler(request):
        started.set()
        await never.wait()
        return httpx.Response(200, json=anthropic_reply())
    monkeypatch.setenv("TEAM_MAX_INFLIGHT", "1")
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            key = await issue(client)
            first = asyncio.create_task(send(client, key))
            await asyncio.wait_for(started.wait(), 3)
            second = await send(client, key)
            assert second.status_code == 429
            assert second.json()["error"]["code"] == "team_concurrency_exceeded"
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            keys = await app.state.redis.keys(app.state.namespace + ":team:*")
            assert all(count == 0 for count in await asyncio.gather(*(app.state.redis.zcard(key) for key in keys)))

async def test_retry_then_fallback_creates_one_reservation_per_attempt(monkeypatch):
    calls = []
    def handler(request):
        name = "anthropic" if request.url.host == "api.anthropic.com" else "groq"
        calls.append(name)
        if name == "anthropic":
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"private": "synthetic"})
        return httpx.Response(200, json=groq_reply())
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            key = await issue(client)
            response = await send(client, key)
            assert response.status_code == 200 and response.headers["X-Tomato-Provider"] == "groq"
            assert calls == ["anthropic", "anthropic", "groq"]
        async with app.state.engine.connect() as connection:
            attempts = (await connection.execute(text("""
                SELECT a.status,a.ordinal,a.price_snapshot,a.actual_tokens,a.error_class,a.attempt_elapsed_ms FROM usage_attempts a
                JOIN team_keys k ON k.team_id=a.team_id WHERE k.digest=:digest ORDER BY a.ordinal
            """), {"digest": key_digest(key)})).mappings().all()
            assert [row["status"] for row in attempts] == ["UNKNOWN", "UNKNOWN", "SETTLED"]
            assert [row["ordinal"] for row in attempts] == [1, 2, 3]
            assert [row["price_snapshot"]["provider"] for row in attempts] == calls
            assert [row["price_snapshot"]["attempt_kind"] for row in attempts] == ['initial', 'retry', 'fallback']
            assert [row['error_class'] for row in attempts] == ['rate_limited', 'rate_limited', None]
            assert all(row['attempt_elapsed_ms'] >= 0 for row in attempts)
            assert attempts[-1]["actual_tokens"] == 5


@pytest.mark.parametrize("status,expected_calls,expected_status", [(400, 1, 400), (401, 2, 200)])
async def test_permanent_errors_do_not_retry_same_provider(monkeypatch, status, expected_calls, expected_status):
    calls = []
    def handler(request):
        name = "anthropic" if request.url.host == "api.anthropic.com" else "groq"
        calls.append(name)
        if name == "anthropic":
            return httpx.Response(status, json={"private": "synthetic"})
        return httpx.Response(200, json=groq_reply())
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            key = await issue(client)
            response = await send(client, key)
            assert response.status_code == expected_status
            assert len(calls) == expected_calls and calls.count("anthropic") == 1
            assert "synthetic" not in response.text


async def test_cached_usage_is_retained_for_reconciliation(monkeypatch):
    def handler(request):
        response = anthropic_reply()
        response["usage"]["cache_read_input_tokens"] = 10
        response["usage"]["cache_creation_input_tokens"] = 5
        return httpx.Response(200, json=response)
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            key = await issue(client)
            response = await send(client, key)
            assert response.status_code == 200
        async with app.state.engine.connect() as connection:
            row = (await connection.execute(text("""
                SELECT a.status,a.reported_usage,a.actual_model,a.reserved_tokens,a.global_period_id,a.team_period_id
                FROM usage_attempts a JOIN team_keys k ON k.team_id=a.team_id
                WHERE k.digest=:digest
            """), {"digest": key_digest(key)})).mappings().one()
            assert row["status"] == "UNKNOWN" and row["reserved_tokens"] > 0
            assert row["actual_model"] == "test-anthropic"
            assert row["reported_usage"]["prompt_tokens_details"] == {"cached_tokens":10,"cache_write_tokens":5}
        # The shared global period belongs to this isolated test database.
        async with app.state.engine.begin() as connection:
            blocked=(await connection.execute(text("SELECT admission_blocked FROM budget_periods WHERE id=:id"),
                                              {"id":row["global_period_id"]})).scalar_one()
            assert blocked
            await connection.execute(text("UPDATE budget_periods SET admission_blocked=false WHERE id IN (:g,:t)"),
                                     {"g":row["global_period_id"],"t":row["team_period_id"]})


async def test_interrupted_stream_never_falls_back_or_finishes(monkeypatch):
    calls = []
    def handler(request):
        calls.append(request.url.host)
        frames = [
            {"type":"message_start","message":{"model":"resolved-anthropic-v1","usage":{"input_tokens":3}}},
            {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"first " + "x"*1100}},
        ]
        data = "".join("data: "+json.dumps(frame)+"\n\n" for frame in frames)
        data += "data: malformed-synthetic\n\n"
        return httpx.Response(200, text=data, headers={"content-type":"text/event-stream"})
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            key = await issue(client)
            response = await client.post("/v1/chat/completions", headers={"Authorization":"Bearer "+key},
                json={"model":"auto", "messages":MESSAGES, "stream":True, "max_tokens":30})
            assert response.status_code == 200
            assert "first" in response.text and "provider_unavailable" in response.text
            assert "resolved-anthropic-v1" in response.text and "[DONE]" not in response.text
            assert len(calls) == 1
            await app.state.trace_publisher.queue.join()
            trace_entries = await app.state.redis.xrange(app.state.namespace + ':trace:stream')
            event = next(json.loads(fields[b'event']) for _, fields in trace_entries
                         if json.loads(fields[b'event'])['request_id'] == response.headers['x-request-id'])
            assert event['outcome'] == 'stream_error' and event['http_status'] == 200
            assert event['ttft_ms'] is not None
            assert event['upstream_http_wait_ms'] >= 0 and event['residual_elapsed_ms'] >= 0
        async with app.state.engine.connect() as connection:
            rows = (await connection.execute(text("""
                SELECT a.status,a.actual_model FROM usage_attempts a JOIN team_keys k ON k.team_id=a.team_id
                WHERE k.digest=:digest
            """), {"digest":key_digest(key)})).mappings().all()
            assert len(rows) == 1 and rows[0]["status"] == "UNKNOWN"
            assert rows[0]["actual_model"] == "resolved-anthropic-v1"


async def test_provider_bulkhead_allows_other_provider(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []
    async def handler(request):
        name = "anthropic" if request.url.host == "api.anthropic.com" else "groq"
        calls.append(name)
        if name == "anthropic":
            started.set()
            await release.wait()
            return httpx.Response(200, json=anthropic_reply())
        return httpx.Response(200, json=groq_reply())
    monkeypatch.setenv("PROVIDER_MAX_INFLIGHT", "1")
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            key_a, key_b = await issue(client), await issue(client)
            first = asyncio.create_task(send(client, key_a))
            await asyncio.wait_for(started.wait(), 3)
            second = await send(client, key_b)
            assert second.status_code == 200
            assert second.headers["X-Tomato-Provider"] == "groq"
            release.set()
            assert (await first).status_code == 200
            assert calls == ["anthropic", "groq"]


async def test_redis_unavailable_rejects_before_upstream(monkeypatch):
    from redis.exceptions import ConnectionError as RedisConnectionError
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=anthropic_reply())
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            key = await issue(client)
            async def failure(*args, **kwargs):
                raise RedisConnectionError("private synthetic redis detail")
            monkeypatch.setattr(app.state.redis, "eval", failure)
            response = await send(client, key)
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "dependency_unavailable"
            assert not calls and "private synthetic" not in response.text

async def test_persisted_quality_scope_and_latency_routing(monkeypatch):
    from uuid import uuid4
    from datetime import datetime, timezone
    calls = []
    def handler(request):
        provider = "anthropic" if request.url.host == "api.anthropic.com" else "groq"
        calls.append(provider)
        return httpx.Response(200, json=anthropic_reply() if provider == "anthropic" else groq_reply())
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            quality_key = await issue(client)
            other_key = await issue(client)
            prompt = uuid4()
            async with app.state.engine.begin() as connection:
                team = (await connection.execute(text("SELECT team_id FROM team_keys WHERE digest=:digest"),
                                                {"digest":key_digest(quality_key)})).scalar_one()
                other = (await connection.execute(text("SELECT team_id FROM team_keys WHERE digest=:digest"),
                                                 {"digest":key_digest(other_key)})).scalar_one()
                await connection.execute(text("""
                    INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,
                                         quality_task,quality_prompt_version_id)
                    VALUES (:id,:team,2,'test-anthropic','best_quality',
                            CAST(:allowed AS JSON),'refund',:prompt)
                """), {"id":uuid4(),"team":team,"allowed":json.dumps(["test-anthropic","test-groq"]),"prompt":prompt})
                for score_team, task, model, score in (
                    (team, "refund", "test-anthropic", "0.4"),
                    (team, "refund", "test-groq", "0.9"),
                    (other, "refund", "test-anthropic", "1.0"),
                    (team, "unrelated", "test-anthropic", "1.0"),
                ):
                    await connection.execute(text("""
                        INSERT INTO approved_model_scores(id,team_id,task,prompt_version_id,model_id,run_id,score,approved_at)
                        VALUES (:id,:team,:task,:prompt,:model,:run,:score,:when)
                    """), {"id":uuid4(),"team":score_team,"task":task,"prompt":prompt,
                           "model":model,"run":uuid4(),"score":score,"when":datetime.now(timezone.utc)})
            response = await send(client, quality_key)
            assert response.status_code == 200 and response.headers["X-Tomato-Provider"] == "groq"
            assert calls == ["groq"]


async def test_global_concurrency_is_shared_between_teams(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    async def handler(request):
        started.set()
        await release.wait()
        return httpx.Response(200, json=anthropic_reply())
    monkeypatch.setenv("GATEWAY_MAX_INFLIGHT", "1")
    app = fixtures(monkeypatch, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            first, second = await issue(client), await issue(client)
            active = asyncio.create_task(send(client, first))
            await asyncio.wait_for(started.wait(), 3)
            denied = await send(client, second)
            assert denied.status_code == 503 and denied.json()["error"]["code"] == "overloaded"
            release.set()
            assert (await active).status_code == 200


@pytest.mark.parametrize("stream", [False, True])
async def test_zero_tokens_rejected_before_provider(monkeypatch, stream):
    calls=[]
    app=fixtures(monkeypatch, lambda request: calls.append(request) or httpx.Response(200, json=anthropic_reply()))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=await issue(client)
            async with app.state.engine.begin() as connection:
                await connection.execute(text("""
                    UPDATE teams SET token_budget=0 WHERE id=(SELECT team_id FROM team_keys WHERE digest=:digest)
                """), {"digest":key_digest(key)})
            response=await client.post("/v1/chat/completions", headers={"Authorization":"Bearer "+key},
                json={"model":"auto", "messages":MESSAGES, "max_tokens":30, "stream":stream})
            assert response.status_code==429 and not calls
            assert response.json()["error"]["code"]=="token_budget_exceeded"


async def test_tool_history_is_not_replayed_to_another_provider(monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(503,json={"error":"synthetic"})
    app=fixtures(monkeypatch,handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=await issue(client)
            history=[{"role":"user","content":"synthetic"},
                     {"role":"assistant","content":None,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"lookup","arguments":"{}"}}]},
                     {"role":"tool","tool_call_id":"call_1","content":"result"}]
            response=await client.post("/v1/chat/completions",headers={"Authorization":"Bearer "+key},
                                       json={"model":"test-anthropic","messages":history,"max_tokens":30})
            assert response.status_code==503
            assert calls and set(calls)=={"api.anthropic.com"}

async def test_admission_is_shared_across_gateway_replicas(monkeypatch):
    from uuid import uuid4
    started, release = asyncio.Event(), asyncio.Event()
    async def handler(request):
        started.set()
        await release.wait()
        return httpx.Response(200,json=anthropic_reply())
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("local infrastructure required")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS","true")
    monkeypatch.setenv("GATEWAY_MAX_INFLIGHT","1")
    namespace="test:replicas:"+uuid4().hex
    def make_app():
        return create_app(upstream_transport=httpx.MockTransport(handler),
                          synthetic_models={"anthropic":"test-anthropic"},test_namespace=namespace)
    app_a,app_b=make_app(),make_app()
    async with app_a.router.lifespan_context(app_a), app_b.router.lifespan_context(app_b):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_a),base_url="http://a") as a,                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app_b),base_url="http://b") as b:
            first,second=await issue(a),await issue(b)
            active=asyncio.create_task(send(a,first))
            await asyncio.wait_for(started.wait(),3)
            denied=await send(b,second)
            assert denied.status_code==503 and denied.json()["error"]["code"]=="overloaded"
            release.set()
            assert (await active).status_code==200


async def test_database_failure_rejects_before_upstream(monkeypatch):
    from contextlib import asynccontextmanager
    from sqlalchemy.exc import SQLAlchemyError
    calls=[]
    app=fixtures(monkeypatch,lambda request:calls.append(request) or httpx.Response(200,json=anthropic_reply()))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=await issue(client)
            original=app.state.engine
            class BrokenEngine:
                @asynccontextmanager
                async def connect(self):
                    raise SQLAlchemyError("private synthetic database detail")
                    yield
            app.state.engine=BrokenEngine()
            try:
                response=await send(client,key)
                assert response.status_code==503 and not calls
                assert "private synthetic" not in response.text
            finally:
                app.state.engine=original


async def test_failed_settlement_holds_reservation_and_does_not_retry(monkeypatch):
    import apps.gateway.execution as execution
    from sqlalchemy.exc import SQLAlchemyError
    calls=[]
    app=fixtures(monkeypatch,lambda request:calls.append(request) or httpx.Response(200,json=anthropic_reply()))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=await issue(client)
            async def broken_settlement(*args,**kwargs):
                raise SQLAlchemyError("private synthetic accounting failure")
            monkeypatch.setattr(execution,"settle",broken_settlement)
            response=await send(client,key)
            assert response.status_code==503 and len(calls)==1
            assert "private synthetic" not in response.text
            again=await send(client,key)
            assert again.status_code==503 and len(calls)==1
            assert await app.state.redis.get(app.state.namespace+":accounting:paused")
        async with app.state.engine.connect() as connection:
            row=(await connection.execute(text("""
                SELECT a.status,a.reserved_tokens FROM usage_attempts a JOIN team_keys k ON a.team_id=k.team_id
                WHERE k.digest=:digest
            """),{"digest":key_digest(key)})).one()
            assert row.status=="POSSIBLY_SENT" and row.reserved_tokens>0


@pytest.mark.parametrize("stream",[False,True])
async def test_provider_native_model_is_returned_and_recorded(monkeypatch,stream):
    def handler(request):
        if stream:
            chunks=[{"type":"message_start","message":{"model":"resolved-native-v2","usage":{"input_tokens":3}}},
                    {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}},
                    {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}},
                    {"type":"message_stop"}]
            body="".join("data: "+json.dumps(chunk)+"\n\n" for chunk in chunks)
            return httpx.Response(200,text=body,headers={"content-type":"text/event-stream"})
        response=anthropic_reply()
        response["model"]="resolved-native-v2"
        return httpx.Response(200,json=response)
    app=fixtures(monkeypatch,handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=await issue(client)
            response=await client.post("/v1/chat/completions",headers={"Authorization":"Bearer "+key},
                json={"model":"auto","messages":MESSAGES,"stream":stream,"max_tokens":30})
            assert response.status_code==200
            if stream:
                chunks=[json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data: {")]
                assert {chunk["model"] for chunk in chunks}=={"resolved-native-v2"}
            else:
                assert response.json()["model"]=="resolved-native-v2"
        async with app.state.engine.connect() as connection:
            actual=(await connection.execute(text("""
                SELECT a.actual_model FROM usage_attempts a JOIN team_keys k ON a.team_id=k.team_id
                WHERE k.digest=:digest
            """),{"digest":key_digest(key)})).scalar_one()
            assert actual=="resolved-native-v2"

async def test_credential_rejection_disables_only_that_credential(monkeypatch):
    calls=[]
    def handler(request):
        name="anthropic" if request.url.host=="api.anthropic.com" else "groq"
        calls.append(name)
        if name=="anthropic":
            return httpx.Response(401,json={"error":"private synthetic credential"})
        return httpx.Response(200,json=groq_reply())
    app=fixtures(monkeypatch,handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            first,second=await issue(client),await issue(client)
            assert (await send(client,first)).headers["X-Tomato-Provider"]=="groq"
            assert (await send(client,second)).headers["X-Tomato-Provider"]=="groq"
            assert calls==["anthropic","groq","groq"]
        keys=await app.state.redis.keys(app.state.namespace+":credential:disabled:anthropic:*")
        assert len(keys)==1
        count=await app.state.redis.get(app.state.namespace+":metrics:credential_rejections")
        assert int(count)==1


async def test_breaker_opens_then_allows_one_half_open_probe(monkeypatch):
    failure=True
    probe_started, release=asyncio.Event(),asyncio.Event()
    calls=[]
    async def handler(request):
        nonlocal failure
        name="anthropic" if request.url.host=="api.anthropic.com" else "groq"
        calls.append(name)
        if name=="groq":
            return httpx.Response(200,json=groq_reply())
        if failure:
            return httpx.Response(503,json={"error":"synthetic"})
        probe_started.set()
        await release.wait()
        return httpx.Response(200,json=anthropic_reply())
    app=fixtures(monkeypatch,handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            keys=[await issue(client) for _ in range(5)]
            for key in keys[:2]:
                response=await send(client,key)
                assert response.status_code==200 and response.headers["X-Tomato-Provider"]=="groq"
            assert calls.count("anthropic")==3
            breaker=app.state.namespace+":breaker:provider:anthropic:test-anthropic"
            assert (await app.state.redis.hget(breaker,"state"))==b"open"
            # Advance the state by setting an expired deadline, without changing provider health.
            await app.state.redis.hset(breaker,"until",0)
            failure=False
            first=asyncio.create_task(send(client,keys[2]))
            await asyncio.wait_for(probe_started.wait(),3)
            parallel=await asyncio.gather(send(client,keys[3]),send(client,keys[4]))
            assert all(response.status_code==200 and response.headers["X-Tomato-Provider"]=="groq"
                       for response in parallel)
            assert calls.count("anthropic")==4
            release.set()
            assert (await first).headers["X-Tomato-Provider"]=="anthropic"
            assert (await app.state.redis.hget(breaker,"state"))==b"closed"


async def test_all_providers_unavailable_is_bounded(monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(503,json={"error":"private synthetic"})
    app=fixtures(monkeypatch,handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=await issue(client)
            response=await asyncio.wait_for(send(client,key),4)
            assert response.status_code==503 and len(calls)==3
            assert "private synthetic" not in response.text


async def test_retry_after_beyond_deadline_skips_retry(monkeypatch):
    calls=[]
    def handler(request):
        name="anthropic" if request.url.host=="api.anthropic.com" else "groq"
        calls.append(name)
        if name=="anthropic":
            return httpx.Response(429,headers={"Retry-After":"120"},json={"error":"synthetic"})
        return httpx.Response(200,json=groq_reply())
    app=fixtures(monkeypatch,handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=await issue(client)
            response=await asyncio.wait_for(send(client,key),4)
            assert response.status_code==200 and response.headers["X-Tomato-Provider"]=="groq"
            assert calls==["anthropic","groq"]


async def test_known_model_forbidden_by_team_allowlist(monkeypatch):
    from uuid import uuid4
    calls=[]
    app=fixtures(monkeypatch,lambda request:calls.append(request) or httpx.Response(200,json=anthropic_reply()))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=await issue(client)
            async with app.state.engine.begin() as connection:
                team=(await connection.execute(text("SELECT team_id FROM team_keys WHERE digest=:digest"),{"digest":key_digest(key)})).scalar_one()
                await connection.execute(text("""
                    INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models)
                    VALUES (:id,:team,2,'test-anthropic','cheapest',CAST(:allowed AS JSON))
                """),{"id":uuid4(),"team":team,"allowed":json.dumps(["test-anthropic"])})
            response=await send(client,key,model="test-groq")
            assert response.status_code==403 and response.json()["error"]["code"]=="model_not_allowed"
            assert not calls

@pytest.mark.parametrize("stream",[False,True])
async def test_fallback_tool_origin_pins_followup_and_is_tenant_scoped(monkeypatch,stream):
    calls=[]
    def handler(request):
        payload=json.loads(request.content)
        calls.append((request.url.host,request.url.path))
        if request.url.host=="api.anthropic.com":
            # An unrelated tenant's unrecorded history follows that tenant's own policy.
            return httpx.Response(200,json=anthropic_reply())
        has_tool_result=any(message.get("role")=="tool" for message in payload["messages"])
        if payload.get("stream"):
            if has_tool_result:
                events=[
                    {"id":"chatcmpl-followup","model":"resolved-groq-v2","choices":[
                        {"index":0,"delta":{"role":"assistant"},"finish_reason":None}]},
                    {"id":"chatcmpl-followup","model":"resolved-groq-v2","choices":[
                        {"index":0,"delta":{"content":"ok"},"finish_reason":None}]},
                    {"id":"chatcmpl-followup","model":"resolved-groq-v2","choices":[
                        {"index":0,"delta":{},"finish_reason":"stop"}]},
                    {"id":"chatcmpl-followup","model":"resolved-groq-v2","choices":[],
                     "usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}},
                ]
            else:
                events=[
                    {"id":"chatcmpl-tool","model":"resolved-groq-v2","choices":[
                        {"index":0,"delta":{"role":"assistant"},"finish_reason":None}]},
                    {"id":"chatcmpl-tool","model":"resolved-groq-v2","choices":[
                        {"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_groq_tool",
                         "type":"function","function":{"name":"lookup","arguments":'{"id":1}'}}]},
                         "finish_reason":None}]},
                    {"id":"chatcmpl-tool","model":"resolved-groq-v2","choices":[
                        {"index":0,"delta":{},"finish_reason":"tool_calls"}]},
                    {"id":"chatcmpl-tool","model":"resolved-groq-v2","choices":[],
                     "usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}},
                ]
            data="".join("data: "+json.dumps(event)+"\n\n" for event in events)+"data: [DONE]\n\n"
            return httpx.Response(200,text=data,headers={"content-type":"text/event-stream"})
        message=({"role":"assistant","content":"ok"} if has_tool_result else
                 {"role":"assistant","content":None,"tool_calls":[{"id":"call_groq_tool","type":"function",
                  "function":{"name":"lookup","arguments":"{\"id\":1}"}}]})
        return httpx.Response(200,json={"id":"chatcmpl-tool","object":"chat.completion",
            "model":"resolved-groq-v2","choices":[{"index":0,"message":message,
            "finish_reason":"stop" if has_tool_result else "tool_calls"}],
            "usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}})
    app=fixtures(monkeypatch,handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            owner,other=await issue(client),await issue(client)
            body={"model":"auto","messages":MESSAGES,"max_tokens":30,"stream":stream,
                  "tools":[{"type":"function","function":{"name":"lookup","parameters":{"type":"object"}}}]}
            response=await client.post("/v1/chat/completions",headers={"Authorization":"Bearer "+owner,
                "X-Tomato-Chaos":"fail-provider=anthropic"},json=body)
            assert response.status_code==200 and response.headers["X-Tomato-Provider"]=="groq"
            if stream:
                chunks=[json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data: {")]
                calls_out=[call for chunk in chunks for choice in chunk["choices"]
                           for call in choice["delta"].get("tool_calls",[])]
                call={"id":calls_out[0]["id"],"type":"function",
                      "function":{"name":calls_out[0]["function"]["name"],"arguments":calls_out[0]["function"]["arguments"]}}
            else:
                call=response.json()["choices"][0]["message"]["tool_calls"][0]
            history=[*MESSAGES,{"role":"assistant","content":None,"tool_calls":[call]},
                     {"role":"tool","tool_call_id":call["id"],"content":"synthetic result"}]
            follow={"model":"auto","messages":history,"max_tokens":30}
            response=await client.post("/v1/chat/completions",headers={"Authorization":"Bearer "+owner},json=follow)
            await app.state.trace_publisher.queue.join()
            rows=await app.state.redis.xrange(app.state.trace_publisher.stream)
            reason=next((json.loads(fields[b'event']) for _,fields in reversed(rows)
                         if json.loads(fields[b'event']).get('request_id')==response.headers.get('x-request-id')),None)
            assert response.status_code==200 and response.headers["X-Tomato-Provider"]=="groq", (
                response.text, reason and reason.get('guardrail'),
                reason and reason.get('guardrail_reason'), reason and reason.get('spans'))
            assert calls[-1][0]=="api.groq.com" and calls[-1][1]=="/openai/v1/chat/completions"
            response=await client.post("/v1/chat/completions",headers={"Authorization":"Bearer "+other},json=follow)
            assert response.status_code==200 and response.headers["X-Tomato-Provider"]=="anthropic"
            conflicting=await client.post("/v1/chat/completions",headers={"Authorization":"Bearer "+owner},
                                          json={**follow,"model":"test-anthropic"})
            assert conflicting.status_code==400

async def test_accounting_failure_pauses_other_replica(monkeypatch):
    import apps.gateway.execution as execution
    from sqlalchemy.exc import SQLAlchemyError
    from uuid import uuid4
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("local infrastructure required")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS","true")
    namespace="test:accounting:replicas:"+uuid4().hex
    calls=[]
    def handler(request):
        calls.append(request)
        return httpx.Response(200,json=anthropic_reply())
    def make_app():
        return create_app(upstream_transport=httpx.MockTransport(handler),
                          synthetic_models={"anthropic":"test-anthropic"},test_namespace=namespace)
    a,b=make_app(),make_app()
    async with a.router.lifespan_context(a), b.router.lifespan_context(b):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=a),base_url="http://a") as client_a,                    httpx.AsyncClient(transport=httpx.ASGITransport(app=b),base_url="http://b") as client_b:
            first,second=await issue(client_a),await issue(client_b)
            async def failed_settle(*args,**kwargs):
                raise SQLAlchemyError("synthetic")
            monkeypatch.setattr(execution,"settle",failed_settle)
            assert (await send(client_a,first)).status_code==503
            assert (await send(client_b,second)).status_code==503
            assert len(calls)==1
