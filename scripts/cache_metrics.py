"""Show local aggregate cache counters without displaying request content."""
import asyncio
import json
import os

import redis.asyncio as redis


async def main():
    url = os.environ.get("REDIS_URL")
    if not url:
        raise ValueError("REDIS_URL is required")
    client = redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
    try:
        names = ("requests", "eligible", "hit_exact", "hit_semantic", "error")
        values = await client.mget(["tomato:metrics:cache:" + name for name in names])
        counts = {name:int(value or 0) for name,value in zip(names,values)}
        hits = counts["hit_exact"] + counts["hit_semantic"]
        counts["overall_hit_rate"] = hits / counts["requests"] if counts["requests"] else None
        counts["eligible_hit_rate"] = hits / counts["eligible"] if counts["eligible"] else None
        print(json.dumps(counts, sort_keys=True))
    finally:
        await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
