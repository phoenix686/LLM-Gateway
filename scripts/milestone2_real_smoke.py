"""Prepared paid Milestone 2 smoke. Run only with specific owner approval.

An isolated, migrated database must already have explicitly versioned real
model prices and FX configured. Up to three generation attempts per provider
are sent to real providers, each preceded by a countTokens check and limited
to 1024 input and 128 output tokens. All prompts are synthetic.
"""
import asyncio
import json
import os
import socket
import sys
from uuid import UUID

import httpx
import uvicorn
from sqlalchemy import text

from apps.gateway.main import create_app
from scripts import anthropic_smoke, gemini_smoke


class BoundedProviders(httpx.AsyncBaseTransport):
    def __init__(self, anthropic_key, gemini_key):
        self.anthropic=anthropic_smoke.LimitedTransport(anthropic_key)
        self.gemini=gemini_smoke.LimitedTransport(gemini_key)

    async def handle_async_request(self, request):
        if request.url.host == "api.anthropic.com":
            provider=self.anthropic
        elif request.url.host == "generativelanguage.googleapis.com":
            provider=self.gemini
        else:
            raise ValueError("Unexpected provider destination")
        if provider.calls >= 3:
            raise ValueError("Approved provider attempt limit exceeded")
        return await provider.handle_async_request(request)

    async def aclose(self):
        await self.anthropic.aclose()
        await self.gemini.aclose()


async def run():
    if os.getenv("RUN_REAL_PROVIDERS") != "1":
        print("Paid test disabled")
        return 2
    keys=[os.getenv(name, "").strip() for name in ("ANTHROPIC_API_KEY","GEMINI_API_KEY")]
    if not all(keys):
        print("Provider credential unavailable")
        return 2
    if not os.getenv("DATABASE_URL") or not os.getenv("REDIS_URL"):
        print("Isolated database and Redis configuration required")
        return 2
    os.environ["ENABLE_EVAL_HOOKS"]="true"
    os.environ["GLOBAL_BUDGET_INR"]="1"
    os.environ["GLOBAL_TOKEN_BUDGET"]="100000"
    transport=BoundedProviders(*keys)
    app=create_app(upstream_transport=transport,synthetic_models={
        "anthropic":anthropic_smoke.MODEL,"gemini":gemini_smoke.MODEL})
    listener=socket.socket()
    listener.bind(("127.0.0.1",0))
    base=f"http://127.0.0.1:{listener.getsockname()[1]}"
    server=uvicorn.Server(uvicorn.Config(app,access_log=False,log_level="critical",lifespan="on"))
    task=asyncio.create_task(server.serve(sockets=[listener]))
    usage=[]
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    raise RuntimeError("Local server startup failed")
                await asyncio.sleep(.05)
        async with httpx.AsyncClient(base_url=base,timeout=60) as client:
            created=await client.post("/api/eval/team",json={"rpm":60,"budget_inr":"1"})
            created.raise_for_status()
            key=created.json()["api_key"]
            headers={"Authorization":"Bearer "+key}
            prompt=[{"role":"user","content":"Reply with the word hello."}]
            cases=[
                ("anthropic explicit",anthropic_smoke.MODEL,None,False,"anthropic"),
                ("gemini explicit",gemini_smoke.MODEL,None,False,"gemini"),
                ("anthropic chaos",anthropic_smoke.MODEL,"anthropic",False,"gemini"),
                ("gemini chaos",gemini_smoke.MODEL,"gemini",False,"anthropic"),
                ("anthropic chaos stream",anthropic_smoke.MODEL,"anthropic",True,"gemini"),
                ("gemini chaos stream",gemini_smoke.MODEL,"gemini",True,"anthropic"),
            ]
            for label,model,failed,stream,expected in cases:
                models = set()
                request_headers=dict(headers)
                if failed:
                    request_headers["X-Tomato-Chaos"]="fail-provider="+failed
                body={"model":model,"messages":prompt,"max_tokens":128,"stream":stream}
                if stream:
                    body["stream_options"]={"include_usage":True}
                    async with client.stream("POST","/v1/chat/completions",headers=request_headers,json=body) as response:
                        response.raise_for_status()
                        request_id = UUID(response.headers['x-request-id'])
                        assert response.headers["x-tomato-provider"]==expected
                        got_content=got_done=False
                        async for line in response.aiter_lines():
                            if not line.startswith("data: "):
                                continue
                            data=line[6:]
                            if data=="[DONE]":
                                got_done=True
                                continue
                            chunk=json.loads(data)
                            if chunk.get("error"):
                                raise ValueError("Gateway stream error")
                            if chunk.get("usage"):
                                usage.append((expected,chunk["usage"]))
                            if chunk.get("model"):
                                models.add(chunk["model"])
                            for choice in chunk.get("choices",[]):
                                got_content |= bool(choice.get("delta",{}).get("content"))
                        assert got_content and got_done
                else:
                    response=await client.post("/v1/chat/completions",headers=request_headers,json=body)
                    response.raise_for_status()
                    request_id = UUID(response.headers['x-request-id'])
                    assert response.headers["x-tomato-provider"]==expected
                    data=response.json()
                    assert data["choices"][0]["message"]["content"]
                    models.add(data["model"])
                    usage.append((expected,data["usage"]))
                assert len(models) == 1
                async with app.state.engine.connect() as connection:
                    attempts = (await connection.execute(text("""
                        SELECT a.status,a.actual_model,a.actual_tokens,l.charge_inr
                        FROM usage_attempts a LEFT JOIN usage_ledger l ON l.attempt_id=a.id
                        WHERE a.request_id=:request_id ORDER BY a.ordinal
                    """), {"request_id":request_id})).mappings().all()
                assert len(attempts) == 1 and attempts[0]["status"] == "SETTLED"
                assert attempts[0]["actual_model"] in models and attempts[0]["charge_inr"] is not None
                print(f"{label}: passed; actual model={attempts[0]['actual_model']}; "
                      f"settled tokens={attempts[0]['actual_tokens']}; INR={attempts[0]['charge_inr']}",flush=True)
        return 0
    except Exception as exc:
        print("Gateway smoke stopped: "+type(exc).__name__,flush=True)
        return 1
    finally:
        server.should_exit=True
        try:
            await asyncio.wait_for(task,10)
        except TimeoutError:
            task.cancel()
        listener.close()
        for provider,limited in (("anthropic",transport.anthropic),("gemini",transport.gemini)):
            inputs=sum(item["prompt_tokens"] for name,item in usage if name==provider)
            outputs=sum(item["completion_tokens"] for name,item in usage if name==provider)
            print(f"{provider}: generation attempts={limited.calls}, counted input={limited.counted_input}, "
                  f"reported input={inputs}, reported output={outputs}",flush=True)


if __name__=="__main__":
    sys.exit(asyncio.run(run()))
