import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import json
import socket
from uuid import UUID

import httpx2
import pytest
import uvicorn
from mcp import Client

from apps.mcp_server.auth import issue_read_token, token_digest
from apps.mcp_server.main import create_app
from apps.mcp_server.spend import top_spending_team_yesterday, yesterday_utc_bounds

TEAM_A = UUID("00000000-0000-0000-0000-00000000000a")
TEAM_B = UUID("00000000-0000-0000-0000-00000000000b")
NOW = datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc)


class FakeMappings:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows

    def one_or_none(self):
        return self.rows[0] if self.rows else None


class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return FakeMappings(self.rows)


class SyntheticDatabase:
    def __init__(self, tokens):
        self.tokens = tokens
        self.scopes_seen = []

    @asynccontextmanager
    async def connect(self):
        yield SyntheticConnection(self)


class SyntheticConnection:
    def __init__(self, database):
        self.database = database

    async def execute(self, statement, params=None):
        query = str(statement)
        params = params or {}
        if "FROM mcp_read_tokens" in query:
            token = self.database.tokens.get(params["digest"])
            return FakeResult([token] if token is not None else [])
        self.database.scopes_seen.append(params["scope_team"])
        records = [
            {"team_id": TEAM_A, "team_name": "Synthetic A", "settled_inr": Decimal("1.250000000"),
             "unsettled_count": 1, "unsettled_reserved_inr": Decimal("2.000000000")},
            {"team_id": TEAM_B, "team_name": "Synthetic B", "settled_inr": Decimal("9.500000000"),
             "unsettled_count": 1, "unsettled_reserved_inr": Decimal("3.000000000")},
        ]
        scope = params["scope_team"]
        if scope is not None:
            records = [record for record in records if record["team_id"] == scope]
        records.sort(key=lambda row: (-row["settled_inr"], row["team_name"], str(row["team_id"])))
        return FakeResult(records)


class SyntheticRedis:
    def __init__(self):
        self.counts = {}

    async def ping(self):
        return True

    async def eval(self, _script, _numkeys, key, _window_ms):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def aclose(self):
        return None


class BearerAuth(httpx2.Auth):
    def __init__(self, token):
        self.token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


def tool_data(result):
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


def test_yesterday_interval_is_ist_midnight_converted_to_utc():
    day, start, end = yesterday_utc_bounds(NOW)
    assert day.isoformat() == "2026-12-26"
    assert start.isoformat() == "2026-12-25T18:30:00+00:00"
    assert end.isoformat() == "2026-12-26T18:30:00+00:00"


@pytest.mark.asyncio
async def test_spend_query_is_scoped_and_separates_unsettled_reservations():
    db = SyntheticDatabase({})
    async with db.connect() as conn:
        result = await top_spending_team_yesterday(conn, TEAM_A, now=NOW)
    assert db.scopes_seen == [TEAM_A]
    assert result["top_teams"] == [{"team_id": str(TEAM_A), "team_name": "Synthetic A"}]
    assert result["settled_spend_inr"] == "1.250000000"
    assert result["unsettled_usage"]["reserved_inr_not_counted_as_spend"] == "2.000000000"
    assert result["unsettled_usage"]["attempt_count"] == 1


@pytest.mark.asyncio
async def test_real_mcp_client_initialize_list_and_call_over_streamable_http():
    team_token, team_digest = issue_read_token()
    global_token, global_digest = issue_read_token()
    database = SyntheticDatabase({
        team_digest: {"team_id": TEAM_A, "team_enabled": True, "team_rpm": 60},
        global_digest: {"team_id": None, "team_enabled": None, "team_rpm": None},
    })
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    app = create_app(engine=database, redis_client=SyntheticRedis(), now_provider=lambda: NOW,
                     allowed_hosts=[f"127.0.0.1:{port}"])
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical", lifespan="on")
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx2.AsyncClient() as anonymous:
            response = await anonymous.post(url, json={"jsonrpc": "2.0", "id": 1,
                                                        "method": "initialize", "params": {}})
        assert response.status_code == 401
        async with httpx2.AsyncClient(auth=BearerAuth("tmcp_invalid")) as invalid:
            response = await invalid.post(url, json={"jsonrpc": "2.0", "id": 2,
                                                      "method": "initialize", "params": {}})
        assert response.status_code == 401

        async with Client(url, auth=BearerAuth(team_token)) as client:
            tools = await client.list_tools()
            assert [tool.name for tool in tools.tools] == ["get_top_spending_team_yesterday"]
            assert tools.tools[0].input_schema.get("properties", {}) == {}
            team_result = await client.call_tool("get_top_spending_team_yesterday", {})
            team_data = tool_data(team_result)
            assert team_data["scope"] == "authorized_team_only"
            assert team_data["top_teams"][0]["team_name"] == "Synthetic A"
            assert team_data["settled_spend_inr"] == "1.250000000"

        async with Client(url, auth=BearerAuth(global_token)) as client:
            global_result = await client.call_tool("get_top_spending_team_yesterday", {})
            global_data = tool_data(global_result)
            assert global_data["scope"] == "all_teams"
            assert global_data["top_teams"][0]["team_name"] == "Synthetic B"
            assert global_data["settled_spend_inr"] == "9.500000000"
        assert database.scopes_seen == [TEAM_A, None]

        # The service checks the token on every HTTP request, so a revoked token
        # cannot continue a previously initialized session.
        database.tokens.pop(team_digest)
        async with httpx2.AsyncClient(auth=BearerAuth(team_token)) as revoked:
            response = await revoked.post(url, json={"jsonrpc": "2.0", "id": 7,
                                                      "method": "initialize", "params": {}})
        assert response.status_code == 401
    finally:
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=5)


@pytest.mark.asyncio
async def test_mcp_requests_use_team_rpm_and_return_429_when_exceeded():
    token, digest = issue_read_token()
    database = SyntheticDatabase({
        digest: {"team_id": TEAM_A, "team_enabled": True, "team_rpm": 1},
    })
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    app = create_app(engine=database, redis_client=SyntheticRedis(), now_provider=lambda: NOW,
                     allowed_hosts=[f"127.0.0.1:{port}"], max_rpm=20)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical", lifespan="on")
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        url = f"http://127.0.0.1:{port}/mcp"
        body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        async with httpx2.AsyncClient(auth=BearerAuth(token)) as client:
            first = await client.post(url, json=body)
            second = await client.post(url, json=body)
        assert first.status_code != 401
        assert second.status_code == 429
        assert second.headers["retry-after"] == "60"
    finally:
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=5)
