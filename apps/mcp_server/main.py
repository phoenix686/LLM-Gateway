"""Authenticated, stateless Streamable HTTP MCP server for spend analytics."""
from contextvars import ContextVar
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import os

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount

from apps.mcp_server.auth import token_digest
from apps.mcp_server.spend import top_spending_team_yesterday

_authorized_team_scope: ContextVar[object | None] = ContextVar("mcp_team_scope", default=None)


class ReadTokenAuthMiddleware:
    """Authenticate every Streamable HTTP request and bind its DB-derived scope."""

    def __init__(self, app, *, engine_holder):
        self.app = app
        self.engine_holder = engine_holder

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
                    SELECT team_id FROM mcp_read_tokens
                    WHERE token_digest=:digest AND revoked_at IS NULL
                      AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)
                """), {"digest": token_digest(token)})).mappings().one_or_none()
        except Exception:
            response = JSONResponse({"error": "Authentication service unavailable"}, status_code=503,
                                    headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)
            return
        if row is None:
            await self._deny(scope, receive, send)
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


def create_app(*, engine=None, now_provider=None, allowed_hosts=None):
    """Create the optional MCP ASGI service; inject an engine only in tests."""
    engine_holder = {"engine": engine}
    now_provider = now_provider or (lambda: datetime.now(timezone.utc))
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
        if owned_engine:
            engine_holder["engine"] = create_async_engine(
                os.environ["MCP_DATABASE_URL"], pool_pre_ping=True, pool_size=2,
                max_overflow=0, pool_timeout=3,
                connect_args={"timeout": 3, "command_timeout": 5},
            )
        try:
            async with mcp_app.router.lifespan_context(mcp_app):
                yield
        finally:
            if owned_engine:
                await engine_holder["engine"].dispose()

    app = Starlette(lifespan=lifespan, routes=[Mount("/", app=mcp_app)])
    app.add_middleware(ReadTokenAuthMiddleware, engine_holder=engine_holder)
    return app


app = create_app()
