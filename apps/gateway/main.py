"""Local Day 1 endpoints; real network dispatch is disabled pending paid approval."""
import asyncio
import json
import os
import time
from uuid import uuid4
from contextlib import asynccontextmanager, AsyncExitStack

import httpx
import anyio
import redis.asyncio as redis
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import create_async_engine
from .request_models import Team, Chat
from .keys import issue_key, key_digest
from .providers import ProviderError, ProviderTimeout
from .registry import ProviderConfig, configured_providers, construct_providers
from .catalog import CatalogUnavailable, ModelDenied, NoCompatibleModel, bootstrap_test_catalog
from .budgets import InvalidAttempt, ReconciliationRequired
from .execution import AdmissionRejected, admit, complete, open_stream, finalise_safely
from .recovery import recovery_worker
from .tool_origins import InvalidToolOrigin

def error(status, code, message):
    return JSONResponse(status_code=status, content={'error':{'message':message,'type':'authentication_error' if status==401 else 'rate_limit_error' if status==429 else 'invalid_request_error' if status<500 else 'server_error','code':code,'param':None}})

class RequestIdMiddleware:
    """Attach a server-generated ID without introducing an extra task boundary."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request_id = str(uuid4()).encode("ascii")
        scope.setdefault("state", {})["request_id"] = request_id.decode("ascii")

        async def with_request_id(message):
            if message["type"] == "http.response.start":
                headers = [(name, value) for name, value in message.get("headers", [])
                           if name.lower() != b"x-request-id"]
                message["headers"] = headers + [(b"x-request-id", request_id)]
            await send(message)

        return await self.app(scope, receive, with_request_id)


class RequestSizeLimit:
    """Bound JSON body buffering before validation or upstream dispatch."""

    def __init__(self, app, limit=262144):
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['method'] != 'POST':
            return await self.app(scope, receive, send)
        data = bytearray()
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            data.extend(message.get('body', b''))
            if len(data) > self.limit:
                response = error(413, 'invalid_request_error', 'Request body too large')
                response.headers['X-Request-ID'] = str(uuid4())
                return await response(scope, receive, send)
            if not message.get('more_body'):
                break

        async def replay():
            nonlocal data
            if data is not None:
                body = bytes(data)
                data = None
                return {'type':'http.request','body':body,'more_body':False}
            return await receive()

        return await self.app(scope, replay, send)


def create_app(*, upstream_transport=None, synthetic_models=None, test_namespace=None):
    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            engine = create_async_engine(os.environ['DATABASE_URL'], pool_pre_ping=True, pool_size=5, max_overflow=0,
                                         pool_timeout=3, connect_args={"timeout":3, "command_timeout":5})
            stack.push_async_callback(engine.dispose)
            cache = redis.from_url(os.environ['REDIS_URL'],socket_connect_timeout=2,socket_timeout=2)
            stack.push_async_callback(cache.aclose)
            client = await stack.enter_async_context(httpx.AsyncClient(transport=upstream_transport,timeout=httpx.Timeout(30,connect=5),limits=httpx.Limits(max_connections=20)))
            app.state.engine,app.state.redis,app.state.http=engine,cache,client
            app.state.hooks=os.getenv('ENABLE_EVAL_HOOKS','false').lower()=='true'
            app.state.financial_paused=False
            if upstream_transport is not None:
                configs=[ProviderConfig(provider, model, 'synthetic-key') for provider,model in (synthetic_models or {}).items()]
            else:
                configs=configured_providers()
            app.state.providers=construct_providers(client,configs)
            app.state.provider_clients={name:adapter for name,adapter in app.state.providers.values()}
            app.state.synthetic_catalog=bool(configs) and upstream_transport is not None and all(config.model.startswith('test-') for config in configs)
            app.state.namespace=(test_namespace or ('tomato:test:'+uuid4().hex if app.state.synthetic_catalog else 'tomato')) if upstream_transport is not None else 'tomato'
            async with engine.begin() as conn:
                for config in configs:
                    await conn.execute(
                        text("INSERT INTO models (id,provider,upstream_model_id,capabilities,enabled) VALUES (:id,:provider,:id,CAST(:capabilities AS JSON),true) ON CONFLICT (id) DO NOTHING"),
                        {'id':config.model,'provider':config.provider,'capabilities':json.dumps({'chat':True,'tools':True})})
                if app.state.synthetic_catalog:
                    await bootstrap_test_catalog(conn, app.state.providers)
            stop_recovery = asyncio.Event()
            recovery_task = asyncio.create_task(recovery_worker(engine, stop_recovery))
            try:
                yield
            finally:
                stop_recovery.set()
                try:
                    await asyncio.wait_for(recovery_task, timeout=5)
                except TimeoutError:
                    recovery_task.cancel()
                    await asyncio.gather(recovery_task, return_exceptions=True)


    app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)

    app.add_middleware(RequestSizeLimit)
    app.add_middleware(RequestIdMiddleware)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request, exc):
        return error(503,'dependency_unavailable','Database unavailable')

    @app.exception_handler(RedisError)
    async def redis_error(request, exc):
        return error(503,'dependency_unavailable','Admission authority unavailable')

    @app.exception_handler(AdmissionRejected)
    async def admission_error(request, exc):
        response=error(exc.status,exc.code,exc.message)
        if exc.retry_after is not None:
            response.headers['Retry-After']=str(exc.retry_after)
        return response

    @app.exception_handler(InvalidToolOrigin)
    async def invalid_tool_origin(request, exc):
        return error(400,'invalid_request_error','Tool call origin is unavailable or incompatible')

    @app.exception_handler(InvalidAttempt)
    async def invalid_attempt(request, exc):
        return error(503,'dependency_unavailable','Financial accounting unavailable')

    @app.exception_handler(ReconciliationRequired)
    async def reconciliation_required(request, exc):
        return error(503,'dependency_unavailable','Financial reconciliation required')

    @app.exception_handler(CatalogUnavailable)
    async def catalog_error(request, exc):
        return error(503,'dependency_unavailable','Routing configuration unavailable')

    @app.exception_handler(NoCompatibleModel)
    async def incompatible_model(request, exc):
        return error(400,'unsupported_parameter','No eligible model supports the request')

    @app.exception_handler(ModelDenied)
    async def model_denied(request, exc):
        return error(403,'model_not_allowed','Model is not allowed or compatible')

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        if request.url.path.startswith('/api/eval/') and not getattr(app.state,'hooks',False):
            return error(404,'not_found','Not found')
        return error(400,'invalid_request_error','Invalid request')

    @app.get('/healthz')
    async def health():
        return {'status':'ok'}

    @app.get('/readyz')
    async def readiness():
        try:
            async with app.state.engine.connect() as conn:
                await conn.execute(text('SELECT version_num FROM alembic_version'))
            await app.state.redis.ping()
        except Exception:
            return JSONResponse(status_code=503,content={'status':'not_ready'})
        if upstream_transport is not None and app.state.providers:
            return {'status':'ok'}
        return JSONResponse(status_code=503,content={'status':'not_ready'})

    @app.get('/api/eval/providers')
    async def providers():
        if not app.state.hooks:
            return error(404,'not_found','Not found')
        async with app.state.engine.connect() as conn:
            rows=(await conn.execute(text('SELECT id,provider FROM models WHERE enabled = true'))).mappings().all()
        available={row['provider'] for row in rows if row['provider'] in app.state.provider_clients
                   and (not app.state.synthetic_catalog or row['id'] in app.state.providers)}
        return {'providers':[name for name in app.state.provider_clients if name in available]}

    @app.post('/api/eval/team')
    async def team(body: Team | None=None):
        if not app.state.hooks:
            return error(404,'not_found','Not found')
        async with app.state.engine.connect() as conn:
            rows=(await conn.execute(text('SELECT id,provider FROM models WHERE enabled = true ORDER BY id'))).mappings().all()
        enabled=[row['id'] for row in rows if row['provider'] in app.state.provider_clients
                 and (not app.state.synthetic_catalog or row['id'] in app.state.providers)]
        primary=next((model for model in app.state.providers if model in enabled),None)
        if primary is None and enabled:
            primary=enabled[0]
        if primary is None:
            return error(503,'provider_unavailable','No configured providers')
        limit=int(os.getenv('TEST_TEAM_CREATION_RPM','20'))
        count=await app.state.redis.eval(
            "local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],60) end; return n",
            1,'tomato:eval:issuance:'+str(int(time.time())//60))
        if count>limit:
            return error(429,'rate_limit_exceeded','Team creation limit exceeded')
        settings=body or Team()
        if body is None or 'budget_inr' not in body.model_fields_set:
            from decimal import Decimal
            settings.budget_inr=Decimal(os.getenv('TEST_DEFAULT_BUDGET_INR','100'))
        team_id=uuid4()
        key,digest=issue_key()
        async with app.state.engine.begin() as conn:
            await conn.execute(text('INSERT INTO teams (id,name,rpm,budget_inr,blocked_topics) VALUES (:id,:name,:rpm,:budget,CAST(:topics AS JSON))'),{'id':team_id,'name':'eval-'+str(team_id),'rpm':settings.rpm,'budget':settings.budget_inr,'topics':json.dumps(settings.blocked_topics)})
            await conn.execute(text('INSERT INTO team_keys (id,team_id,digest) VALUES (:id,:team,:digest)'),{'id':uuid4(),'team':team_id,'digest':digest})
            await conn.execute(text("""
                INSERT INTO policies (id,team_id,version,primary_model_id,allowed_models,strategy)
                VALUES (:id,:team,1,:model,CAST(:allowed AS JSON),'cheapest')
                """),{'id':uuid4(),'team':team_id,'model':primary,
                      'allowed':json.dumps(enabled)})
        return {'api_key':key}

    @app.post('/v1/chat/completions')
    async def chat(request:Request,body:Chat):
        authorization=request.headers.get('authorization','')
        value=authorization[7:] if authorization.lower().startswith('bearer ') else ''
        if not value.startswith('tm_') or len(value)>128:
            return error(401,'invalid_api_key','Invalid API key')
        async with app.state.engine.connect() as conn:
            identity=(await conn.execute(text("""
                SELECT t.id AS team_id,t.rpm,k.id AS key_id
                FROM teams t JOIN team_keys k ON k.team_id=t.id
                WHERE k.digest=:digest AND k.revoked_at IS NULL AND t.enabled=true
                """),{'digest':key_digest(value)})).mappings().one_or_none()
        if not identity:
            return error(401,'invalid_api_key','Invalid API key')
        chaos=None
        if app.state.hooks and request.headers.get('X-Tomato-Chaos'):
            header=request.headers['X-Tomato-Chaos']
            available=set(app.state.provider_clients)
            if not header.startswith('fail-provider=') or header[len('fail-provider='):] not in available:
                return error(400,'invalid_chaos','Invalid chaos header')
            chaos=header[len('fail-provider='):]
        # Mandatory production privacy controls are implemented in the next milestone.
        if upstream_transport is None:
            return error(503,'dependency_unavailable','Gateway safety controls unavailable')
        payload=body.model_dump(exclude_none=True)
        context=await admit(app,team_id=identity['team_id'],key_id=identity['key_id'],
                            rpm=identity['rpm'],body=payload,chaos=chaos,namespace=app.state.namespace,
                            request_id=request.state.request_id)
        if body.stream:
            try:
                opened=await open_stream(context)
            except BaseException:
                await finalise_safely(context.leases.close())
                raise
            completion_id='chatcmpl-'+uuid4().hex
            created=int(time.time())
            async def chunks():
                def frame(delta, finish, usage):
                    base={'id':completion_id,'object':'chat.completion.chunk','created':created,
                          'model':opened.actual_model,
                          'choices':[{'index':0,'delta':delta,'finish_reason':finish}]}
                    if body.stream_options and body.stream_options.include_usage:
                        base['usage']=None
                    yield 'data: '+json.dumps(base)+'\n\n'
                    if usage and body.stream_options and body.stream_options.include_usage:
                        base.update(choices=[],usage=usage)
                        yield 'data: '+json.dumps(base)+'\n\n'
                try:
                    async for event in opened.events():
                        for value in frame(*event):
                            yield value
                    yield 'data: [DONE]\n\n'
                except (AdmissionRejected, InvalidToolOrigin, ProviderError, SQLAlchemyError, RedisError, TimeoutError):
                    yield 'data: '+json.dumps({'error':{'message':'Provider stream failed',
                          'type':'server_error','code':'provider_unavailable','param':None}})+'\n\n'
                finally:
                    with anyio.CancelScope(shield=True):
                        await context.leases.close()
            response_headers={'X-Tomato-Provider':opened.selected.candidate.provider,
                              'X-Tomato-Cache':'bypass','Cache-Control':'no-cache',
                              'X-Accel-Buffering':'no',
                              'X-Tomato-Fallback-Count':str(int(opened.selected.candidate.model_id !=
                                                               context.routing.models[0].candidate.model_id))}
            if chaos:
                response_headers['X-Tomato-Chaos-Excluded']=chaos
            return StreamingResponse(chunks(),media_type='text/event-stream',headers=response_headers)
        try:
            selected,result=await complete(context)
        finally:
            await finalise_safely(context.leases.close())
        result['created']=int(time.time())
        response_headers={'X-Tomato-Provider':selected.candidate.provider,'X-Tomato-Cache':'bypass',
                          'X-Tomato-Fallback-Count':str(int(selected.candidate.model_id !=
                                                           context.routing.models[0].candidate.model_id))}
        if chaos:
            response_headers['X-Tomato-Chaos-Excluded']=chaos
        return JSONResponse(content=result,headers=response_headers)

    return app

app=create_app()
