"""Authenticated, stateless Streamable HTTP MCP server for spend analytics."""
from contextvars import ContextVar
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import os

from redis.asyncio import Redis
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount

from apps.mcp_server.auth import token_digest
from apps.mcp_server.spend import top_spending_team_yesterday
from apps.gateway.admission import consume_rate_limit

_authorized_team_scope: ContextVar[object | None] = ContextVar("mcp_team_scope", default=None)


class ReadTokenAuthMiddleware:
    """Authenticate, scope, and rate limit every Streamable HTTP request."""

    def __init__(self, app, *, engine_holder, redis_holder, max_rpm):
        self.app = app
        self.engine_holder = engine_holder
        self.redis_holder = redis_holder
        self.max_rpm = max_rpm

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") != "/mcp":
            await self.app(scope, receive, send)
            return

        header = next((value.decode("latin-1") for key, value in scope.get("headers", [])
                       if key.lower() == b"authorization"), "")
        token = header[7:] if header.lower().startswith("bearer ") else ""
        if not token.startswith("tmcp_") or len(token) > 128:
            await self._deny(scope, receive, send)
            return

        try:
            async with self.engine_holder["engine"].connect() as conn:
                row = (await conn.execute(text("""
                    SELECT k.team_id, t.enabled AS team_enabled, t.rpm AS team_rpm
                    FROM mcp_read_tokens k LEFT JOIN teams t ON t.id=k.team_id
                    WHERE k.token_digest=:digest AND k.revoked_at IS NULL
                      AND (k.expires_at IS NULL OR k.expires_at>CURRENT_TIMESTAMP)
                """), {"digest": token_digest(token)})).mappings().one_or_none()
        except Exception:
            response = JSONResponse({"error": "Authentication service unavailable"}, status_code=503,
                                    headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)
            return
        if row is None:
            await self._deny(scope, receive, send)
            return
        if row["team_id"] is not None and row["team_enabled"] is not True:
            await self._deny(scope, receive, send)
            return

        team_rpm = row["team_rpm"] if row["team_id"] is not None else self.max_rpm
        rpm = min(int(team_rpm), self.max_rpm)
        try:
            allowed = await consume_rate_limit(
                self.redis_holder["client"],
                f"tomato:mcp:rpm:{token_digest(token)}",
                rpm,
            )
        except Exception:
            response = JSONResponse({"error": "Rate limit service unavailable"}, status_code=503,
                                    headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)
            return
        if not allowed:
            response = JSONResponse({"error": "Rate limit exceeded"}, status_code=429,
                                    headers={"Cache-Control": "no-store", "Retry-After": "60"})
            await response(scope, receive, send)
            return

        marker = _authorized_team_scope.set(row["team_id"])
        try:
            await self.app(scope, receive, send)
        finally:
            _authorized_team_scope.reset(marker)

    @staticmethod
    async def _deny(scope, receive, send):
        response = JSONResponse({"error": "Unauthorized"}, status_code=401,
                                headers={"Cache-Control": "no-store", "WWW-Authenticate": "Bearer"})
        await response(scope, receive, send)


def create_app(*, engine=None, redis_client=None, now_provider=None, allowed_hosts=None,
               max_rpm=None):
    """Create the optional MCP ASGI service; inject an engine only in tests."""
    engine_holder = {"engine": engine}
    redis_holder = {"client": redis_client}
    now_provider = now_provider or (lambda: datetime.now(timezone.utc))
    max_rpm = int(max_rpm if max_rpm is not None else os.environ.get("MCP_MAX_RPM", "20"))
    if not 1 <= max_rpm <= 100000:
        raise ValueError("MCP_MAX_RPM must be between 1 and 100000")
    server = MCPServer("Tomato read-only analytics", version="0.1.0")

    @server.tool()
    async def get_top_spending_team_yesterday() -> dict:
        """Return the highest settled team spend for yesterday (Asia/Kolkata).

        Team-scoped credentials see only their own team. Global comparison is available
        only with a separately issued global-administrator read token. In-flight,
        unknown, and otherwise unsettled reservations are reported separately and are
        not counted as spend.
        """
        async with engine_holder["engine"].connect() as conn:
            return await top_spending_team_yesterday(
                conn, _authorized_team_scope.get(), now=now_provider()
            )

    if allowed_hosts is None:
        configured_hosts = os.environ.get("MCP_ALLOWED_HOSTS", "")
        hosts = [host.strip() for host in configured_hosts.split(",") if host.strip()]
        if not hosts:
            hosts = ["127.0.0.1:*", "localhost:*"]
    else:
        hosts = allowed_hosts
    transport_security = TransportSecuritySettings(allowed_hosts=hosts)
    mcp_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=transport_security,
    )

    @asynccontextmanager
    async def lifespan(_app):
        owned_engine = engine_holder["engine"] is None
        owned_redis = redis_holder["client"] is None
        if owned_engine:
            engine_holder["engine"] = create_async_engine(
                os.environ["MCP_DATABASE_URL"], pool_pre_ping=True, pool_size=2,
                max_overflow=0, pool_timeout=3,
                connect_args={"timeout": 3, "command_timeout": 5},
            )
        if owned_redis:
            redis_holder["client"] = Redis.from_url(
                os.environ.get("MCP_REDIS_URL", "redis://redis:6379/0"),
                socket_connect_timeout=2,
                socket_timeout=2,
                decode_responses=True,
            )
        try:
            await redis_holder["client"].ping()
            async with mcp_app.router.lifespan_context(mcp_app):
                yield
        finally:
            if owned_engine:
                await engine_holder["engine"].dispose()
            if owned_redis:
                await redis_holder["client"].aclose()

    app = Starlette(lifespan=lifespan, routes=[Mount("/", app=mcp_app)])
    app.add_middleware(ReadTokenAuthMiddleware, engine_holder=engine_holder,
                       redis_holder=redis_holder, max_rpm=max_rpm)
    return app


app = create_app()
