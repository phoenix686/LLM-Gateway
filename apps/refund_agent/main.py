"""Synthetic-only playground API with bounded gateway access."""
import asyncio
import hashlib
import logging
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
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.auth import password_hash, verify_password
from apps.control.body_limit import BodyLimit
from apps.refund_agent.agent import AgentFailure, AgentOrderUnavailable, TOOLS, run_agent
from apps.refund_agent.conversation import (
    Conversations, ConversationTooLarge, ConversationUnavailable, MAX_BYTES, check_size,
)
from apps.refund_agent.domain import (
    RefundUnavailable, authenticate_session, check_refund, confirm_refund, create_session, propose_refund,
)
from packages.common.cpu_pool import BoundedCpuPool
from packages.common.privacy import PrivacyScanner, PrivacyUnavailable, TopicBlocked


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

class Confirmation(Strict):
    proposal_id: UUID
    approve: bool = Field(strict=True)


def create_app(*, gateway_transport=None, privacy_factory=None):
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
            try:
                max_tokens = int(os.environ.get('REFUND_GATEWAY_MAX_OUTPUT_TOKENS', '512'))
            except ValueError:
                raise RuntimeError('Invalid refund output limit') from None
            if not 1 <= max_tokens <= 512:
                raise RuntimeError('Invalid refund output limit')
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
            privacy_pool = BoundedCpuPool(workers=2)
            stack.push_async_callback(privacy_pool.aclose)
            factory = privacy_factory or (
                lambda: PrivacyScanner.load(os.getenv('PRIVACY_NLP_MODEL', 'en_core_web_sm')))
            privacy = await privacy_pool.run(factory, timeout=60)
            if privacy is None:
                raise RuntimeError('Privacy analysis unavailable')
            http = httpx.AsyncClient(transport=gateway_transport, timeout=30)
            gateway = AsyncOpenAI(api_key=key, base_url=gateway_url, http_client=http,
                                  timeout=30, max_retries=0)
            stack.push_async_callback(gateway.close)
            app.state.engine, app.state.redis, app.state.pool = engine, cache, pool
            app.state.gateway, app.state.model = gateway, model
            app.state.max_tokens = max_tokens
            app.state.team_id = team_id
            app.state.key_digest = hashlib.sha256(key.encode()).hexdigest()
            app.state.privacy, app.state.privacy_pool = privacy, privacy_pool
            app.state.conversations = Conversations()
            app.state.dummy_hash = await pool.run(password_hash, 'synthetic-dummy-password')
            async def clean_conversations():
                while True:
                    await asyncio.sleep(10)
                    store = app.state.conversations
                    store.prune()
                    keys = list(store.entries)
                    if not keys:
                        continue
                    try:
                        async with engine.connect() as conn:
                            query = text('''SELECT team_id,customer_id,id FROM mock_sessions
                                WHERE id IN :ids AND revoked_at IS NULL AND expires_at>now()''')
                            query = query.bindparams(bindparam('ids', expanding=True))
                            rows = (await conn.execute(query, {'ids': [key[2] for key in keys]})).all()
                        valid = {tuple(row) for row in rows}
                        for item in keys:
                            if item not in valid:
                                store.invalidate(item)
                    except SQLAlchemyError:
                        store.clear()
                        logging.getLogger(__name__).warning('Conversation session validation unavailable')

            cleanup = asyncio.create_task(clean_conversations())
            async def stop_cleanup():
                cleanup.cancel()
                await asyncio.gather(cleanup, return_exceptions=True)
                app.state.conversations.clear()
            stack.push_async_callback(stop_cleanup)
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
        if _request.url.path == '/api/playground/chat':
            locations = {tuple(item['loc']) for item in _exc.errors()}
            if ('body', 'reason') in locations:
                return JSONResponse(status_code=400, content={'detail': 'Select a valid refund reason'})
            if ('body', 'order_id') in locations:
                return JSONResponse(status_code=400, content={'detail': 'Select a valid synthetic order'})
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
            if token.startswith('demo_') and len(token) <= 128:
                async with app.state.engine.connect() as conn:
                    invalid = (await conn.execute(text('''SELECT team_id,customer_id,id FROM mock_sessions
                        WHERE token_digest=:digest AND team_id=:team'''), {
                            'digest': hashlib.sha256(token.encode()).hexdigest(),
                            'team': app.state.team_id,
                        })).one_or_none()
                if invalid:
                    app.state.conversations.invalidate(tuple(invalid))
            raise HTTPException(401, 'Invalid session') from None
        return token

    @app.get('/playground', include_in_schema=False)
    async def playground():
        return FileResponse(static / 'index.html')

    @app.get('/healthz', include_in_schema=False)
    async def health():
        # Liveness only. Database, Redis and gateway dependencies are checked by
        # the deployment's readiness/worker checks and are not exposed here.
        return {'status': 'ok'}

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
                if session['team_id'] != app.state.team_id:
                    raise RefundUnavailable()
                updated = (await conn.execute(text('''UPDATE mock_sessions SET revoked_at=now()
                    WHERE id=:id AND team_id=:team AND customer_id=:customer
                    AND revoked_at IS NULL AND expires_at>clock_timestamp() RETURNING id'''), {
                        'id': session['id'], 'team': app.state.team_id, 'customer': session['customer_id'],
                    })).scalar_one_or_none()
                if updated is None:
                    raise RefundUnavailable()
            app.state.conversations.invalidate((session['team_id'], session['customer_id'], session['id']))
        except RefundUnavailable:
            raise HTTPException(401, 'Invalid session') from None
        return {'status': 'signed_out'}

    @app.get('/api/playground/orders')
    async def orders(token=Depends(session_token)):
        try:
            async with app.state.engine.connect() as conn:
                session = await authenticate_session(conn, token, lock=True)
                if session['team_id'] != app.state.team_id:
                    raise RefundUnavailable()
                rows = (await conn.execute(text('''
                    SELECT id,status,paid_paise,delivered_at FROM mock_orders
                    WHERE customer_id=:customer AND paid_paise>0
                    AND (status='cancelled' OR (status='delivered' AND delivered_at IS NOT NULL
                        AND delivered_at BETWEEN now()-interval '7 days' AND now()))
                    AND NOT EXISTS (SELECT 1 FROM mock_refunds r WHERE r.order_id=mock_orders.id)
                    ORDER BY id LIMIT 100
                '''), {'customer': session['customer_id']})).mappings().all()
        except RefundUnavailable:
            raise HTTPException(401, 'Invalid session') from None
        return {'items': [dict(row) for row in rows]}

    @app.post('/api/playground/chat')
    async def chat(body: Chat, token=Depends(session_token)):
        if body.request_refund and (body.order_id is None or body.reason is None):
            raise HTTPException(400, 'Select an order and reason to request a refund proposal')
        if body.reason is not None and body.order_id is None:
            raise HTTPException(400, 'Select an order before choosing a reason')
        store = app.state.conversations
        try:
            async with app.state.engine.connect() as conn:
                session = await authenticate_session(conn, token)
            key = (session['team_id'], session['customer_id'], session['id'])
            if session['team_id'] != app.state.team_id:
                raise RefundUnavailable()
            if len(body.message.encode('utf-8')) > MAX_BYTES:
                raise ConversationTooLarge()
            async with store.turn(key, session['expires_at']) as (entry, generation):
                def check():
                    store.check(key, entry, generation)

                async def policy():
                    try:
                        async with app.state.engine.connect() as conn:
                            current = await authenticate_session(conn, token)
                            if (current['team_id'], current['customer_id'], current['id']) != key:
                                raise RefundUnavailable()
                            entry.expires_at = min(entry.expires_at, current['expires_at'])
                            row = (await conn.execute(text('''SELECT p.version,
                                COALESCE(p.blocked_topics_snapshot,t.blocked_topics) AS topics
                                FROM teams t JOIN team_keys k ON k.team_id=t.id
                                LEFT JOIN LATERAL (SELECT version,blocked_topics_snapshot FROM policies
                                    WHERE team_id=t.id AND id=COALESCE(t.active_policy_id,
                                        (SELECT id FROM policies WHERE team_id=t.id ORDER BY version DESC LIMIT 1))
                                ) p ON true
                                WHERE t.id=:team AND t.enabled=true AND k.digest=:digest
                                    AND k.revoked_at IS NULL AND k.purpose='interactive'
                            '''), {'team': key[0], 'digest': app.state.key_digest})).mappings().one_or_none()
                    except RefundUnavailable:
                        store.invalidate(key)
                        raise
                    check()
                    if row is None or row['version'] is None or not isinstance(row['topics'], list):
                        raise ConversationUnavailable()
                    return row['version'], tuple(row['topics'])

                async def checked_scan(function, *values):
                    before = await policy()
                    result = await app.state.privacy_pool.run(function, *values, before[1])
                    if before != await policy():
                        raise ConversationUnavailable()
                    check()
                    return result

                async def prepare(messages):
                    sanitized, _ = await checked_scan(app.state.privacy.request,
                                                       {'messages': messages, 'tools': TOOLS})
                    return sanitized['messages']

                if body.request_refund:
                    try:
                        async with app.state.engine.begin() as conn:
                            eligibility = await check_refund(conn, token, body.order_id, body.reason)
                    except RefundUnavailable:
                        raise AgentOrderUnavailable() from None
                    if not eligibility['eligible']:
                        raise AgentOrderUnavailable()
                safe_message = (await checked_scan(app.state.privacy.output, body.message)).value
                history = store.history(key, entry, generation)
                order_unavailable = False
                try:
                    reply = await run_agent(app.state.engine, app.state.gateway, token, safe_message,
                                            model=app.state.model, max_tokens=app.state.max_tokens,
                                            history=history, prepare=prepare, check=check, identity=key,
                                            order_id=body.order_id, reason=body.reason)
                except AgentOrderUnavailable:
                    order_unavailable = True
                    reply = "I couldn't find that order. Please select one of your synthetic orders and try again."
                proposal = None
                if body.request_refund and not order_unavailable:
                    reply = 'Please review and explicitly confirm or deny the proposed refund.'
                # Check both halves under the same effective policy before retaining either.
                sanitized, _ = await checked_scan(app.state.privacy.request, {'messages': [
                    {'role': 'user', 'content': safe_message}, {'role': 'assistant', 'content': reply},
                ]})
                safe_user, safe_reply = (item['content'] for item in sanitized['messages'])
                check_size(safe_user, safe_reply)
                if body.request_refund and not order_unavailable:
                    check()
                    try:
                        async with app.state.engine.begin() as conn:
                            proposal = await propose_refund(conn, token, body.order_id, body.reason,
                                                            expected_team=app.state.team_id)
                    except RefundUnavailable:
                        raise AgentOrderUnavailable() from None
                    # Proposal creation can wait on a lock; rescan against any changed policy.
                    sanitized, _ = await checked_scan(app.state.privacy.request, {'messages': [
                        {'role': 'user', 'content': safe_user}, {'role': 'assistant', 'content': safe_reply},
                    ]})
                    safe_user, safe_reply = (item['content'] for item in sanitized['messages'])
                store.add(key, entry, generation, safe_user, safe_reply)
                return {'reply': safe_reply, 'proposal': proposal}
        except AgentOrderUnavailable:
            if body.request_refund:
                raise HTTPException(409, 'Order unavailable or ineligible') from None
            return {'reply': "I couldn't find that order. Please select one of your synthetic orders and try again.",
                    'proposal': None}
        except ConversationTooLarge:
            raise HTTPException(413, 'Conversation exchange exceeds the storage limit') from None
        except TopicBlocked:
            raise HTTPException(403, 'Message violates the current topic policy') from None
        except (ConversationUnavailable, PrivacyUnavailable, TimeoutError):
            raise HTTPException(503, 'Conversation or privacy checks unavailable') from None
        except RefundUnavailable:
            raise HTTPException(429, 'Session unavailable or gateway call limit reached') from None
        except (AgentFailure, APIError):
            raise HTTPException(503, 'Gateway response unavailable') from None

    @app.post('/api/playground/reset')
    async def reset(token=Depends(session_token)):
        try:
            async with app.state.engine.connect() as conn:
                session = await authenticate_session(conn, token)
            if session['team_id'] != app.state.team_id:
                raise RefundUnavailable()
            app.state.conversations.invalidate((session['team_id'], session['customer_id'], session['id']))
        except RefundUnavailable:
            raise HTTPException(401, 'Invalid session') from None
        return {'status': 'reset'}

    @app.post('/api/playground/confirm')
    async def confirm(body: Confirmation, token=Depends(session_token)):
        try:
            async with app.state.engine.begin() as conn:
                return await confirm_refund(conn, token, body.proposal_id, body.approve,
                                            expected_team=app.state.team_id)
        except RefundUnavailable:
            raise HTTPException(409, 'Proposal unavailable') from None

    return app


app = create_app()
