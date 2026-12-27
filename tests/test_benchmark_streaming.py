import asyncio
import json
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from scripts import benchmark_streaming as benchmark
from packages.common.timing import upstream_timing


def test_benchmark_requires_explicit_disposable_loopback(monkeypatch):
    monkeypatch.delenv("SYNTHETIC_BENCHMARK_CONFIRM", raising=False)
    with pytest.raises(SystemExit, match="disposable-only"):
        benchmark.validate_environment()

    monkeypatch.setenv("SYNTHETIC_BENCHMARK_CONFIRM", "disposable-only")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:password@127.0.0.1/test")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1/0")
    monkeypatch.setenv("SYNTHETIC_BENCHMARK_OUTPUT", "results.json")
    benchmark.validate_environment()
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:password@example.com/test")
    with pytest.raises(SystemExit, match="DATABASE_URL"):
        benchmark.validate_environment()
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:password@127.0.0.1/test")
    monkeypatch.setenv("REDIS_URL", "redis://example.com/0")
    with pytest.raises(SystemExit, match="REDIS_URL"):
        benchmark.validate_environment()
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1/0")
    monkeypatch.delenv("SYNTHETIC_BENCHMARK_OUTPUT")
    with pytest.raises(SystemExit, match="SYNTHETIC_BENCHMARK_OUTPUT"):
        benchmark.validate_environment()
    monkeypatch.setenv("SYNTHETIC_BENCHMARK_OUTPUT", "results.json")
    monkeypatch.setenv("SYNTHETIC_BENCHMARK_PRIVACY_WORKERS", "3")
    with pytest.raises(SystemExit, match="SYNTHETIC_BENCHMARK_PRIVACY_WORKERS"):
        benchmark.validate_environment()


def test_synthetic_upstream_rejects_unexpected_host():
    with pytest.raises(RuntimeError, match="Unexpected synthetic upstream"):
        benchmark.upstream(httpx.Request("POST", "https://example.com/"))


def test_client_worker_rejects_non_loopback_and_excess_clients():
    with pytest.raises(ValueError, match="loopback"):
        benchmark.validate_client_settings({"base": "http://example.com:8000", "count": 1})
    with pytest.raises(ValueError, match="count"):
        benchmark.validate_client_settings({"base": "http://127.0.0.1:8000", "count": 51})


def test_gateway_bound_requires_complete_per_request_timing():
    event = {"request_id": "one", "latency_ms": 100, "benchmark_stub_delay_ms": 40,
             "benchmark_stub_chunks": 4}
    assert benchmark.gateway_bound([event], expected_count=1, expected_ids={"one"}, expected_chunks=4)["p95"] == 60
    assert benchmark.gateway_bound([event], expected_count=2, expected_ids={"one", "two"}, expected_chunks=4) is None
    assert benchmark.gateway_bound([event, event], expected_count=2, expected_ids={"one", "two"}, expected_chunks=4) is None
    assert benchmark.gateway_bound([event], expected_count=1, expected_ids={"one"}, expected_chunks=0) is None
    assert benchmark.gateway_bound([{**event, "benchmark_stub_delay_ms": 101}],
                                   expected_count=1, expected_ids={"one"}, expected_chunks=4) is None


@pytest.mark.asyncio
async def test_one_worker_override_is_limited_to_benchmark_lifespan(monkeypatch):
    original = object()

    @asynccontextmanager
    async def lifespan(app):
        app.state.privacy_pool = original
        yield

    publisher = SimpleNamespace(submit=lambda event: None)
    app = SimpleNamespace(router=SimpleNamespace(lifespan_context=lifespan),
                          state=SimpleNamespace(trace_publisher=publisher))
    monkeypatch.setattr(benchmark, "create_app", lambda **kwargs: app)
    configured = benchmark.benchmark_app(1)
    async with configured.router.lifespan_context(configured):
        pool = configured.state.privacy_pool
        assert pool is not original
        assert await pool.run(lambda: "scanned") == "scanned"
    with pytest.raises(RuntimeError, match="shutdown"):
        await pool.run(lambda: "too late")


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_separate_client_process_completes_loopback_streams():
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def stream():
        async def frames():
            yield 'data: {"choices":[{"delta":{"content":"synthetic"}}]}\n\n'
            yield 'data: [DONE]\n\n'
        return StreamingResponse(frames(), media_type="text/event-stream")

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="critical"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    raise RuntimeError("Synthetic test server failed to start")
                await asyncio.sleep(.01)
        base = f"http://127.0.0.1:{listener.getsockname()[1]}"
        results, resources = await benchmark.separate_request_group(base, "synthetic-key", 2)
        assert len(results) == 2
        assert all(result["status"] == 200 and result["done"] and result["content_characters"] == 9
                   and not result["content_matches_expected"] and result["ttft_ms"] is not None for result in results)
        assert resources["gateway_sampled_peak_working_set_mib"] > 0
        assert resources["client_sampled_peak_working_set_mib"] > 0
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)
        listener.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["anthropic", "groq"])
async def test_synthetic_upstream_produces_fixed_sse(provider, monkeypatch):
    async def no_wait(_):
        pass

    monkeypatch.setattr(benchmark.asyncio, "sleep", no_wait)
    frames = [json.loads(chunk.decode().removeprefix("data: ").strip())
              async for chunk in benchmark.SyntheticStream(provider)
              if chunk.decode().removeprefix("data: ").strip() != '[DONE]']
    if provider == "anthropic":
        pieces = [frame["delta"]["text"] for frame in frames if frame["type"] == "content_block_delta"]
        assert frames[-1]["type"] == "message_stop"
    else:
        pieces = [frame["choices"][0]["delta"]["content"] for frame in frames
                  if frame.get("choices") and frame["choices"][0].get("delta", {}).get("content")]
        assert frames[-2]["choices"][0]["finish_reason"] == "stop"
        assert frames[-1]["usage"]["total_tokens"] == 50
    assert pieces == [benchmark.PART] * 4


@pytest.mark.asyncio
async def test_stub_sleep_metric_is_per_request_and_capped(monkeypatch):
    async def delayed(_):
        pass

    clock = iter([0.0, .020, 1.0, 1.020, 2.0, 2.020, 3.0, 3.020])
    monkeypatch.setattr(benchmark.asyncio, "sleep", delayed)
    monkeypatch.setattr(benchmark, "time", SimpleNamespace(perf_counter=lambda: next(clock)))
    timing = {}
    token = upstream_timing.set(timing)
    stream = benchmark.SyntheticStream("anthropic")
    upstream_timing.reset(token)
    try:
        _ = [chunk async for chunk in stream]
    finally:
        assert upstream_timing.get() is None
    assert timing["benchmark_stub_delay_ms"] == pytest.approx(40)
    assert timing["benchmark_stub_chunks"] == 4
