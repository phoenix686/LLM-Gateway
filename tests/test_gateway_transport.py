import asyncio
import json
import os
import socket

import httpx
import pytest
import uvicorn

from apps.gateway.main import create_app

pytestmark = pytest.mark.asyncio


def frame(event):
    return ("data: "+json.dumps(event)+"\n\n").encode()


class WaitingStream(httpx.AsyncByteStream):
    def __init__(self):
        self.closed=asyncio.Event()

    async def __aiter__(self):
        yield frame({"type":"message_start","message":{"model":"test-anthropic","usage":{"input_tokens":3}}})
        yield frame({"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"first " + "x"*1100}})
        await asyncio.Event().wait()

    async def aclose(self):
        self.closed.set()


async def test_socket_stream_incremental_and_disconnect(monkeypatch):
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("local infrastructure required")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS","true")
    upstream=WaitingStream()
    def handler(request):
        return httpx.Response(200,stream=upstream,headers={"content-type":"text/event-stream"})
    app=create_app(upstream_transport=httpx.MockTransport(handler),synthetic_models={"anthropic":"test-anthropic"})
    listener=socket.socket()
    listener.bind(("127.0.0.1",0))
    base=f"http://127.0.0.1:{listener.getsockname()[1]}"
    server=uvicorn.Server(uvicorn.Config(app,access_log=False,log_level="critical"))
    task=asyncio.create_task(server.serve(sockets=[listener]))
    try:
        # The real local NLP model is warmed during the first application startup.
        async with asyncio.timeout(30):
            while not server.started:
                if task.done():
                    raise RuntimeError("local socket startup failed")
                await asyncio.sleep(.01)
        async with httpx.AsyncClient(base_url=base,timeout=4) as client:
            key=(await client.post("/api/eval/team")).json()["api_key"]
            async with client.stream("POST","/v1/chat/completions",headers={"Authorization":"Bearer "+key},
                                     json={"model":"auto","messages":[{"role":"user","content":"synthetic"}],"stream":True}) as response:
                assert response.status_code==200
                assert response.headers["content-type"].startswith("text/event-stream")
                async with asyncio.timeout(3):
                    async for line in response.aiter_lines():
                        if line.startswith("data:") and "first" in line:
                            break
                    else:
                        pytest.fail("first content never reached client")
            await asyncio.wait_for(upstream.closed.wait(),3)
            from apps.gateway.keys import key_digest
            from sqlalchemy import text
            async with asyncio.timeout(3):
                while True:
                    async with app.state.engine.connect() as connection:
                        status=(await connection.execute(text("""
                            SELECT a.status FROM usage_attempts a JOIN team_keys k ON k.team_id=a.team_id
                            WHERE k.digest=:digest ORDER BY a.created_at DESC LIMIT 1
                        """), {"digest":key_digest(key)})).scalar_one_or_none()
                    if status=="UNKNOWN":
                        break
                    await asyncio.sleep(.05)
            team_keys=await app.state.redis.keys(app.state.namespace+":team:*")
            provider_keys=await app.state.redis.keys(app.state.namespace+":provider:*")
            assert all(count==0 for count in await asyncio.gather(
                *(app.state.redis.zcard(item) for item in [*team_keys,*provider_keys])))
    finally:
        server.should_exit=True
        await asyncio.wait_for(task,10)
        listener.close()


async def test_provider_error_and_oversized_body(monkeypatch):
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("local infrastructure required")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS","true")
    calls=[]
    def handler(request):
        calls.append(request)
        return httpx.Response(500,json={"error":"private-synthetic-upstream"})
    app=create_app(upstream_transport=httpx.MockTransport(handler),synthetic_models={"anthropic":"test-anthropic"})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=(await client.post("/api/eval/team")).json()["api_key"]
            auth={"Authorization":"Bearer "+key}
            request={"model":"auto","messages":[{"role":"user","content":"synthetic"}]}
            response=await client.post("/v1/chat/completions",headers=auth,json={**request,"messages":[{"role":"user","content":"x"*270000}]})
            assert response.status_code==413
            assert not calls
            response=await client.post("/v1/chat/completions",headers=auth,json=request)
            assert response.status_code==503
            assert "private-synthetic-upstream" not in response.text
            response=await client.post("/v1/chat/completions",headers=auth,json={**request,"stream":True})
            assert response.status_code==503
            assert "private-synthetic-upstream" not in response.text
            assert len(calls)==3  # Two attempts, then breaker opens on the third failure.

@pytest.mark.parametrize("initial_content",[False,True])
async def test_malformed_stream_commits_only_after_content(monkeypatch,initial_content):
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("local infrastructure required")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS","true")
    data=frame({"type":"message_start","message":{"model":"test-anthropic","usage":{"input_tokens":3}}})
    if initial_content:
        data+=frame({"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"first " + "x"*1100}})
    data+=b"data: malformed-private-synthetic\n\n"
    app=create_app(upstream_transport=httpx.MockTransport(lambda request:httpx.Response(200,content=data)),synthetic_models={"anthropic":"test-anthropic"})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=(await client.post("/api/eval/team")).json()["api_key"]
            response=await client.post("/v1/chat/completions",headers={"Authorization":"Bearer "+key},json={"model":"auto","messages":[{"role":"user","content":"synthetic"}],"stream":True})
            assert "malformed-private-synthetic" not in response.text
            assert "[DONE]" not in response.text
            if initial_content:
                assert response.status_code==200 and "first" in response.text
                assert "provider_unavailable" in response.text
            else:
                assert response.status_code==503


async def test_timeout_is_safe_and_bounded(monkeypatch):
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("local infrastructure required")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS","true")
    def handler(request):
        raise httpx.ReadTimeout("private-synthetic-timeout",request=request)
    app=create_app(upstream_transport=httpx.MockTransport(handler),synthetic_models={"anthropic":"test-anthropic"})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=(await client.post("/api/eval/team")).json()["api_key"]
            for stream in (False,True):
                response=await client.post("/v1/chat/completions",headers={"Authorization":"Bearer "+key},json={"model":"auto","messages":[{"role":"user","content":"synthetic"}],"stream":stream})
                assert response.status_code==504
                assert response.json()["error"]["code"]=="deadline_exceeded"
                assert "private-synthetic-timeout" not in response.text

async def test_malformed_tool_schema_and_catalog_capability(monkeypatch):
    if not os.getenv("RUN_LOCAL_INFRA_TESTS"):
        pytest.skip("local infrastructure required")
    from sqlalchemy import text
    monkeypatch.setenv("ENABLE_EVAL_HOOKS","true")
    def unexpected(request):
        pytest.fail("invalid request must not call provider")
    app=create_app(upstream_transport=httpx.MockTransport(unexpected),synthetic_models={"anthropic":"test-anthropic"})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            key=(await client.post("/api/eval/team")).json()["api_key"]
            headers={"Authorization":"Bearer "+key}
            body={"model":"auto","messages":[{"role":"user","content":"synthetic"}],"tools":[{"type":"function","function":{"name":"lookup","parameters":{"type":"object","properties":{"id":{"type":"bogus"}}}}}]}
            response=await client.post("/v1/chat/completions",headers=headers,json=body)
            assert response.status_code==400
            body["tools"][0]["function"]["parameters"]={"type":"object"}
            async with app.state.engine.begin() as conn:
                await conn.execute(text("UPDATE models SET capabilities=CAST(:caps AS JSON) WHERE id=:model"),{"caps":json.dumps({"chat":True,"tools":False}),"model":"test-anthropic"})
            try:
                response=await client.post("/v1/chat/completions",headers=headers,json=body)
                assert response.status_code==400
                assert response.json()["error"]["code"]=="unsupported_parameter"
            finally:
                async with app.state.engine.begin() as conn:
                    await conn.execute(text("UPDATE models SET capabilities=CAST(:caps AS JSON) WHERE id=:model"),{"caps":json.dumps({"chat":True,"tools":True}),"model":"test-anthropic"})
