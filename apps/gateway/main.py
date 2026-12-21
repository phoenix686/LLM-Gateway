"""Local Day 1 endpoints; real network dispatch is disabled pending paid approval."""
import asyncio
import json
import os
import time
from uuid import uuid4
from contextlib import asynccontextmanager, AsyncExitStack

import httpx
import redis.asyncio as redis
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine
from .request_models import Team, Chat
from .keys import issue_key, authenticate
from .providers import ProviderError, ProviderTimeout
from .registry import ProviderConfig, configured_providers, construct_providers

def error(status, code, message):
    return JSONResponse(status_code=status, content={'error':{'message':message,'type':'authentication_error' if status==401 else 'rate_limit_error' if status==429 else 'invalid_request_error' if status<500 else 'server_error','code':code,'param':None}})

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


def create_app(*, upstream_transport=None, synthetic_models=None):
    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            engine = create_async_engine(os.environ['DATABASE_URL'], pool_pre_ping=True,pool_size=5,max_overflow=0)
            stack.push_async_callback(engine.dispose)
            cache = redis.from_url(os.environ['REDIS_URL'],socket_connect_timeout=2,socket_timeout=2)
            stack.push_async_callback(cache.aclose)
            client = await stack.enter_async_context(httpx.AsyncClient(transport=upstream_transport,timeout=httpx.Timeout(30,connect=5),limits=httpx.Limits(max_connections=20)))
            app.state.engine,app.state.redis,app.state.http=engine,cache,client
            app.state.hooks=os.getenv('ENABLE_EVAL_HOOKS','false').lower()=='true'
            if upstream_transport is not None:
                configs=[ProviderConfig(provider, model, 'synthetic-key') for provider,model in (synthetic_models or {}).items()]
            else:
                configs=configured_providers()
            app.state.providers=construct_providers(client,configs)
            async with engine.begin() as conn:
                for config in configs:
                    await conn.execute(
                        text("INSERT INTO models (id,provider,upstream_model_id,capabilities,enabled) VALUES (:id,:provider,:id,CAST(:capabilities AS JSON),true) ON CONFLICT (id) DO NOTHING"),
                        {'id':config.model,'provider':config.provider,'capabilities':json.dumps({'chat':True,'tools':True})})
            yield

    app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)

    @app.middleware('http')
    async def correlation(request, call_next):
        response=await call_next(request)
        response.headers['X-Request-ID']=str(uuid4())
        return response

    app.add_middleware(RequestSizeLimit)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request, exc):
        return error(503,'dependency_unavailable','Database unavailable')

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
            enabled=set((await conn.execute(text('SELECT id FROM models WHERE enabled = true'))).scalars())
        return {'providers':list(dict.fromkeys(name for model,(name,_) in app.state.providers.items() if model in enabled))}

    @app.post('/api/eval/team')
    async def team(body: Team | None=None):
        if not app.state.hooks:
            return error(404,'not_found','Not found')
        async with app.state.engine.connect() as conn:
            enabled=set((await conn.execute(text('SELECT id FROM models WHERE enabled = true'))).scalars())
        primary=next((model for model in app.state.providers if model in enabled),None)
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
            await conn.execute(text('INSERT INTO policies (id,team_id,version,primary_model_id) VALUES (:id,:team,1,:model)'),{'id':uuid4(),'team':team_id,'model':primary})
        return {'api_key':key}

    @app.post('/v1/chat/completions')
    async def chat(request:Request,body:Chat):
        authorization=request.headers.get('authorization','')
        async with app.state.engine.connect() as conn:
            team_id=await authenticate(conn,authorization[7:] if authorization.lower().startswith('bearer ') else '')
            if not team_id:
                return error(401,'invalid_api_key','Invalid API key')
            primary=(await conn.execute(text('SELECT primary_model_id FROM policies WHERE team_id=:team ORDER BY version DESC LIMIT 1'),{'team':team_id})).scalar_one_or_none()
            known=(await conn.execute(text('SELECT id,enabled FROM models WHERE id=:model'),{'model':body.model})).mappings().one_or_none()
            model=body.model if known else primary
            catalog=(await conn.execute(text('SELECT enabled,capabilities FROM models WHERE id=:model'),{'model':model})).mappings().one_or_none()
        if catalog and not catalog['enabled']:
            return error(403,'model_not_allowed','Model unavailable for team')
        if catalog and body.tools and not catalog['capabilities'].get('tools'):
            return error(400,'unsupported_parameter','Model does not support tools')
        if model == 'claude-haiku-5-5' and (body.temperature is not None or body.top_p is not None):
            return error(400,'unsupported_parameter','Model does not support sampling parameters')
        if app.state.hooks and request.headers.get('X-Tomato-Chaos'):
            return error(400,'unsupported_parameter','Chaos dispatch is scheduled for Milestone 2')
        if model not in app.state.providers:
            return error(503,'provider_unavailable','Provider unavailable')
        # Normal real traffic stays closed until privacy and financial admission exist.
        # Only explicitly injected, bounded integration transports can dispatch on Day 1.
        if upstream_transport is None:
            return error(503,'dependency_unavailable','Gateway safety controls unavailable')
        provider,adapter=app.state.providers[model]
        if body.stream:
            iterator=adapter.stream(body.model_dump(exclude_none=True))
            prefetched=[]
            try:
                async with asyncio.timeout(60):
                    while True:
                        event=await anext(iterator)
                        prefetched.append(event)
                        delta,finish,_=event
                        if delta.get('content') or delta.get('tool_calls') or finish:
                            break
                        if len(prefetched)>16:
                            raise ProviderError('Invalid initial stream')
            except (ProviderTimeout, TimeoutError):
                await iterator.aclose()
                return error(504,'deadline_exceeded','Provider deadline exceeded')
            except (ProviderError, StopAsyncIteration):
                await iterator.aclose()
                return error(503,'provider_unavailable','Provider unavailable')
            except BaseException:
                await iterator.aclose()
                raise
            completion_id='chatcmpl-'+uuid4().hex
            created=int(time.time())
            async def chunks():
                def frame(delta, finish, usage):
                    base={'id':completion_id,'object':'chat.completion.chunk','created':created,'model':model,'choices':[{'index':0,'delta':delta,'finish_reason':finish}]}
                    if body.stream_options and body.stream_options.include_usage:
                        base['usage']=None
                    yield 'data: '+json.dumps(base)+'\n\n'
                    if usage and body.stream_options and body.stream_options.include_usage:
                        base.update(choices=[],usage=usage)
                        yield 'data: '+json.dumps(base)+'\n\n'
                try:
                    for event in prefetched:
                        for value in frame(*event):
                            yield value
                    async for event in iterator:
                        for value in frame(*event):
                            yield value
                    yield 'data: [DONE]\n\n'
                except ProviderError as exc:
                    code='deadline_exceeded' if isinstance(exc,ProviderTimeout) else 'provider_unavailable'
                    yield 'data: '+json.dumps({'error':{'message':'Provider stream failed','type':'server_error','code':code,'param':None}})+'\n\n'
                finally:
                    await iterator.aclose()
            return StreamingResponse(chunks(),media_type='text/event-stream',headers={'X-Tomato-Provider':provider,'X-Tomato-Cache':'bypass','Cache-Control':'no-cache','X-Accel-Buffering':'no'})

        try:
            async with asyncio.timeout(30):
                result=await adapter.complete(body.model_dump(exclude_none=True))
        except (ProviderTimeout, TimeoutError):
            return error(504,'deadline_exceeded','Provider deadline exceeded')
        except ProviderError:
            return error(503,'provider_unavailable','Provider unavailable')
        result['created']=int(time.time())
        return JSONResponse(content=result,headers={'X-Tomato-Provider':provider,'X-Tomato-Cache':'bypass'})

    return app

app=create_app()
