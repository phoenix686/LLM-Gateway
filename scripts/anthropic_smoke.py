"""Run only after approval, with synthetic prompts and a configured key.

Six generation requests at most. Count tokens before each generation.
No provider response bodies, prompts, credentials, or headers are printed.
"""
import asyncio
import json
import os
import sys

import httpx

from apps.gateway.providers import AnthropicProvider

MODEL = "claude-haiku-5-5"
MAX_INPUT = 1024
MAX_OUTPUT = 128
TOOLS = [{"type": "function", "function": {
    "name": "lookup", "description": "Look up a synthetic record",
    "parameters": {"type": "object", "properties": {"id": {"type": "integer"}},
                   "required": ["id"]},
}}]


class LimitedTransport(httpx.AsyncBaseTransport):
    def __init__(self, key):
        self.network = httpx.AsyncHTTPTransport(retries=0)
        self.key = key
        self.calls = 0
        self.counted_input = 0

    async def handle_async_request(self, request):
        if request.method != "POST" or str(request.url) != "https://api.anthropic.com/v1/messages":
            raise ValueError("Unexpected destination")
        data = json.loads(await request.aread())
        if self.calls >= 6 or data.get("model") != MODEL or data.get("max_tokens") != MAX_OUTPUT:
            raise ValueError("Approved limits exceeded")
        count_payload = {k: v for k, v in data.items() if k not in ("max_tokens", "stream", "thinking")}
        # Token counting permits the model, messages, system, tools and tool choice.
        async with httpx.AsyncClient(timeout=20, transport=httpx.AsyncHTTPTransport(retries=0)) as counter:
            result = await counter.post(
                "https://api.anthropic.com/v1/messages/count_tokens",
                headers={"x-api-key": self.key, "anthropic-version": "2023-06-01"},
                json=count_payload,
            )
            if result.status_code != 200:
                print(f"Token counting failed (HTTP {result.status_code}); generation stopped")
                raise ValueError("Token count failed")
            tokens = result.json()["input_tokens"]
        if tokens > MAX_INPUT:
            raise ValueError("Approved input token limit exceeded")
        self.counted_input += tokens
        self.calls += 1
        request.headers["x-api-key"] = self.key
        response = await self.network.handle_async_request(request)
        if response.status_code >= 400:
            print(f"Generation {self.calls} failed (HTTP {response.status_code})")
        return response

    async def aclose(self):
        await self.network.aclose()


async def run():
    key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not key:
        print("Missing ANTHROPIC_API_KEY; no provider requests made")
        return 2
    if os.getenv("RUN_REAL_PROVIDERS") != "1":
        print("Real provider test disabled; no provider requests made")
        return 2
    transport = LimitedTransport(key)
    usage = []

    async def complete(adapter, name, messages, **options):
        result = await adapter.complete({"messages": messages, "max_tokens": MAX_OUTPUT, **options})
        choice = result["choices"][0]
        usage.append(result["usage"])
        print(f"{name}: {choice['finish_reason']}, usage={result['usage']}")
        return choice

    async def stream(adapter, name, messages, **options):
        text = []
        calls = {}
        finish = None
        final_usage = None
        async for delta, reason, current_usage in adapter.stream(
            {"messages": messages, "max_tokens": MAX_OUTPUT, **options}
        ):
            if delta.get("content"):
                text.append(delta["content"])
            for call in delta.get("tool_calls", []):
                entry = calls.setdefault(call["index"], {"type": "function", "function": {"arguments": ""}})
                if "id" in call:
                    entry["id"] = call["id"]
                function = call["function"]
                if "name" in function:
                    entry["function"]["name"] = function["name"]
                entry["function"]["arguments"] += function.get("arguments", "")
            if reason:
                finish = reason
                final_usage = current_usage
        if not finish or final_usage is None:
            raise ValueError("Missing stream finish or usage")
        usage.append(final_usage)
        print(f"{name}: {finish}, usage={final_usage}")
        return {"finish_reason": finish, "message": {"role": "assistant", "content": "".join(text) or None, "tool_calls": list(calls.values())}}

    def followup(choice):
        if choice["finish_reason"] != "tool_calls":
            raise ValueError("Expected tool call")
        calls = choice["message"]["tool_calls"]
        if len(calls) != 1 or calls[0]["function"]["name"] != "lookup":
            raise ValueError("Unexpected tool call")
        if json.loads(calls[0]["function"]["arguments"]) != {"id": 1}:
            raise ValueError("Unexpected tool arguments")
        return [*tool_messages, choice["message"], {"role": "tool",
                "tool_call_id": calls[0]["id"], "content": "The synthetic record is blue."}]

    text_messages = [{"role": "user", "content": "Reply with the word hello."}]
    tool_messages = [{"role": "user", "content": "You must call lookup exactly once with id 1, then answer using the tool result."}]
    try:
        async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(30, connect=5)) as client:
            adapter = AnthropicProvider(client, key, MODEL)
            first = await complete(adapter, "Nonstream text", text_messages)
            assert first["message"]["content"]
            second = await stream(adapter, "Stream text", text_messages)
            assert second["message"]["content"]
            call = await complete(adapter, "Nonstream tool", tool_messages, tools=TOOLS, tool_choice="auto")
            final = await complete(adapter, "Nonstream tool result", followup(call), tools=TOOLS, tool_choice="auto")
            assert final["message"]["content"]
            call = await stream(adapter, "Stream tool", tool_messages, tools=TOOLS, tool_choice="auto")
            final = await stream(adapter, "Stream tool result", followup(call), tools=TOOLS, tool_choice="auto")
            assert final["message"]["content"]
    except Exception as exc:
        # Exception details may contain upstream data, so only the class is printed.
        print(f"Smoke test stopped: {type(exc).__name__}")
        return 1
    finally:
        prompt = sum(item["prompt_tokens"] for item in usage)
        completion = sum(item["completion_tokens"] for item in usage)
        print(f"Generation attempts: {transport.calls}; counted input: {transport.counted_input}; reported input: {prompt}; reported output: {completion}")
        print(f"Reported successful-call estimated cost: USD {(0.10*prompt+0.50*completion)/1_000_000:.6f}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
