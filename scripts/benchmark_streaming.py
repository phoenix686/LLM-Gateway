"""Disposable, synthetic-only socket benchmark. Never use against a production database."""
import asyncio
import ctypes
import json
import math
import os
import platform
import socket
import sys
import time
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import uvicorn
from sqlalchemy import text

from apps.gateway.keys import key_digest
from apps.gateway.main import create_app
from packages.common.cpu_pool import BoundedCpuPool
from packages.common.timing import upstream_timing


QUESTION = "What is the refund policy?"
PART = "Synthetic refund policy details. " * 9


def validate_environment():
    if os.environ.get("SYNTHETIC_BENCHMARK_CONFIRM") != "disposable-only":
        raise SystemExit("Set SYNTHETIC_BENCHMARK_CONFIRM=disposable-only for disposable infrastructure only.")
    for variable in ("DATABASE_URL", "REDIS_URL"):
        if urlparse(os.environ.get(variable, "")).hostname not in ("127.0.0.1", "localhost", "::1"):
            raise SystemExit(f"{variable} must point to disposable loopback infrastructure.")
    if not os.environ.get("SYNTHETIC_BENCHMARK_OUTPUT"):
        raise SystemExit("Set SYNTHETIC_BENCHMARK_OUTPUT to a JSON output path.")
    if os.environ.get("SYNTHETIC_BENCHMARK_PRIVACY_WORKERS", "2") not in ("1", "2"):
        raise SystemExit("SYNTHETIC_BENCHMARK_PRIVACY_WORKERS must be 1 or 2.")


def frame(obj):
    return ("data: " + json.dumps(obj) + "\n\n").encode()


class SyntheticStream(httpx.AsyncByteStream):
    def __init__(self, provider):
        self.provider = provider
        self.timing = upstream_timing.get()

    async def __aiter__(self):
        if self.provider == "anthropic":
            yield frame({"type": "message_start", "message": {"model": "test-anthropic", "usage": {"input_tokens": 10}}})
        for _ in range(4):
            started = time.perf_counter()
            await asyncio.sleep(.01)
            if self.timing is not None:
                # Do not subtract event-loop scheduling delay beyond the intentional 10 ms.
                self.timing["benchmark_stub_chunks"] = self.timing.get("benchmark_stub_chunks", 0) + 1
                self.timing["benchmark_stub_delay_ms"] = self.timing.get("benchmark_stub_delay_ms", 0) + min(
                    10.0, max(0.0, (time.perf_counter() - started) * 1000))
            if self.provider == "anthropic":
                yield frame({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": PART}})
            else:
                yield frame({"id":"chatcmpl_benchmark","model":"test-groq","choices":[
                    {"index":0,"delta":{"content":PART},"finish_reason":None}]})
        if self.provider == "anthropic":
            yield frame({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 40}})
            yield frame({"type": "message_stop"})
        else:
            yield frame({"id":"chatcmpl_benchmark","model":"test-groq","choices":[
                {"index":0,"delta":{},"finish_reason":"stop"}]})
            yield frame({"id":"chatcmpl_benchmark","model":"test-groq","choices":[],
                         "usage":{"prompt_tokens":10,"completion_tokens":40,"total_tokens":50}})
            yield b"data: [DONE]\n\n"


def upstream(request):
    host = request.url.host
    if host not in ("api.anthropic.com", "api.groq.com"):
        raise RuntimeError("Unexpected synthetic upstream")
    provider = "anthropic" if host == "api.anthropic.com" else "groq"
    return httpx.Response(200, stream=SyntheticStream(provider), headers={"content-type": "text/event-stream"})


def quantiles(values):
    values = sorted(values)
    if not values:
        return None
    return {"count": len(values), "p50": round(values[math.ceil(.5 * len(values)) - 1], 2),
            "p95": round(values[math.ceil(.95 * len(values)) - 1], 2)}


def gateway_bound(traces, *, expected_count, expected_ids, expected_chunks):
    trace_ids = [event.get("request_id") for event in traces]
    if (len(expected_ids) != expected_count or len(trace_ids) != expected_count
            or set(trace_ids) != expected_ids):
        return None
    values = []
    for event in traces:
        delay = event["benchmark_stub_delay_ms"]
        if event["benchmark_stub_chunks"] != expected_chunks or not 0 <= delay <= event["latency_ms"]:
            return None
        values.append(event["latency_ms"] - delay)
    return quantiles(values) if len(values) == expected_count else None


def working_set():
    if sys.platform.startswith("linux"):
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
        raise RuntimeError("Linux process working set is unavailable")
    if sys.platform != "win32":
        raise RuntimeError("Process working-set sampling is supported on Windows and Linux")
    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    ctypes.windll.kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    ctypes.windll.psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    handle = ctypes.windll.kernel32.GetCurrentProcess()
    if not ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
        raise OSError("GetProcessMemoryInfo failed")
    return counters.WorkingSetSize / (1024 * 1024)


async def one(client, key, gate, chaos):
    await gate.wait()
    started = time.perf_counter()
    result = {"status": None, "done": False, "ttft_ms": None, "content_characters": 0}
    content_parts = []
    headers = {"Authorization": "Bearer " + key}
    if chaos:
        headers["X-Tomato-Chaos"] = "fail-provider=anthropic"
    try:
        async with client.stream("POST", "/v1/chat/completions", headers=headers,
                                 json={"model": "auto", "messages": [{"role": "user", "content": QUESTION}],
                                       "temperature": 0, "max_tokens": 128, "stream": True}) as response:
            result.update(status=response.status_code, request_id=response.headers.get("x-request-id"),
                          cache=response.headers.get("x-tomato-cache"),
                          provider=response.headers.get("x-tomato-provider"))
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    result["done"] = True
                    continue
                try:
                    event = json.loads(data)
                    choices = event.get("choices") or []
                    content = choices[0].get("delta", {}).get("content") if choices else None
                    if content:
                        result["content_characters"] += len(content)
                        content_parts.append(content)
                        if result["ttft_ms"] is None:
                            result["ttft_ms"] = (time.perf_counter() - started) * 1000
                except (ValueError, AttributeError, TypeError):
                    result["malformed"] = True
    except httpx.HTTPError as error:
        result["error"] = type(error).__name__
        result["error_detail"] = str(error)
    result["content_matches_expected"] = "".join(content_parts) == PART * 4
    result["e2e_ms"] = (time.perf_counter() - started) * 1000
    return result


async def request_group(client, key, count, chaos=False):
    gate = asyncio.Event()
    tasks = [asyncio.create_task(one(client, key, gate, chaos)) for _ in range(count)]
    await asyncio.sleep(0)
    cpu_before = os.times()
    started = time.perf_counter()
    memory = [working_set()]
    gate.set()
    while not all(task.done() for task in tasks):
        await asyncio.sleep(.1)
        memory.append(working_set())
    results = await asyncio.gather(*tasks)
    elapsed = time.perf_counter() - started
    cpu_after = os.times()
    cpu_seconds = cpu_after.user + cpu_after.system - cpu_before.user - cpu_before.system
    return results, {"wall_seconds": round(elapsed, 2), "requests_per_second": round(count / elapsed, 2),
                     "process_avg_cores": round(cpu_seconds / elapsed, 2), "sampled_peak_working_set_mib": round(max(memory), 1)}


def validate_client_settings(settings):
    parsed = urlparse(settings["base"])
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port:
        raise ValueError("Client worker only accepts a loopback HTTP gateway")
    if not isinstance(settings["count"], int) or not 1 <= settings["count"] <= 50:
        raise ValueError("Invalid client count")


async def client_worker():
    settings = json.loads(sys.stdin.readline())
    validate_client_settings(settings)
    async with httpx.AsyncClient(base_url=settings["base"], timeout=60, trust_env=False,
                                 limits=httpx.Limits(max_connections=70)) as client:
        print("ready", flush=True)
        if sys.stdin.readline().strip() != "start":
            raise RuntimeError("Client worker was not started")
        results, resources = await request_group(client, settings["key"], settings["count"], settings["chaos"])
    print(json.dumps({"results": results, "resources": resources}), flush=True)


async def separate_request_group(base, key, count, chaos=False):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "scripts.benchmark_streaming", "--client-worker",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stderr_task = asyncio.create_task(process.stderr.read())
    try:
        settings = {"base": base, "key": key, "count": count, "chaos": chaos}
        process.stdin.write((json.dumps(settings) + "\n").encode())
        await process.stdin.drain()
        if (await asyncio.wait_for(process.stdout.readline(), 60)).strip() != b"ready":
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise RuntimeError("Synthetic client worker failed to initialize: " +
                               (await stderr_task).decode(errors="replace"))
        cpu_before = os.times()
        started = time.perf_counter()
        memory = [working_set()]
        process.stdin.write(b"start\n")
        await process.stdin.drain()
        output_task = asyncio.create_task(process.stdout.readline())
        async with asyncio.timeout(90):
            while not output_task.done():
                await asyncio.wait({output_task}, timeout=.1)
                memory.append(working_set())
            output = await output_task
            await process.wait()
        if process.returncode:
            raise RuntimeError("Synthetic client worker failed: " + (await stderr_task).decode(errors="replace"))
        elapsed = time.perf_counter() - started
        cpu_after = os.times()
        cpu_seconds = cpu_after.user + cpu_after.system - cpu_before.user - cpu_before.system
        report = json.loads(output)
        client_resources = report["resources"]
        return report["results"], {
            "wall_seconds": client_resources["wall_seconds"],
            "requests_per_second": client_resources["requests_per_second"],
            "client_process_avg_cores": client_resources["process_avg_cores"],
            "client_sampled_peak_working_set_mib": client_resources["sampled_peak_working_set_mib"],
            "gateway_process_avg_cores": round(cpu_seconds / elapsed, 2),
            "gateway_sampled_peak_working_set_mib": round(max(memory), 1),
        }
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await stderr_task


def benchmark_app(privacy_workers):
    app = create_app(upstream_transport=httpx.MockTransport(upstream),
                     synthetic_models={"anthropic": "test-anthropic", "groq": "test-groq"})
    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(instance):
        async with original_lifespan(instance):
            original_submit = instance.state.trace_publisher.submit

            def submit(event):
                timing = upstream_timing.get()
                event["benchmark_stub_delay_ms"] = timing.get("benchmark_stub_delay_ms", 0.0) if timing else 0.0
                event["benchmark_stub_chunks"] = timing.get("benchmark_stub_chunks", 0) if timing else 0
                original_submit(event)

            instance.state.trace_publisher.submit = submit
            if privacy_workers == 1:
                pool = BoundedCpuPool(1)
                instance.state.privacy_pool = pool
                try:
                    yield
                finally:
                    await pool.aclose()
            else:
                yield

    app.router.lifespan_context = lifespan
    return app


async def run():
    validate_environment()
    os.environ.update(ENABLE_EVAL_HOOKS="true", TEAM_MAX_INFLIGHT="64",
                      PROVIDER_MAX_INFLIGHT="64", GATEWAY_MAX_INFLIGHT="100")
    output = Path(os.environ["SYNTHETIC_BENCHMARK_OUTPUT"])
    privacy_workers = int(os.environ.get("SYNTHETIC_BENCHMARK_PRIVACY_WORKERS", "2"))
    app = benchmark_app(privacy_workers)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    report = {"environment": {"os": platform.platform(), "python": platform.python_version(),
                              "logical_cpus": os.cpu_count(), "clients": 50, "runs_per_scenario": 3,
                              "upstream": "in-process synthetic MockTransport; 4 delayed SSE chunks, 10 ms each",
                              "gateway_bound": "per-request middleware time minus only observed intentional stub sleeps, capped at 10 ms each; includes stub processing and downstream backpressure, excludes ingress before middleware",
                              "output_characters": 4 * len(PART),
                              "privacy_workers": privacy_workers,
                              "load_generator": "separate process on the same host; loopback TCP clients",
                              "resource_scope": "gateway and generator processes measured separately; excludes PostgreSQL and Redis"},
              "runs": []}
    try:
        async with asyncio.timeout(90):
            while not server.started:
                if task.done():
                    raise RuntimeError("Gateway failed to start")
                await asyncio.sleep(.05)
        if app.state.privacy is None or app.state.embedder is None:
            raise RuntimeError("Real local privacy scanner and embedding model must both load")
        async with httpx.AsyncClient(base_url=base, timeout=60, limits=httpx.Limits(max_connections=70)) as client:
            response = await client.post("/api/eval/team", json={"rpm": 5000, "budget_inr": 1000})
            response.raise_for_status()
            key = response.json()["api_key"]
            async with app.state.engine.begin() as conn:
                await conn.execute(text("""
                    INSERT INTO policies(id,team_id,version,primary_model_id,strategy,allowed_models,
                                         fallback_enabled,cache_enabled,cache_threshold,cache_ttl_seconds)
                    SELECT :id,p.team_id,2,p.primary_model_id,p.strategy,p.allowed_models,
                           true,true,0.950,3600
                    FROM policies p JOIN team_keys k ON k.team_id=p.team_id
                    WHERE k.digest=:digest AND p.version=1
                """), {"id": uuid4(), "digest": key_digest(key)})
            warm, _ = await request_group(client, key, 1)
            if warm[0]["status"] != 200 or not warm[0]["done"]:
                raise RuntimeError(f"Synthetic warmup failed: {warm[0]}")
            print("Warmup completed", flush=True)
            for scenario in ("miss", "hit", "fallback"):
                for number in range(1, 4):
                    if scenario == "miss":
                        async with app.state.engine.begin() as conn:
                            await conn.execute(text("""
                                DELETE FROM semantic_cache WHERE team_id =
                                    (SELECT team_id FROM team_keys WHERE digest=:digest)
                            """), {"digest": key_digest(key)})
                    if scenario == "hit":
                        prime, _ = await request_group(client, key, 1)
                        if prime[0]["status"] != 200 or not prime[0]["done"]:
                            raise RuntimeError(f"Cache prime failed: {prime[0]}")
                    results, resources = await separate_request_group(base, key, 50, chaos=scenario == "fallback")
                    await asyncio.wait_for(app.state.trace_publisher.queue.join(), 20)
                    ids = {item["request_id"] for item in results if item.get("request_id")}
                    entries = await app.state.redis.xrange(app.state.trace_publisher.stream)
                    traces = [json.loads(data[b"event"]) for _, data in entries]
                    traces = [event for event in traces if event.get("request_id") in ids]
                    expected_chunks = 0 if scenario == "hit" else 4
                    stage = {}
                    for event in traces:
                        for span in event.get("spans", []):
                            stage.setdefault(span["stage"], []).append(span["duration_ms"])
                    run_record = {"scenario": scenario, "run": number, **resources,
                                  "http_statuses": dict(Counter(str(item["status"]) for item in results)),
                                  "client_errors": dict(Counter(item.get("error", "none") for item in results)),
                                  "incomplete_streams": sum(not item["done"] for item in results),
                                  "unexpected_output_sizes": sum(item["done"] and item["content_characters"] != 4 * len(PART)
                                                                 for item in results),
                                  "unexpected_output_content": sum(item["done"] and not item["content_matches_expected"]
                                                                   for item in results),
                                  "response_cache": dict(Counter(str(item.get("cache")) for item in results)),
                                  "response_providers": dict(Counter(str(item.get("provider")) for item in results)),
                                  "e2e_ms": quantiles([item["e2e_ms"] for item in results]),
                                  "ttft_ms": quantiles([item["ttft_ms"] for item in results if item["ttft_ms"] is not None]),
                                  "trace_count": len(traces),
                                  "gateway_plus_stub_upper_bound_ms": gateway_bound(
                                      traces, expected_count=50, expected_ids=ids, expected_chunks=expected_chunks),
                                  "invalid_stub_timing_count": sum(
                                      not 0 <= event["benchmark_stub_delay_ms"] <= event["latency_ms"]
                                      for event in traces),
                                  "incomplete_stub_timing_count": sum(
                                      event["benchmark_stub_chunks"] != expected_chunks
                                      for event in traces),
                                  "residual_ms": quantiles([event["residual_elapsed_ms"] for event in traces]),
                                  "stages_ms": {name: quantiles(values) for name, values in stage.items()},
                                  "results": results, "traces": traces}
                    report["runs"].append(run_record)
                    output.write_text(json.dumps(report, indent=2), encoding="utf-8")
                    print(f"{scenario} {number}: status={run_record['http_statuses']} incomplete={run_record['incomplete_streams']} cache={run_record['response_cache']} residual={run_record['residual_ms']}", flush=True)
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 30)
        listener.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["--client-worker"]:
        asyncio.run(client_worker())
    elif not sys.argv[1:]:
        asyncio.run(run())
    else:
        raise SystemExit("Unknown benchmark arguments")
