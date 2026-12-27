"""Optional test of real catalog prices with synthetic upstreams only."""
import os
import json
from decimal import Decimal
from uuid import uuid4
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text

from apps.gateway.keys import key_digest
from apps.gateway.main import create_app
from apps.gateway.pricing import amount_inr

pytestmark=pytest.mark.asyncio


async def test_real_catalog_prices_and_native_model_with_mock_transport(monkeypatch):
    if not os.getenv("RUN_REAL_CATALOG_TESTS"):
        pytest.skip("isolated real-price test catalog required")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS","true")
    def handler(request):
        if request.url.host=="api.anthropic.com":
            return httpx.Response(200,json={"id":"msg_synthetic","model":"claude-haiku-5-5",
                "content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn",
                "usage":{"input_tokens":3,"output_tokens":2}})
        return httpx.Response(200,json={"id":"chatcmpl_synthetic","object":"chat.completion",
            "model":"openai/gpt-oss-20b","choices":[{"index":0,
            "message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
            "usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}})
    app=create_app(upstream_transport=httpx.MockTransport(handler),
        synthetic_models={"anthropic":"claude-haiku-5-5","groq":"openai/gpt-oss-20b"},
        test_namespace="test:real-catalog:"+uuid4().hex)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=(await client.post("/api/eval/team",json={"budget_inr":1})).json()["api_key"]
            expected=[("claude-haiku-5-5","claude-haiku-5-5",Decimal("0.000120060")),
                      ("openai/gpt-oss-20b","openai/gpt-oss-20b",Decimal("0.000113595"))]
            for model,native,amount in expected:
                response=await client.post("/v1/chat/completions",headers={"Authorization":"Bearer "+key},
                    json={"model":model,"messages":[{"role":"user","content":"synthetic"}],"max_tokens":30})
                assert response.status_code==200 and response.json()["model"]==native
                async with app.state.engine.connect() as connection:
                    row=(await connection.execute(text("""
                        SELECT a.actual_model,l.charge_inr FROM usage_attempts a
                        JOIN usage_ledger l ON l.attempt_id=a.id
                        JOIN team_keys k ON k.team_id=a.team_id
                        WHERE k.digest=:digest AND a.actual_model=:model
                    """),{"digest":key_digest(key),"model":native})).one()
                    assert row.actual_model==native and row.charge_inr==amount


@pytest.mark.parametrize("provider,model,amount", [
    ("anthropic", "claude-haiku-5-5", Decimal("0.000193942")),
    ("gemini", "gemini-2.5-flash-lite", Decimal("0.000110824")),
])
@pytest.mark.parametrize("stream", [False, True])
async def test_cached_usage_settles_at_versioned_rates(monkeypatch, provider, model, amount, stream):
    if not os.getenv("RUN_REAL_CATALOG_TESTS"):
        pytest.skip("isolated real-price test catalog required")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    def handler(request):
        if provider == "anthropic":
            usage={"input_tokens":3,"output_tokens":2,"cache_read_input_tokens":10,
                   "cache_creation_input_tokens":5,"cache_creation":{
                       "ephemeral_5m_input_tokens":4,"ephemeral_1h_input_tokens":1}}
            if stream:
                events=[{"type":"message_start","message":{"model":"claude-haiku-5-5","usage":usage}},
                        {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}},
                        {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}},
                        {"type":"message_stop"}]
                return httpx.Response(200,text="".join("data: "+json.dumps(event)+"\n\n" for event in events))
            return httpx.Response(200,json={"id":"synthetic","model":"claude-haiku-5-5",
                "content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn",
                "usage":usage})
        event={"modelVersion":"gemini-2.5-flash-lite","candidates":[
            {"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}],
            "usageMetadata":{"promptTokenCount":13,"candidatesTokenCount":2,
                             "totalTokenCount":15,"cachedContentTokenCount":10}}
        return httpx.Response(200,text="data: "+json.dumps(event)+"\n\n") if stream else httpx.Response(200,json=event)
    if provider == "gemini":
        # Historical Gemini accounting remains tested without activating it in the registry.
        from apps.gateway import registry
        from apps.gateway.providers import GeminiProvider
        monkeypatch.setitem(registry.ADAPTERS, "gemini", GeminiProvider)
    app=create_app(upstream_transport=httpx.MockTransport(handler),
        synthetic_models={provider:model}, test_namespace="test:cache-pricing:"+uuid4().hex)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            if provider == "gemini":
                # Recreate only the historical model/pricing snapshot needed to check cached-token
                # semantics; this test-only row is not part of the active provider catalog.
                async with app.state.engine.begin() as connection:
                    snapshot = uuid4().hex
                    version = 9001 + (uuid4().int % 1_000_000_000)
                    await connection.execute(text("""
                        UPDATE models SET enabled=true,context_window=1000000,max_output_tokens=65536,
                            latency_prior_ms=1000,bootstrap_quality_rank=1,
                            capabilities=CAST(:capabilities AS JSON)
                        WHERE id=:model
                        """), {"model": model, "capabilities": json.dumps({"chat": True, "stream": True,
                            "sampling": True, "signed_state_required": False})})
                    await connection.execute(text("""
                        INSERT INTO model_prices
                            (id,model_id,version,input_usd_per_million,output_usd_per_million,
                             cache_read_usd_per_million,source,effective_at,input_token_ceiling)
                        VALUES (:id,:model,:version,:input_rate,:output_rate,:cache_rate,
                                :source,'2000-01-01T00:00:00+00:00',:ceiling)
                    """), [
                        {"id": uuid4(), "model": model, "version": version, "source": "historical-gemini-test-only-"+snapshot,
                         "input_rate": Decimal("0.075"), "output_rate": Decimal("0.30"),
                         "cache_rate": Decimal("0.0375"), "ceiling": 100000},
                        {"id": uuid4(), "model": model, "version": version+1, "source": "historical-gemini-test-only-"+snapshot,
                         "input_rate": Decimal("0.10"), "output_rate": Decimal("0.40"),
                         "cache_rate": Decimal("0.05"), "ceiling": 1000000},
                    ])
            key=(await client.post("/api/eval/team",json={"budget_inr":1})).json()["api_key"]
            response=await client.post("/v1/chat/completions",headers={"Authorization":"Bearer "+key},
                json={"model":model,"messages":[{"role":"user","content":"synthetic"}],"max_tokens":30,
                      "stream":stream})
            assert response.status_code == 200, response.text
            async with app.state.engine.connect() as connection:
                row=(await connection.execute(text("""
                    SELECT a.status,a.price_snapshot,a.reported_usage,a.reserved_tokens,a.reserved_inr,l.charge_inr FROM usage_attempts a
                    JOIN usage_ledger l ON l.attempt_id=a.id WHERE a.request_id=:id
                """),{"id":UUID(response.headers["x-request-id"])})).mappings().one()
            assert row["status"] == "SETTLED" and row["charge_inr"] == amount
            assert row["price_snapshot"]["cache_read_usd_per_million"] is not None
            assert row["reported_usage"]["prompt_tokens_details"]["cached_tokens"] == 10
            reserve_rate = Decimal("0.20") if provider == "anthropic" else Decimal("0.075")
            output_rate = Decimal("0.50") if provider == "anthropic" else Decimal("0.30")
            assert row["reserved_inr"] == amount_inr(row["reserved_tokens"]-30,30,
                reserve_rate,output_rate,Decimal("92.3532"))


async def test_unmapped_real_provider_model_is_held_for_reconciliation(monkeypatch):
    if not os.getenv('RUN_REAL_CATALOG_TESTS'):
        pytest.skip('isolated real-price test catalog required')
    monkeypatch.setenv('ENABLE_EVAL_HOOKS','true')
    def handler(request):
        return httpx.Response(200,json={'id':'msg_synthetic','model':'unmapped-model-v1',
            'content':[{'type':'text','text':'ok'}],'stop_reason':'end_turn',
            'usage':{'input_tokens':3,'output_tokens':2}})
    app=create_app(upstream_transport=httpx.MockTransport(handler),
        synthetic_models={'anthropic':'claude-haiku-5-5'},test_namespace='test:unmapped:'+uuid4().hex)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            key=(await client.post('/api/eval/team',json={'budget_inr':1})).json()['api_key']
            response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+key},
                json={'model':'claude-haiku-5-5','messages':[{'role':'user','content':'synthetic'}],'max_tokens':30})
            assert response.status_code==200 and response.json()['model']=='unmapped-model-v1'
            async with app.state.engine.begin() as connection:
                row=(await connection.execute(text('''
                    SELECT a.status,a.actual_model,a.global_period_id,a.team_period_id,
                           a.reservation_exceeded FROM usage_attempts a JOIN team_keys k ON k.team_id=a.team_id
                    WHERE k.digest=:digest
                '''),{'digest':key_digest(key)})).mappings().one()
                assert row['status']=='UNKNOWN' and row['actual_model']=='unmapped-model-v1'
                assert row['reservation_exceeded']
                # This database is dedicated to isolated synthetic tests.
                await connection.execute(text('UPDATE budget_periods SET admission_blocked=false WHERE id IN (:g,:t)'),
                                         {'g':row['global_period_id'],'t':row['team_period_id']})


@pytest.mark.timeout(25)
async def test_paid_smoke_harness_with_synthetic_provider_transport(monkeypatch, capsys):
    if not os.getenv("RUN_REAL_CATALOG_TESTS"):
        pytest.skip("isolated real-price test catalog required")
    from scripts import milestone2_real_smoke as smoke

    class Counter:
        calls = 0
        counted_input = 0

    class SyntheticProviders(httpx.AsyncBaseTransport):
        def __init__(self, *keys):
            self.anthropic, self.groq = Counter(), Counter()

        async def handle_async_request(self, request):
            is_anthropic = request.url.host == "api.anthropic.com"
            counter = self.anthropic if is_anthropic else self.groq
            counter.calls += 1
            counter.counted_input += 3
            payload = json.loads(await request.aread())
            stream = payload.get("stream")
            if is_anthropic:
                if not stream:
                    return httpx.Response(200, json={"id":"synthetic", "model":"claude-haiku-5-5",
                        "content":[{"type":"text","text":"ok"}], "stop_reason":"end_turn",
                        "usage":{"input_tokens":3,"output_tokens":2}})
                events = [
                    {"type":"message_start","message":{"model":"claude-haiku-5-5","usage":{"input_tokens":3}}},
                    {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}},
                    {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}},
                    {"type":"message_stop"}]
            else:
                if not stream:
                    return httpx.Response(200, json={"id":"chatcmpl_synthetic","object":"chat.completion",
                        "model":"openai/gpt-oss-20b","choices":[{"index":0,
                        "message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
                        "usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}})
                events = [
                    {"id":"chatcmpl_synthetic","model":"openai/gpt-oss-20b","choices":[
                        {"index":0,"delta":{"role":"assistant"},"finish_reason":None}]},
                    {"id":"chatcmpl_synthetic","model":"openai/gpt-oss-20b","choices":[
                        {"index":0,"delta":{"content":"ok"},"finish_reason":None}]},
                    {"id":"chatcmpl_synthetic","model":"openai/gpt-oss-20b","choices":[
                        {"index":0,"delta":{},"finish_reason":"stop"}]},
                    {"id":"chatcmpl_synthetic","model":"openai/gpt-oss-20b","choices":[],
                     "usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}},
                ]
            data = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
            if not is_anthropic and stream:
                data += "data: [DONE]\n\n"
            return httpx.Response(200, content=data.encode(), headers={"content-type":"text/event-stream"})

    monkeypatch.setenv("RUN_REAL_PROVIDERS", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic")
    monkeypatch.setenv("GROQ_API_KEY", "synthetic")
    monkeypatch.setattr(smoke, "BoundedProviders", SyntheticProviders)
    assert await smoke.run() == 0
    output = capsys.readouterr().out
    assert "actual model=claude-haiku-5-5" in output
    assert "actual model=openai/gpt-oss-20b" in output
    assert output.count(": passed;") == 6
