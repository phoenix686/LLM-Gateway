"""Synthetic-only playground API with bounded gateway access."""
import hashlib
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
import redis.asyncio as redis
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from openai import APIError, AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field, model_validator
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.auth import password_hash, verify_password
from apps.control.body_limit import BodyLimit
from apps.refund_agent.agent import AgentFailure, AgentOrderUnavailable, run_agent
from apps.refund_agent.domain import (
    RefundUnavailable, authenticate_session, check_refund, confirm_refund, create_session, propose_refund,
)
from packages.common.cpu_pool import BoundedCpuPool


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Login(Strict):
    login: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class Chat(Strict):
    message: str = Field(min_length=1, max_length=4096)
    order_id: UUID | None = None
    reason: Literal['damaged', 'cancelled'] | None = None
    request_refund: bool = Field(default=False, strict=True)

    @model_validator(mode='after')
    def valid_selection(self):
        if (self.reason is not None and self.order_id is None) or (
            self.request_refund and (self.order_id is None or self.reason is None)
        ):
            raise ValueError('A refund request requires an order and reason')
        return self


class Confirmation(Strict):
    proposal_id: UUID
    approve: bool = Field(strict=True)


def create_app(*, gateway_transport=None):
    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            key = os.environ.get('REFUND_GATEWAY_KEY', '')
            if not key.startswith('tm_') or len(key) > 128:
                raise RuntimeError('A scoped refund gateway key is required')
            gateway_url = os.environ['GATEWAY_INTERNAL_URL']
            model = os.environ.get('REFUND_GATEWAY_MODEL', 'auto')
            if not model or len(model) > 128:
                raise RuntimeError('Invalid refund gateway model')
            engine = create_async_engine(os.environ['DATABASE_URL'], pool_pre_ping=True, pool_size=5,
                                         max_overflow=0, pool_timeout=3,
                                         connect_args={'timeout': 3, 'command_timeout': 5})
            stack.push_async_callback(engine.dispose)
            async with engine.connect() as conn:
                team_id = (await conn.execute(text('''
                    SELECT t.id FROM team_keys k JOIN teams t ON t.id=k.team_id
                    WHERE k.digest=:digest AND k.purpose='interactive' AND k.revoked_at IS NULL AND t.enabled=true
                '''), {'digest': hashlib.sha256(key.encode()).hexdigest()})).scalar_one_or_none()
            if team_id is None:
                raise RuntimeError('Invalid scoped refund gateway key')
            cache = redis.from_url(os.environ['REDIS_URL'], socket_connect_timeout=2, socket_timeout=2)
            stack.push_async_callback(cache.aclose)
            pool = BoundedCpuPool(workers=2)
            stack.push_async_callback(pool.aclose)
            http = httpx.AsyncClient(transport=gateway_transport, timeout=30)
            gateway = AsyncOpenAI(api_key=key, base_url=gateway_url, http_client=http,
                                  timeout=30, max_retries=0)
            stack.push_async_callback(gateway.close)
            app.state.engine, app.state.redis, app.state.pool = engine, cache, pool
            app.state.gateway, app.state.model = gateway, model
            app.state.team_id = team_id
            app.state.dummy_hash = await pool.run(password_hash, 'synthetic-dummy-password')
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(BodyLimit)
    static = Path(__file__).parent / 'static'
    app.mount('/playground-assets', StaticFiles(directory=static), name='playground-assets')

    @app.middleware('http')
    async def prevent_caching(request, call_next):
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(_request, _exc):
        return JSONResponse(status_code=400, content={'detail': 'Invalid request'})

    @app.exception_handler(SQLAlchemyError)
    @app.exception_handler(RedisError)
    async def unavailable(_request, _exc):
        return JSONResponse(status_code=503, content={'detail': 'Service unavailable'})

    async def session_token(request: Request):
        value = request.headers.get('authorization', '')
        token = value[7:] if value.lower().startswith('bearer ') else ''
        try:
            async with app.state.engine.connect() as conn:
                session = await authenticate_session(conn, token)
                if session['team_id'] != app.state.team_id:
                    raise RefundUnavailable()
        except RefundUnavailable:
            raise HTTPException(401, 'Invalid session') from None
        return token

    @app.get('/playground', include_in_schema=False)
    async def playground():
        return FileResponse(static / 'index.html')

    @app.post('/api/playground/session')
    async def login(body: Login, request: Request):
        address = request.client.host if request.client else 'unknown'
        bucket = hashlib.sha256(address.encode()).hexdigest()
        count = await app.state.redis.eval('''
            local n=redis.call('INCR',KEYS[1])
            if n==1 then redis.call('EXPIRE',KEYS[1],60) end
            return n
        ''', 1, f'tomato:refund:login:{bucket}:{int(time.time()) // 60}')
        if count > 10:
            raise HTTPException(429, 'Login limit exceeded')
        async with app.state.engine.connect() as conn:
            customer = (await conn.execute(text('''
                SELECT id,password_hash FROM mock_customers WHERE login=:login
            '''), {'login': body.login})).mappings().one_or_none()
        encoded = customer['password_hash'] if customer else app.state.dummy_hash
        try:
            valid = await app.state.pool.run(verify_password, body.password, encoded)
        except TimeoutError:
            raise HTTPException(503, 'Service unavailable') from None
        if not valid or customer is None:
            raise HTTPException(401, 'Invalid credentials')
        async with app.state.engine.begin() as conn:
            token = await create_session(conn, customer['id'], team_id=app.state.team_id)
        return {'token': token, 'expires_in': 3600}

    @app.post('/api/playground/logout')
    async def logout(token=Depends(session_token)):
        try:
            async with app.state.engine.begin() as conn:
                session = await authenticate_session(conn, token)
                await conn.execute(text('UPDATE mock_sessions SET revoked_at=now() WHERE id=:id'),
                                   {'id': session['id']})
        except RefundUnavailable:
            raise HTTPException(401, 'Invalid session') from None
        return {'status': 'signed_out'}

    @app.get('/api/playground/orders')
    async def orders(token=Depends(session_token)):
        try:
            async with app.state.engine.connect() as conn:
                session = await authenticate_session(conn, token)
                rows = (await conn.execute(text('''
                    SELECT id,status,paid_paise,delivered_at FROM mock_orders
                    WHERE customer_id=:customer ORDER BY id LIMIT 100
                '''), {'customer': session['customer_id']})).mappings().all()
        except RefundUnavailable:
            raise HTTPException(401, 'Invalid session') from None
        return {'items': [dict(row) for row in rows]}

    @app.post('/api/playground/chat')
    async def chat(body: Chat, token=Depends(session_token)):
        if body.request_refund:
            try:
                async with app.state.engine.begin() as conn:
                    eligibility = await check_refund(conn, token, body.order_id, body.reason)
                if not eligibility['eligible']:
                    raise RefundUnavailable()
            except RefundUnavailable:
                raise HTTPException(409, 'Order unavailable or ineligible') from None
        try:
            reply = await run_agent(app.state.engine, app.state.gateway, token, body.message,
                                    model=app.state.model, order_id=body.order_id, reason=body.reason)
        except AgentOrderUnavailable:
            return {'reply': "I couldn't find that order. Please select one of your synthetic orders and try again.",
                    'proposal': None}
        except RefundUnavailable:
            raise HTTPException(429, 'Session unavailable or gateway call limit reached') from None
        except (AgentFailure, APIError):
            raise HTTPException(503, 'Gateway response unavailable') from None
        proposal = None
        if body.request_refund:
            try:
                async with app.state.engine.begin() as conn:
                    proposal = await propose_refund(conn, token, body.order_id, body.reason)
            except RefundUnavailable:
                raise HTTPException(409, 'Order unavailable or ineligible') from None
            reply = 'Please review and explicitly confirm or deny the proposed refund.'
        return {'reply': reply, 'proposal': proposal}

    @app.post('/api/playground/confirm')
    async def confirm(body: Confirmation, token=Depends(session_token)):
        try:
            async with app.state.engine.begin() as conn:
                return await confirm_refund(conn, token, body.proposal_id, body.approve)
        except RefundUnavailable:
            raise HTTPException(409, 'Proposal unavailable') from None

    return app


app = create_app()
