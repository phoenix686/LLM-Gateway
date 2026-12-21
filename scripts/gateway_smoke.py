"""Local socket-level gateway smoke against approved real providers.

Requires an explicit RUN_REAL_PROVIDERS flag, isolated DB and Redis, and keys
in the process environment. The bound transport limits generation attempts and
counts prompt tokens before forwarding. Only synthetic requests are sent.
"""
import asyncio
import json
import os
import socket
import sys

import httpx
import uvicorn
from openai import AsyncOpenAI

from apps.gateway.main import create_app
from scripts import anthropic_smoke, gemini_smoke


async def smoke(provider, config):
    key = os.getenv(provider.upper() + "_API_KEY", "").strip()
    if not key:
        print(f"{provider}: missing key")
        return False
    transport = config.LimitedTransport(key)
    app = create_app(upstream_transport=transport, synthetic_models={provider:config.MODEL})
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, access_log=False, log_level="critical", lifespan="on"))
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    task = asyncio.create_task(server.serve(sockets=[listener]))
    usage = []

    async def generate(sdk, label, messages, stream=False, tools=False):
        opts = {"model":"auto","messages":messages,"max_tokens":config.MAX_OUTPUT}
        if tools:
            opts.update(tools=config.TOOLS, tool_choice="auto")
        if not stream:
            result=await sdk.chat.completions.create(**opts)
            choice=result.choices[0]
            usage.append(result.usage)
            print(f"{provider} {label}: {choice.finish_reason}, input={result.usage.prompt_tokens}, output={result.usage.completion_tokens}",flush=True)
            return choice.finish_reason, choice.message.model_dump(exclude_none=True)
        opts.update(stream=True,stream_options={"include_usage":True})
        stream_response=await sdk.chat.completions.create(**opts)
        ids=set()
        parts=[]
        calls={}
        finish=None
        reported=None
        async with stream_response:
            async for chunk in stream_response:
                ids.add(chunk.id)
                if chunk.usage:
                    reported=chunk.usage
                for choice in chunk.choices:
                    if choice.delta.content:
                        parts.append(choice.delta.content)
                    for call in choice.delta.tool_calls or []:
                        entry=calls.setdefault(call.index,{"type":"function","function":{"arguments":""}})
                        if call.id:
                            entry["id"]=call.id
                        if call.function.name:
                            entry["function"]["name"]=call.function.name
                        entry["function"]["arguments"]+=call.function.arguments or ""
                    if choice.finish_reason:
                        finish=choice.finish_reason
        assert len(ids)==1 and finish and reported
        usage.append(reported)
        message={"role":"assistant","content":"".join(parts) or None}
        if calls:
            message["tool_calls"]=list(calls.values())
        print(f"{provider} {label}: {finish}, input={reported.prompt_tokens}, output={reported.completion_tokens}",flush=True)
        return finish,message

    def tool_result(messages, response):
        finish,message=response
        calls=message["tool_calls"]
        assert finish=="tool_calls" and len(calls)==1
        call=calls[0]
        assert call["function"]["name"]=="lookup"
        assert json.loads(call["function"]["arguments"])=={"id":1}
        return [*messages,message,{"role":"tool","tool_call_id":call["id"],"content":"The synthetic record is blue."}]

    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    raise RuntimeError("Server startup failed")
                await asyncio.sleep(0.05)
        async with httpx.AsyncClient(base_url=base, timeout=60) as http:
            assert (await http.get("/api/eval/providers")).json()=={"providers":[provider]}
            issued=await http.post("/api/eval/team",json={})
            issued.raise_for_status()
            team_key=issued.json()["api_key"]
        async with AsyncOpenAI(base_url=base+"/v1",api_key=team_key,max_retries=0,timeout=60) as sdk:
            text_messages=[{"role":"user","content":"Reply with the word hello."}]
            tool_messages=[{"role":"user","content":"You must call lookup exactly once with id 1, then answer using the tool result."}]
            for stream in (False,True):
                label="stream" if stream else "nonstream"
                _,message=await generate(sdk,label+" text",text_messages,stream)
                assert message["content"]
                tool=await generate(sdk,label+" tool",tool_messages,stream,True)
                _,message=await generate(sdk,label+" tool result",tool_result(tool_messages,tool),stream,True)
                assert message["content"]
        return True
    except Exception as exc:
        print(f"{provider}: smoke stopped ({type(exc).__name__})",flush=True)
        return False
    finally:
        server.should_exit=True
        try:
            await asyncio.wait_for(task,10)
        except TimeoutError:
            task.cancel()
        listener.close()
        prompt=sum(u.prompt_tokens for u in usage)
        completion=sum(u.completion_tokens for u in usage)
        print(f"{provider}: generation attempts={transport.calls}, counted input={transport.counted_input}, reported input={prompt}, output={completion}",flush=True)


async def main():
    if os.getenv("RUN_REAL_PROVIDERS")!="1":
        print("Real provider smoke disabled")
        return 2
    os.environ["ENABLE_EVAL_HOOKS"]="true"
    success=True
    for provider,config in (("anthropic",anthropic_smoke),("gemini",gemini_smoke)):
        success=await smoke(provider,config) and success
    return 0 if success else 1


if __name__=="__main__":
    sys.exit(asyncio.run(main()))
