"""Separately authenticated control-plane service, initially for prompts."""
import asyncio
import json
import logging
import os
import hashlib
import secrets
from decimal import Decimal
from contextlib import asynccontextmanager, AsyncExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import redis.asyncio as redis
import httpx
from redis.exceptions import RedisError
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.auth import issue_session, session_digest, verify_password
from apps.mcp_server.auth import issue_read_token, token_digest
from apps.control.body_limit import BodyLimit
from apps.control.evaluations import EvaluationNotFound, create_dataset, create_run
from packages.common.cpu_pool import BoundedCpuPool
from packages.common.privacy import PrivacyScanner, PrivacyUnavailable, sensitive_identifier
from packages.common.prompts import PromptNotFound, create_template, create_version, promote
from packages.common.session_correlation import valid_session_ref

logger = logging.getLogger(__name__)


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Login(Strict):
    login: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class PromptCreate(Strict):
    team_id: UUID
    name: str = Field(min_length=1, max_length=128)


class VersionCreate(Strict):
    content: str = Field(max_length=32768)
    variables_schema: dict


class Promotion(Strict):
    version: int = Field(gt=0, strict=True)
    label: str = Field(min_length=1, max_length=64)


class EvalInput(Strict):
    message: str = Field(min_length=1, max_length=4096)
    variables: dict[str, str] = Field(default_factory=dict, max_length=32)


class EvalCase(Strict):
    category: str = Field(min_length=1, max_length=64, pattern=r'^[A-Za-z0-9_-]+$')
    input: EvalInput
    expected: dict = Field(max_length=16)


class DatasetCreate(Strict):
    team_id: UUID
    name: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')
    cases: list[EvalCase] = Field(min_length=1, max_length=100)


class RunCreate(Strict):
    dataset_version_id: UUID
    prompt_version_ids: list[UUID] = Field(min_length=2, max_length=2)
    model_ids: list[str] = Field(min_length=2, max_length=2)


class ScoreApproval(Strict):
    task: str = Field(min_length=1, max_length=128)
    prompt_version_id: UUID
    model_id: str = Field(min_length=1, max_length=128)


class PolicyCreate(Strict):
    strategy: str = Field(pattern=r'^(cheapest|fastest|best_quality)$')
    primary_model_id: str = Field(min_length=1, max_length=128)
    allowed_models: list[str] = Field(min_length=1, max_length=50)
    fallbacks_enabled: bool = True
    blocked_topics: list[str] = Field(default_factory=list, max_length=100)
    cache_enabled: bool = False
    similarity_threshold: Decimal = Field(default=Decimal('0.950'), ge=0, le=1, decimal_places=3)
    ttl_seconds: int = Field(default=3600, ge=1, le=86400, strict=True)
    quality_task: str | None = Field(default=None, min_length=1, max_length=128,
                                     pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')
    quality_prompt_version_id: UUID | None = None


class TeamCreate(Strict):
    name: str = Field(min_length=1, max_length=128)
    rpm: int = Field(default=60, ge=0, le=100000, strict=True)
    budget_inr: Decimal = Field(default=Decimal('100'), ge=0, le=1000000, decimal_places=9)
    token_budget: int = Field(default=1000000, ge=0, le=1000000000, strict=True)
    primary_model_id: str = Field(min_length=1, max_length=128)
    allowed_models: list[str] = Field(min_length=1, max_length=50)


class TeamPatch(Strict):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    rpm: int | None = Field(default=None, ge=0, le=100000, strict=True)
    budget_inr: Decimal | None = Field(default=None, ge=0, le=1000000, decimal_places=9)
    token_budget: int | None = Field(default=None, ge=0, le=1000000000, strict=True)
    enabled: bool | None = None


class KeyCreate(Strict):
    purpose: str = Field(default='interactive', pattern=r'^(interactive|evaluation|shadow)$')
    rpm_limit: int | None = Field(default=None, ge=0, le=100000, strict=True)


class MCPReadTokenCreate(Strict):
    team_id: UUID | None = None
    label: str = Field(min_length=1, max_length=64)
    expires_in_days: int = Field(default=30, ge=1, le=90, strict=True)


class PriceVersion(Strict):
    input_token_ceiling: int = Field(gt=0, le=1000000000, strict=True)
    input_usd_per_million: Decimal = Field(ge=0, le=1000000, decimal_places=9)
    output_usd_per_million: Decimal = Field(ge=0, le=1000000, decimal_places=9)
    cache_read_usd_per_million: Decimal | None = Field(default=None, ge=0, le=1000000, decimal_places=9)
    cache_write_5m_usd_per_million: Decimal | None = Field(default=None, ge=0, le=1000000, decimal_places=9)
    cache_write_1h_usd_per_million: Decimal | None = Field(default=None, ge=0, le=1000000, decimal_places=9)
    source: str = Field(min_length=1, max_length=512)
    effective_at: datetime


class ModelPatch(Strict):
    enabled: bool | None = None
    price: PriceVersion | None = None


def create_app(*, privacy_factory=PrivacyScanner.load, refund_health_transport=None):
    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            app.state.engine = create_async_engine(os.environ['DATABASE_URL'], pool_pre_ping=True,
                                                   pool_timeout=3, connect_args={'timeout': 3, 'command_timeout': 5})
            stack.push_async_callback(app.state.engine.dispose)
            app.state.redis = redis.from_url(os.environ['REDIS_URL'], socket_connect_timeout=2, socket_timeout=2)
            stack.push_async_callback(app.state.redis.aclose)
            app.state.cpu = BoundedCpuPool(workers=2)
            stack.push_async_callback(app.state.cpu.aclose)
            app.state.privacy = await app.state.cpu.run(privacy_factory, timeout=30)
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(BodyLimit)
    static = Path(__file__).parent / 'static'
    app.mount('/admin-assets', StaticFiles(directory=static), name='admin-assets')

    @app.middleware('http')
    async def control_headers(request, call_next):
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    @app.get('/admin', include_in_schema=False)
    async def admin_page():
        return FileResponse(static / 'index.html')

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, _exc):
        # FastAPI's default response includes submitted values, including passwords.
        return JSONResponse(status_code=400, content={'detail': 'Invalid request'})

    @app.exception_handler(SQLAlchemyError)
    async def database_unavailable(_request, _exc):
        return JSONResponse(status_code=503, content={'detail': 'Database unavailable'})

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        actor = getattr(request.state, 'control_actor', None)
        if actor and exc.status_code in (403, 404):
            try:
                async with asyncio.timeout(0.5):
                    async with app.state.engine.begin() as conn:
                        await conn.execute(text('''INSERT INTO control_audit_events
                            (id,actor_id,team_id,action,decision) VALUES (:id,:actor,:team,'access.denied','deny')'''),
                            {'id': uuid4(), 'actor': actor['id'], 'team': actor['team_id']})
            except Exception:
                pass
        return JSONResponse(status_code=exc.status_code, content={'detail': exc.detail}, headers=exc.headers)

    @app.get('/healthz')
    async def health():
        return {'status': 'ok'}

    @app.get('/readyz')
    async def ready():
        try:
            async with asyncio.timeout(3):
                async with app.state.engine.connect() as conn:
                    await conn.execute(text('SELECT version_num FROM alembic_version'))
                await app.state.redis.ping()
            if app.state.privacy is None:
                raise RuntimeError('Privacy unavailable')
        except Exception:
            return JSONResponse(status_code=503, content={'status': 'not_ready'})
        return {'status': 'ok'}

    async def current_actor(request: Request):
        header = request.headers.get('authorization', '')
        token = header[7:] if header.lower().startswith('bearer ') else ''
        if not token.startswith('tc_') or len(token) > 128:
            raise HTTPException(401, 'Invalid administrator session')
        async with app.state.engine.connect() as conn:
            actor = (await conn.execute(text('''SELECT a.id,a.role,a.team_id,s.id AS session_id
                FROM control_sessions s JOIN control_admins a ON a.id=s.admin_id
                WHERE s.digest=:digest AND s.revoked_at IS NULL AND s.expires_at>CURRENT_TIMESTAMP
                AND a.enabled=true'''), {'digest': session_digest(token)})).mappings().one_or_none()
        if actor is None:
            raise HTTPException(401, 'Invalid administrator session')
        request.state.control_actor = actor
        return actor

    @app.get('/api/refund/status')
    async def refund_status(_actor=Depends(current_actor)):
        # The destination is operator configuration, never request input. Restrict it
        # to a plain HTTPS origin so this probe cannot become an SSRF endpoint.
        configured = os.getenv('REFUND_PUBLIC_URL', '').strip()
        if not configured:
            return {'available': False, 'url': None,
                    'message': 'Refund Agent is not configured for this deployment.'}
        try:
            parsed = httpx.URL(configured)
            if (parsed.scheme != 'https' or not parsed.host or parsed.userinfo or
                    parsed.query or parsed.fragment or parsed.path not in ('', '/')):
                raise ValueError('invalid refund service origin')
        except Exception:
            return {'available': False, 'url': None,
                    'message': 'Refund Agent is not configured with a valid HTTPS address.'}
        url = str(parsed).rstrip('/')
        health_url = os.getenv('REFUND_INTERNAL_HEALTH_URL', '').strip()
        try:
            internal = httpx.URL(health_url)
            if (internal.scheme != 'http' or internal.host != 'refund' or internal.port != 8002
                    or internal.path != '/healthz' or internal.username or internal.password
                    or internal.query or internal.fragment):
                raise ValueError('invalid internal refund health URL')
        except Exception:
            return {'available': False, 'url': None,
                    'message': 'Refund Agent health check is not configured.'}
        try:
            async with httpx.AsyncClient(transport=refund_health_transport, timeout=2.0,
                                         follow_redirects=False) as client:
                response = await client.get(health_url)
            if response.status_code != 200:
                raise httpx.HTTPStatusError('health check failed', request=response.request, response=response)
        except (httpx.HTTPError, TimeoutError):
            return {'available': False, 'url': url,
                    'message': 'Refund Agent is temporarily unavailable. Try again shortly.'}
        return {'available': True, 'url': url, 'message': 'Refund Agent is available.'}

    def require_team(actor, team, *, write=False):
        if (actor['team_id'] is not None and actor['team_id'] != team) or (write and actor['role'] != 'admin'):
            raise HTTPException(403, 'Access denied')

    async def audit(conn, actor, team, action, target=None, version=None):
        await conn.execute(text('''INSERT INTO control_audit_events(id,actor_id,team_id,action,target_id,version)
            VALUES (:id,:actor,:team,:action,:target,:version)'''),
            {'id': uuid4(), 'actor': actor['id'], 'team': team, 'action': action,
             'target': target, 'version': version})

    async def template_team(template_id, actor, *, write=False):
        if write and actor['role'] != 'admin':
            raise HTTPException(403, 'Access denied')
        async with app.state.engine.connect() as conn:
            if actor['team_id'] is None:
                query = 'SELECT team_id FROM prompt_templates WHERE id=:id'
            else:
                query = 'SELECT team_id FROM prompt_templates WHERE id=:id AND team_id=:scope'
            team = (await conn.execute(text(query), {'id': template_id, 'scope': actor['team_id']})).scalar_one_or_none()
        if team is None:
            raise HTTPException(404, 'Prompt not found')
        return team

    async def owned_team(table, identifier, actor, *, write=False):
        if write and actor['role'] != 'admin':
            raise HTTPException(403, 'Access denied')
        # Table comes only from the fixed internal mapping, never from a request.
        query = {'dataset': 'SELECT team_id FROM eval_datasets WHERE id=:id',
                 'run': 'SELECT team_id FROM eval_runs WHERE id=:id'}[table]
        async with app.state.engine.connect() as conn:
            team = (await conn.execute(text(query), {'id': identifier})).scalar_one_or_none()
        if team is None or (actor['team_id'] is not None and actor['team_id'] != team):
            raise HTTPException(404, 'Evaluation resource not found')
        return team

    @app.post('/api/auth/login')
    async def login(body: Login, request: Request):
        # Rate limit by network peer, not by untrusted forwarding headers.
        peer = request.client.host if request.client else 'unknown'
        key = 'tomato:control:login:' + session_digest(peer)
        try:
            count = await app.state.redis.eval("local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],60) end; return n", 1, key)
        except Exception:
            raise HTTPException(503, 'Authentication unavailable') from None
        if count > 10:
            raise HTTPException(429, 'Too many login attempts')
        async with app.state.engine.connect() as conn:
            admin = (await conn.execute(text('SELECT id,password_hash FROM control_admins WHERE login=:login AND enabled=true'),
                                        {'login': body.login})).mappings().one_or_none()
        # Verify a fixed valid hash for missing accounts to avoid a fast username oracle.
        dummy = 'scrypt$AAAAAAAAAAAAAAAAAAAAAA==$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='
        try:
            valid = await app.state.cpu.run(verify_password, body.password, admin['password_hash'] if admin else dummy)
        except TimeoutError:
            raise HTTPException(503, 'Authentication unavailable') from None
        if admin is None or not valid:
            raise HTTPException(401, 'Invalid login')
        token, digest = issue_session()
        async with app.state.engine.begin() as conn:
            await conn.execute(text('''INSERT INTO control_sessions(id,admin_id,digest,expires_at)
                VALUES (:id,:admin,:digest,:expires)'''), {'id': uuid4(), 'admin': admin['id'],
                'digest': digest, 'expires': datetime.now(timezone.utc) + timedelta(hours=8)})
        return {'access_token': token, 'token_type': 'bearer', 'expires_in': 28800}

    @app.post('/api/auth/logout')
    async def logout(actor=Depends(current_actor)):
        async with app.state.engine.begin() as conn:
            await conn.execute(text('UPDATE control_sessions SET revoked_at=CURRENT_TIMESTAMP WHERE id=:id'),
                               {'id': actor['session_id']})
        return {'ok': True}

    @app.get('/api/auth/me')
    async def me(actor=Depends(current_actor)):
        return {'id': str(actor['id']), 'role': actor['role'],
                'team_id': str(actor['team_id']) if actor['team_id'] else None}

    @app.get('/api/admin/mcp/spend-yesterday')
    async def mcp_spend_yesterday(team_id: UUID, actor=Depends(current_actor)):
        require_team(actor, team_id)
        if str(team_id) != '3df488d4-f008-4830-af8b-ef2541a8ef2f':
            raise HTTPException(404, 'MCP demo insight is available for the synthetic demo team only')
        token = os.environ.get('MCP_DASHBOARD_DEMO_TOKEN', '')
        if not token.startswith('tmcp_'):
            raise HTTPException(503, 'MCP spend insight is not configured')
        async with app.state.engine.connect() as conn:
            scoped = (await conn.execute(text('''SELECT 1 FROM mcp_read_tokens
                WHERE token_digest=:digest AND team_id=:team AND revoked_at IS NULL
                AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)'''),
                {'digest': token_digest(token), 'team': team_id})).scalar_one_or_none()
        if scoped is None:
            raise HTTPException(503, 'MCP spend insight is not configured')
        base_url = os.environ.get('MCP_INTERNAL_URL', 'http://mcp:8003/mcp')
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=2.0),
                                         headers={'Authorization': f'Bearer {token}',
                                                  'Accept': 'application/json, text/event-stream'}) as client:
                init = await client.post(base_url, json={'jsonrpc': '2.0', 'id': 1,
                    'method': 'initialize', 'params': {'protocolVersion': '2025-03-26',
                    'capabilities': {}, 'clientInfo': {'name': 'tomato-control', 'version': '1'}}})
                init.raise_for_status()
                session_id = init.headers.get('mcp-session-id')
                headers = {'MCP-Protocol-Version': '2025-03-26'}
                if session_id:
                    headers['Mcp-Session-Id'] = session_id
                headers.update({'Accept': 'application/json, text/event-stream'})
                response = await client.post(base_url, headers=headers, json={'jsonrpc': '2.0',
                    'id': 2, 'method': 'tools/call', 'params': {'name': 'get_top_spending_team_yesterday', 'arguments': {}}})
                response.raise_for_status()
                payload = response.json()
            content = payload.get('result', {}).get('content', [])
            data = next((json.loads(item['text']) for item in content if item.get('type') == 'text'), None)
            if not isinstance(data, dict) or data.get('scope') != 'authorized_team_only':
                raise ValueError('MCP returned an unexpected scope')
            return data
        except Exception as exc:
            logger.warning('MCP dashboard query unavailable (%s)', type(exc).__name__)
            raise HTTPException(503, 'MCP spend insight is temporarily unavailable') from None

    def require_global_admin(actor):
        if actor['role'] != 'admin' or actor['team_id'] is not None:
            raise HTTPException(403, 'Global administrator access required')

    @app.get('/api/admin/mcp/tokens')
    async def list_mcp_tokens(actor=Depends(current_actor)):
        require_global_admin(actor)
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT k.id,k.label,k.team_id,t.name AS team_name,
                    k.created_at,k.expires_at,k.revoked_at
                FROM mcp_read_tokens k LEFT JOIN teams t ON t.id=k.team_id
                ORDER BY k.created_at DESC LIMIT 100'''))).mappings().all()
        return {'items': [{**dict(row), 'id': str(row['id']),
                           'team_id': str(row['team_id']) if row['team_id'] else None}
                          for row in rows]}

    @app.post('/api/admin/mcp/tokens')
    async def create_mcp_token(body: MCPReadTokenCreate, actor=Depends(current_actor)):
        require_global_admin(actor)
        token, digest = issue_read_token()
        token_id = uuid4()
        expires_at = datetime.now(timezone.utc) + timedelta(days=body.expires_in_days)
        async with app.state.engine.begin() as conn:
            if body.team_id is not None:
                exists = (await conn.execute(text('SELECT 1 FROM teams WHERE id=:team AND enabled=true'),
                                             {'team': body.team_id})).scalar_one_or_none()
                if exists is None:
                    raise HTTPException(404, 'Team not found')
            await conn.execute(text('''INSERT INTO mcp_read_tokens
                (id,token_digest,team_id,created_by,label,expires_at)
                VALUES (:id,:digest,:team,:actor,:label,:expires)'''),
                {'id': token_id, 'digest': digest, 'team': body.team_id, 'actor': actor['id'],
                 'label': body.label, 'expires': expires_at})
        return {'id': str(token_id), 'token': token, 'team_id': str(body.team_id) if body.team_id else None,
                'expires_at': expires_at.isoformat(), 'warning': 'Copy this token now; it cannot be retrieved again.'}

    @app.post('/api/admin/mcp/tokens/{token_id}/revoke')
    async def revoke_mcp_token(token_id: UUID, actor=Depends(current_actor)):
        require_global_admin(actor)
        async with app.state.engine.begin() as conn:
            result = await conn.execute(text('''UPDATE mcp_read_tokens SET revoked_at=CURRENT_TIMESTAMP
                WHERE id=:id AND revoked_at IS NULL'''), {'id': token_id})
        if result.rowcount == 0:
            raise HTTPException(404, 'MCP token not found or already revoked')
        return {'id': str(token_id), 'revoked': True}

    @app.get('/api/admin/teams')
    async def list_teams(limit: int = 50, offset: int = 0, actor=Depends(current_actor)):
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        async with app.state.engine.connect() as conn:
            query = 'SELECT id,name,rpm,budget_inr,token_budget,enabled FROM teams'
            params = {'limit': limit, 'offset': offset}
            if actor['team_id'] is not None:
                query += ' WHERE id=:team'
                params['team'] = actor['team_id']
            rows = (await conn.execute(text(query + ' ORDER BY id LIMIT :limit OFFSET :offset'), params)).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.post('/api/admin/teams')
    async def add_team(body: TeamCreate, actor=Depends(current_actor)):
        if actor['role'] != 'admin' or actor['team_id'] is not None:
            raise HTTPException(403, 'Access denied')
        if body.primary_model_id not in body.allowed_models or len(set(body.allowed_models)) != len(body.allowed_models):
            raise HTTPException(400, 'Invalid team configuration')
        try:
            if (await app.state.cpu.run(app.state.privacy.scan, body.name)).found:
                raise ValueError()
        except ValueError:
            raise HTTPException(400, 'Invalid team name') from None
        except (PrivacyUnavailable, TimeoutError):
            raise HTTPException(503, 'Privacy analysis unavailable') from None
        team_id, policy_id = uuid4(), uuid4()
        async with app.state.engine.begin() as conn:
            for model in body.allowed_models:
                if (await conn.execute(text('SELECT id FROM models WHERE id=:id AND enabled=true'),
                                       {'id': model})).scalar_one_or_none() is None:
                    raise HTTPException(400, 'Invalid team configuration')
            await conn.execute(text('''INSERT INTO teams(id,name,rpm,budget_inr,token_budget,blocked_topics)
                VALUES (:id,:name,:rpm,:budget,:tokens,CAST('[]' AS JSON))'''),
                {'id': team_id, 'name': body.name, 'rpm': body.rpm, 'budget': body.budget_inr, 'tokens': body.token_budget})
            await conn.execute(text('''INSERT INTO policies(id,team_id,version,primary_model_id,allowed_models,
                strategy,blocked_topics_snapshot) VALUES (:id,:team,1,:model,CAST(:allowed AS JSON),'cheapest',CAST('[]' AS JSON))'''),
                {'id': policy_id, 'team': team_id, 'model': body.primary_model_id, 'allowed': json.dumps(body.allowed_models)})
            await conn.execute(text('UPDATE teams SET active_policy_id=:policy WHERE id=:team'),
                               {'policy': policy_id, 'team': team_id})
            await audit(conn, actor, team_id, 'team.create', team_id)
        return {'id': str(team_id)}

    @app.get('/api/admin/teams/{team_id}')
    async def get_team(team_id: UUID, actor=Depends(current_actor)):
        require_team(actor, team_id)
        async with app.state.engine.connect() as conn:
            row = (await conn.execute(text('''SELECT t.id,t.name,t.rpm,t.budget_inr,t.token_budget,t.blocked_topics,t.enabled,
                t.active_policy_id,p.version AS active_policy_version,p.strategy AS active_policy_strategy,
                p.primary_model_id AS active_policy_primary_model
                FROM teams t LEFT JOIN policies p ON p.id=COALESCE(t.active_policy_id,
                    (SELECT id FROM policies WHERE team_id=t.id ORDER BY version DESC LIMIT 1))
                    AND p.team_id=t.id
                WHERE t.id=:id'''), {'id': team_id})).mappings().one_or_none()
        if row is None:
            raise HTTPException(404, 'Team not found')
        return dict(row)

    @app.patch('/api/admin/teams/{team_id}')
    async def update_team(team_id: UUID, body: TeamPatch, actor=Depends(current_actor)):
        require_team(actor, team_id, write=True)
        changes = body.model_dump(exclude_unset=True)
        if not changes or any(value is None for value in changes.values()):
            raise HTTPException(400, 'Invalid team update')
        if 'name' in changes:
            try:
                if (await app.state.cpu.run(app.state.privacy.scan, changes['name'])).found:
                    raise ValueError()
            except ValueError:
                raise HTTPException(400, 'Invalid team name') from None
            except (PrivacyUnavailable, TimeoutError):
                raise HTTPException(503, 'Privacy analysis unavailable') from None
        async with app.state.engine.begin() as conn:
            # Does not change the team key; remains compatible with the ledger's FK key-share lock.
            row = (await conn.execute(text('SELECT id FROM teams WHERE id=:id FOR NO KEY UPDATE'),
                                      {'id': team_id})).scalar_one_or_none()
            if row is None:
                raise HTTPException(404, 'Team not found')
            # Field names come from the fixed DTO; limits and existing exposure update together.
            assignments = ','.join(f'{name}=:{name}' for name in changes)
            await conn.execute(text(f'UPDATE teams SET {assignments} WHERE id=:team'), {'team': team_id, **changes})
            if 'budget_inr' in changes or 'token_budget' in changes:
                await conn.execute(text('''UPDATE budget_periods SET
                    limit_inr=COALESCE(:money,limit_inr),limit_tokens=COALESCE(:tokens,limit_tokens)
                    WHERE team_id=:team AND period_start<=now() AND period_end>now()'''),
                    {'money': changes.get('budget_inr'), 'tokens': changes.get('token_budget'), 'team': team_id})
            await audit(conn, actor, team_id, 'team.update', team_id)
        return {'id': str(team_id), 'updated': sorted(changes)}

    @app.get('/api/admin/teams/{team_id}/keys')
    async def list_keys(team_id: UUID, limit: int = 50, offset: int = 0, actor=Depends(current_actor)):
        require_team(actor, team_id)
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT id,purpose,rpm_limit,revoked_at FROM team_keys
                WHERE team_id=:team ORDER BY id LIMIT :limit OFFSET :offset'''),
                {'team': team_id, 'limit': limit, 'offset': offset})).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.post('/api/admin/teams/{team_id}/keys')
    async def add_key(team_id: UUID, body: KeyCreate, actor=Depends(current_actor)):
        require_team(actor, team_id, write=True)
        key = 'tm_' + secrets.token_urlsafe(32)
        digest, key_id = hashlib.sha256(key.encode()).hexdigest(), uuid4()
        async with app.state.engine.begin() as conn:
            team = (await conn.execute(text('SELECT id FROM teams WHERE id=:id AND enabled=true'),
                                       {'id': team_id})).scalar_one_or_none()
            if team is None:
                raise HTTPException(404, 'Team not found')
            await conn.execute(text('''INSERT INTO team_keys(id,team_id,digest,purpose,rpm_limit)
                VALUES (:id,:team,:digest,:purpose,:rpm)'''),
                {'id': key_id, 'team': team_id, 'digest': digest, 'purpose': body.purpose, 'rpm': body.rpm_limit})
            await audit(conn, actor, team_id, 'key.create', key_id)
        return {'id': str(key_id), 'api_key': key, 'purpose': body.purpose}

    @app.post('/api/admin/keys/{key_id}/revoke')
    async def revoke_key(key_id: UUID, actor=Depends(current_actor)):
        if actor['role'] != 'admin':
            raise HTTPException(403, 'Access denied')
        async with app.state.engine.begin() as conn:
            query = 'SELECT team_id FROM team_keys WHERE id=:id FOR UPDATE'
            team = (await conn.execute(text(query), {'id': key_id})).scalar_one_or_none()
            if team is None or (actor['team_id'] is not None and actor['team_id'] != team):
                raise HTTPException(404, 'Key not found')
            await conn.execute(text('UPDATE team_keys SET revoked_at=COALESCE(revoked_at,CURRENT_TIMESTAMP) WHERE id=:id'),
                               {'id': key_id})
            await audit(conn, actor, team, 'key.revoke', key_id)
        return {'id': str(key_id), 'revoked': True}

    @app.get('/api/admin/models')
    async def list_models(limit: int = 50, offset: int = 0, actor=Depends(current_actor)):
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT id,provider,capabilities,context_window,max_output_tokens,
                enabled,catalog_version,latency_ewma_ms,stream_ttft_ewma_ms FROM models
                ORDER BY id LIMIT :limit OFFSET :offset'''), {'limit': limit, 'offset': offset})).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.get('/api/admin/models/{model_id}')
    async def get_model(model_id: str, actor=Depends(current_actor)):
        async with app.state.engine.connect() as conn:
            model = (await conn.execute(text('''SELECT id,provider,capabilities,context_window,max_output_tokens,
                enabled,catalog_version,latency_ewma_ms,latency_samples,latency_observed_at,
                stream_ttft_ewma_ms,stream_ttft_samples,stream_ttft_observed_at FROM models WHERE id=:id'''),
                {'id': model_id})).mappings().one_or_none()
            if model is None:
                raise HTTPException(404, 'Model not found')
            prices = (await conn.execute(text('''SELECT version,input_token_ceiling,input_usd_per_million,
                output_usd_per_million,cache_read_usd_per_million,cache_write_5m_usd_per_million,
                cache_write_1h_usd_per_million,source,effective_at FROM model_prices WHERE model_id=:id
                ORDER BY version DESC LIMIT 200'''), {'id': model_id})).mappings().all()
        return {**dict(model), 'prices': [dict(row) for row in prices]}

    @app.patch('/api/admin/models/{model_id}')
    async def update_model(model_id: str, body: ModelPatch, actor=Depends(current_actor)):
        if actor['role'] != 'admin' or actor['team_id'] is not None:
            raise HTTPException(403, 'Access denied')
        if body.enabled is None and body.price is None:
            raise HTTPException(400, 'Invalid model update')
        if body.price is not None and (body.price.effective_at.utcoffset() is None
                                       or sensitive_identifier(body.price.source)):
            raise HTTPException(400, 'Invalid model price')
        price_version = None
        async with app.state.engine.begin() as conn:
            existing = (await conn.execute(text('SELECT id FROM models WHERE id=:id FOR UPDATE'),
                                           {'id': model_id})).scalar_one_or_none()
            if existing is None:
                raise HTTPException(404, 'Model not found')
            if body.enabled is not None:
                await conn.execute(text('UPDATE models SET enabled=:enabled WHERE id=:id'),
                                   {'id': model_id, 'enabled': body.enabled})
            if body.price is not None:
                price_version = (await conn.execute(text('''SELECT COALESCE(MAX(version),0)+1 FROM model_prices
                    WHERE model_id=:id'''), {'id': model_id})).scalar_one()
                await conn.execute(text('''INSERT INTO model_prices(id,model_id,version,input_token_ceiling,
                    input_usd_per_million,output_usd_per_million,cache_read_usd_per_million,
                    cache_write_5m_usd_per_million,cache_write_1h_usd_per_million,source,effective_at)
                    VALUES (:id,:model,:version,:input_token_ceiling,:input_usd_per_million,:output_usd_per_million,
                    :cache_read_usd_per_million,:cache_write_5m_usd_per_million,:cache_write_1h_usd_per_million,
                    :source,:effective_at)'''), {'id': uuid4(), 'model': model_id, 'version': price_version,
                    **body.price.model_dump()})
            await conn.execute(text('''INSERT INTO control_audit_events(id,actor_id,team_id,action,target_model_id,version)
                VALUES (:id,:actor,NULL,'model.update',:model,:version)'''),
                {'id': uuid4(), 'actor': actor['id'], 'model': model_id, 'version': price_version})
        return {'id': model_id, 'enabled': body.enabled, 'price_version': price_version}

    @app.get('/api/admin/teams/{team_id}/policies')
    async def list_policies(team_id: UUID, limit: int = 50, offset: int = 0, actor=Depends(current_actor)):
        require_team(actor, team_id)
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT p.version,p.primary_model_id,p.strategy,p.allowed_models,
                p.fallback_enabled,p.blocked_topics_snapshot,p.cache_enabled,p.cache_threshold,p.cache_ttl_seconds,
                p.quality_task,p.quality_prompt_version_id,
                (p.id=COALESCE(t.active_policy_id,(SELECT id FROM policies WHERE team_id=t.id ORDER BY version DESC LIMIT 1))) AS active
                FROM policies p JOIN teams t ON t.id=p.team_id WHERE p.team_id=:team
                ORDER BY p.version DESC LIMIT :limit OFFSET :offset'''),
                {'team': team_id, 'limit': limit, 'offset': offset})).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.post('/api/admin/teams/{team_id}/policies')
    async def add_policy(team_id: UUID, body: PolicyCreate, actor=Depends(current_actor)):
        require_team(actor, team_id, write=True)
        if (len(set(body.allowed_models)) != len(body.allowed_models)
                or body.primary_model_id not in body.allowed_models
                or any(not item.strip() or len(item) > 128 for item in body.blocked_topics)
                or bool(body.quality_task) != bool(body.quality_prompt_version_id)
                or (body.quality_task is not None and sensitive_identifier(body.quality_task))):
            raise HTTPException(400, 'Invalid policy')
        try:
            _, found = await app.state.cpu.run(app.state.privacy.structured, body.blocked_topics)
            if found:
                raise ValueError()
        except ValueError:
            raise HTTPException(400, 'Invalid policy') from None
        except (PrivacyUnavailable, TimeoutError):
            raise HTTPException(503, 'Privacy analysis unavailable') from None
        async with app.state.engine.begin() as conn:
            team = (await conn.execute(text('SELECT id,active_policy_id FROM teams WHERE id=:id FOR UPDATE'),
                                       {'id': team_id})).mappings().one_or_none()
            if team is None:
                raise HTTPException(404, 'Team not found')
            if team['active_policy_id'] is None:
                current = (await conn.execute(text('SELECT id FROM policies WHERE team_id=:team ORDER BY version DESC LIMIT 1'),
                                              {'team': team_id})).scalar_one_or_none()
                if current is None:
                    raise HTTPException(400, 'Team has no active policy')
                await conn.execute(text('UPDATE teams SET active_policy_id=:policy WHERE id=:team'),
                                   {'policy': current, 'team': team_id})
            for model in body.allowed_models:
                enabled = (await conn.execute(text('SELECT id FROM models WHERE id=:id AND enabled=true'),
                                              {'id': model})).scalar_one_or_none()
                if enabled is None:
                    raise HTTPException(400, 'Invalid policy')
            if body.quality_prompt_version_id:
                owned = (await conn.execute(text('''SELECT v.id FROM prompt_versions v JOIN prompt_templates t
                    ON t.id=v.template_id WHERE v.id=:prompt AND t.team_id=:team'''),
                    {'prompt': body.quality_prompt_version_id, 'team': team_id})).scalar_one_or_none()
                if owned is None:
                    raise HTTPException(400, 'Invalid policy')
            version = (await conn.execute(text('SELECT COALESCE(MAX(version),0)+1 FROM policies WHERE team_id=:team'),
                                          {'team': team_id})).scalar_one()
            policy_id = uuid4()
            await conn.execute(text('''INSERT INTO policies(id,team_id,version,primary_model_id,strategy,
                allowed_models,fallback_enabled,blocked_topics_snapshot,cache_enabled,cache_threshold,cache_ttl_seconds,
                quality_task,quality_prompt_version_id) VALUES (:id,:team,:version,:primary,:strategy,
                CAST(:allowed AS JSON),:fallback,CAST(:topics AS JSON),:cache,:threshold,:ttl,:task,:prompt)'''),
                {'id': policy_id, 'team': team_id, 'version': version, 'primary': body.primary_model_id,
                 'strategy': body.strategy, 'allowed': json.dumps(body.allowed_models),
                 'fallback': body.fallbacks_enabled, 'topics': json.dumps(body.blocked_topics),
                 'cache': body.cache_enabled, 'threshold': body.similarity_threshold, 'ttl': body.ttl_seconds,
                 'task': body.quality_task, 'prompt': body.quality_prompt_version_id})
            await audit(conn, actor, team_id, 'policy.create', policy_id, version)
        return {'id': str(policy_id), 'version': version, 'active': False}

    @app.post('/api/admin/teams/{team_id}/policies/{version}/activate')
    async def activate_policy(team_id: UUID, version: int, actor=Depends(current_actor)):
        require_team(actor, team_id, write=True)
        async with app.state.engine.begin() as conn:
            team = (await conn.execute(text('SELECT id FROM teams WHERE id=:team FOR UPDATE'),
                                       {'team': team_id})).scalar_one_or_none()
            policy = (await conn.execute(text('''SELECT id,blocked_topics_snapshot FROM policies
                WHERE team_id=:team AND version=:version'''),
                {'team': team_id, 'version': version})).mappings().one_or_none()
            if team is None or policy is None:
                raise HTTPException(404, 'Policy not found')
            await conn.execute(text('''UPDATE teams SET active_policy_id=:policy,
                blocked_topics=COALESCE(CAST(:topics AS JSON),blocked_topics) WHERE id=:team'''),
                {'team': team_id, 'policy': policy['id'],
                 'topics': json.dumps(policy['blocked_topics_snapshot']) if policy['blocked_topics_snapshot'] is not None else None})
            await audit(conn, actor, team_id, 'policy.activate', policy['id'], version)
        # Gateway reads the active policy and blocked topics from PostgreSQL on each request.
        try:
            async with asyncio.timeout(0.5):
                await app.state.redis.publish('tomato:config:invalidate', str(team_id))
        except Exception:
            pass
        return {'version': version, 'active': True}

    @app.post('/api/admin/prompts')
    async def add_prompt(body: PromptCreate, actor=Depends(current_actor)):
        require_team(actor, body.team_id, write=True)
        if sensitive_identifier(body.name):
            raise HTTPException(400, 'Invalid prompt')
        try:
            async with app.state.engine.begin() as conn:
                identifier = await create_template(conn, body.team_id, body.name)
                await audit(conn, actor, body.team_id, 'prompt.create', identifier)
        except (ValueError, IntegrityError):
            raise HTTPException(400, 'Invalid prompt') from None
        return {'id': str(identifier), 'name': body.name}

    @app.post('/api/admin/prompts/{template_id}/versions')
    async def add_version(template_id: UUID, body: VersionCreate, actor=Depends(current_actor)):
        team = await template_team(template_id, actor, write=True)
        try:
            content = await app.state.cpu.run(app.state.privacy.scan, body.content)
            _, schema_sensitive = await app.state.cpu.run(app.state.privacy.structured, body.variables_schema)
            if content.found or schema_sensitive:
                raise ValueError('Sensitive prompt data')
            async with app.state.engine.begin() as conn:
                identifier, version = await create_version(conn, team, template_id, body.content,
                                                           body.variables_schema, str(actor['id']))
                await audit(conn, actor, team, 'prompt.version.create', template_id, version)
        except PromptNotFound:
            raise HTTPException(404, 'Prompt not found') from None
        except ValueError:
            raise HTTPException(400, 'Invalid prompt version') from None
        except (PrivacyUnavailable, TimeoutError):
            raise HTTPException(503, 'Privacy analysis unavailable') from None
        return {'id': str(identifier), 'version': version}

    @app.post('/api/admin/prompts/{template_id}/promote')
    async def promote_prompt(template_id: UUID, body: Promotion, actor=Depends(current_actor)):
        team = await template_team(template_id, actor, write=True)
        try:
            async with app.state.engine.begin() as conn:
                await promote(conn, team, template_id, body.version, body.label)
                await audit(conn, actor, team, 'prompt.promote', template_id, body.version)
        except PromptNotFound:
            raise HTTPException(404, 'Prompt not found') from None
        except ValueError:
            raise HTTPException(400, 'Invalid promotion') from None
        return {'version': body.version, 'label': body.label}

    @app.get('/api/admin/prompts')
    async def list_prompts(team_id: UUID, limit: int = 50, offset: int = 0, actor=Depends(current_actor)):
        require_team(actor, team_id)
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT id,name,created_at FROM prompt_templates
                WHERE team_id=:team ORDER BY created_at,id LIMIT :limit OFFSET :offset'''),
                {'team': team_id, 'limit': limit, 'offset': offset})).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.get('/api/admin/prompts/{template_id}/versions')
    async def list_versions(template_id: UUID, limit: int = 50, offset: int = 0, actor=Depends(current_actor)):
        await template_team(template_id, actor)
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT id,version,created_at FROM prompt_versions
                WHERE template_id=:id ORDER BY version LIMIT :limit OFFSET :offset'''),
                {'id': template_id, 'limit': limit, 'offset': offset})).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.get('/api/admin/prompts/{template_id}/versions/{version}')
    async def get_version(template_id: UUID, version: int, actor=Depends(current_actor)):
        await template_team(template_id, actor)
        async with app.state.engine.connect() as conn:
            row = (await conn.execute(text('''SELECT id,version,content,variables_schema,created_at
                FROM prompt_versions WHERE template_id=:id AND version=:version'''),
                {'id': template_id, 'version': version})).mappings().one_or_none()
        if row is None:
            raise HTTPException(404, 'Prompt not found')
        return dict(row)

    def validate_window(start: datetime, end: datetime):
        if start.utcoffset() is None or end.utcoffset() is None or end <= start or end - start > timedelta(days=31):
            raise HTTPException(400, 'Invalid time range')

    @app.get('/api/admin/traces')
    async def traces(team_id: UUID, start: datetime, end: datetime, limit: int = 50, offset: int = 0,
                     session_ref: str | None = None, status: int | None = None,
                     provider: str | None = None, cache: str | None = None, model: str | None = None,
                     actor=Depends(current_actor)):
        require_team(actor, team_id)
        validate_window(start, end)
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        if session_ref is not None and not valid_session_ref(session_ref):
            raise HTTPException(400, 'Invalid session reference')
        if status is not None and not 100 <= status <= 599:
            raise HTTPException(400, 'Invalid HTTP status')
        if provider is not None and provider not in ('anthropic', 'gemini', 'groq'):
            raise HTTPException(400, 'Invalid provider')
        if cache is not None and cache not in ('miss', 'exact', 'semantic', 'bypass'):
            raise HTTPException(400, 'Invalid cache kind')
        if model is not None and (not model.strip() or len(model) > 128):
            raise HTTPException(400, 'Invalid model')
        filters = ''
        params = {'team': team_id, 'start': start, 'end': end, 'limit': limit, 'offset': offset}
        for name, column, value in (('session_ref', 'session_ref', session_ref),
                                    ('status', 'http_status', status),
                                    ('provider', 'provider', provider),
                                    ('cache', 'cache_kind', cache),
                                    ('model', 'requested_model', model)):
            if value is not None:
                filters += f' AND {column}=:{name}'
                params[name] = value
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT request_id,http_status,provider,cache_kind,
                fallback_count,latency_ms,ttft_ms,upstream_http_wait_ms,residual_elapsed_ms,
                outcome,requested_model,prompt_version,privacy_detected,guardrail,guardrail_reason,cache_eligible,
                session_ref,started_at,finished_at FROM request_traces
                WHERE team_id=:team AND started_at>=:start AND started_at<:end''' + filters + '''
                ORDER BY started_at DESC,request_id LIMIT :limit OFFSET :offset'''),
                params)).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.get('/api/admin/traces/{request_id}')
    async def trace(request_id: UUID, team_id: UUID, actor=Depends(current_actor)):
        require_team(actor, team_id)
        async with app.state.engine.connect() as conn:
            row = (await conn.execute(text('''SELECT request_id,http_status,provider,cache_kind,
                fallback_count,latency_ms,ttft_ms,upstream_http_wait_ms,residual_elapsed_ms,
                outcome,requested_model,prompt_version,privacy_detected,guardrail,guardrail_reason,cache_eligible,
                session_ref,started_at,finished_at FROM request_traces
                WHERE team_id=:team AND request_id=:id'''),
                {'team': team_id, 'id': request_id})).mappings().one_or_none()
            if row is None:
                raise HTTPException(404, 'Trace not found')
            attempts = (await conn.execute(text('''SELECT a.ordinal,a.status,a.actual_model,a.error_class,a.attempt_elapsed_ms,
                a.price_snapshot->>'model' AS requested_model,a.price_snapshot->>'provider' AS provider,
                a.price_snapshot->>'attempt_kind' AS attempt_kind,a.price_snapshot->>'policy_version' AS policy_version,
                a.price_snapshot->>'catalog_version' AS catalog_version,
                a.reported_usage->>'prompt_tokens' AS prompt_tokens,
                a.reported_usage->>'completion_tokens' AS completion_tokens,
                l.charge_tokens,l.charge_inr,l.source,a.created_at,a.updated_at
                FROM usage_attempts a LEFT JOIN usage_ledger l ON l.attempt_id=a.id
                WHERE a.team_id=:team AND a.request_id=:id ORDER BY a.ordinal'''),
                {'team': team_id, 'id': request_id})).mappings().all()
            spans = (await conn.execute(text('''SELECT s.stage,s.start_offset_ms,s.duration_ms
                FROM trace_spans s JOIN request_traces t ON t.event_id=s.event_id
                WHERE t.team_id=:team AND t.request_id=:id ORDER BY s.ordinal'''),
                {'team': team_id, 'id': request_id})).mappings().all()
        return {**dict(row), 'attempts': [dict(attempt) for attempt in attempts],
                'spans': [dict(span) for span in spans]}

    @app.get('/api/admin/sessions/{session_ref}')
    async def session_summary(session_ref: str, team_id: UUID, actor=Depends(current_actor)):
        require_team(actor, team_id)
        if not valid_session_ref(session_ref):
            raise HTTPException(400, 'Invalid session reference')
        async with app.state.engine.connect() as conn:
            row = (await conn.execute(text('''WITH traces AS (
                SELECT * FROM request_traces WHERE team_id=:team AND session_ref=:session_ref
            ), attempts AS (
                SELECT a.*, l.id AS ledger_id, l.charge_inr, l.charge_tokens
                FROM usage_attempts a
                LEFT JOIN traces t ON t.request_id=a.request_id
                LEFT JOIN usage_ledger l ON l.attempt_id=a.id
                WHERE a.team_id=:team AND
                    (a.session_ref=:session_ref OR (a.session_ref IS NULL AND t.request_id IS NOT NULL))
            ), request_ids AS (
                SELECT request_id FROM traces UNION SELECT request_id FROM attempts WHERE request_id IS NOT NULL
            ), synthetic AS (
                SELECT id FROM mock_sessions WHERE team_id=:team AND session_ref=:session_ref
            )
            SELECT
                (SELECT count(*) FROM request_ids) AS requests,
                (SELECT count(*) FROM traces) AS recorded_traces,
                (SELECT count(*) FROM request_ids r WHERE NOT EXISTS
                    (SELECT 1 FROM traces t WHERE t.request_id=r.request_id)) AS requests_missing_traces,
                (SELECT count(*) FROM traces WHERE http_status<400 AND outcome='success') AS successful_requests,
                (SELECT count(*) FROM traces
                    WHERE http_status>=400 OR outcome IN ('http_error','stream_error','cancelled')) AS errors,
                (SELECT count(*) FROM attempts) AS attempts,
                (SELECT count(*) FROM attempts WHERE status NOT IN ('SETTLED','RELEASED') OR
                    (status='SETTLED' AND (ledger_id IS NULL OR charge_inr IS NULL OR charge_tokens IS NULL)))
                    AS unsettled_attempts,
                (SELECT COALESCE(sum(charge_inr),0)::text FROM attempts) AS settled_cost_inr,
                EXISTS(SELECT 1 FROM synthetic) AS synthetic_session,
                CASE WHEN EXISTS(SELECT 1 FROM synthetic) THEN
                    (SELECT count(*) FROM mock_refunds r JOIN synthetic s ON s.id=r.session_id)
                    ELSE NULL END AS confirmed_refunds'''),
                {'team': team_id, 'session_ref': session_ref})).mappings().one()
        if row['requests'] == 0 and not row['synthetic_session']:
            raise HTTPException(404, 'Session not found')
        known_average = (Decimal(row['settled_cost_inr']) / row['confirmed_refunds']
                         if row['confirmed_refunds'] else None)
        return {'session_ref': session_ref, **dict(row),
                'known_cost_per_refund_inr': str(known_average) if known_average is not None else None}

    @app.get('/api/admin/sessions/{session_ref}/attempts')
    async def session_attempts(session_ref: str, team_id: UUID, limit: int = 50, offset: int = 0,
                               actor=Depends(current_actor)):
        require_team(actor, team_id)
        if not valid_session_ref(session_ref):
            raise HTTPException(400, 'Invalid session reference')
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT a.id,a.request_id,a.ordinal,a.status,a.actual_model,
                a.price_snapshot->>'provider' AS provider, a.created_at, l.charge_inr,l.charge_tokens,
                (t.request_id IS NOT NULL) AS trace_available
                FROM usage_attempts a
                LEFT JOIN request_traces t ON t.team_id=a.team_id AND t.request_id=a.request_id
                LEFT JOIN usage_ledger l ON l.attempt_id=a.id
                WHERE a.team_id=:team AND
                    (a.session_ref=:session_ref OR (a.session_ref IS NULL AND t.session_ref=:session_ref))
                ORDER BY a.created_at DESC,a.id LIMIT :limit OFFSET :offset'''),
                {'team': team_id, 'session_ref': session_ref, 'limit': limit, 'offset': offset})).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.get('/api/admin/metrics')
    async def metrics(team_id: UUID, start: datetime, end: datetime, actor=Depends(current_actor)):
        require_team(actor, team_id)
        validate_window(start, end)
        params = {'team': team_id, 'start': start, 'end': end}
        async with app.state.engine.connect() as conn:
            counts = (await conn.execute(text('''SELECT count(*) AS requests,
                count(*) FILTER (WHERE http_status>=400 OR outcome IN ('stream_error','cancelled')) AS errors,
                count(*) FILTER (WHERE cache_kind IN ('exact','semantic')) AS cache_hits,
                count(*) FILTER (WHERE cache_eligible IS TRUE) AS cache_eligible,
                count(*) FILTER (WHERE cache_eligible IS TRUE AND cache_kind IN ('exact','semantic')) AS eligible_cache_hits,
                count(*) FILTER (WHERE cache_eligible IS NULL) AS cache_eligibility_unknown,
                count(*) FILTER (WHERE fallback_count > 0) AS fallbacks,
                count(*) FILTER (WHERE privacy_detected IS TRUE) AS privacy_detected,
                count(*) FILTER (WHERE guardrail='blocked_topic') AS blocked_topics,
                count(*) FILTER (WHERE guardrail='privacy_unavailable') AS privacy_unavailable,
                percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_ms,
                percentile_cont(0.5) WITHIN GROUP (ORDER BY ttft_ms) AS ttft_p50_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY ttft_ms) AS ttft_p95_ms,
                percentile_cont(0.5) WITHIN GROUP (ORDER BY residual_elapsed_ms) AS residual_p50_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY residual_elapsed_ms) AS residual_p95_ms
                FROM request_traces WHERE team_id=:team AND started_at>=:start AND started_at<:end'''),
                params)).mappings().one()
            spend = (await conn.execute(text('''SELECT COALESCE(sum(l.charge_inr),0) FROM usage_ledger l
                JOIN usage_attempts a ON a.id=l.attempt_id
                WHERE l.team_id=:team AND a.created_at>=:start AND a.created_at<:end'''), params)).scalar_one()
        summary = dict(counts)
        total = summary['requests']
        summary['error_rate'] = summary['errors'] / total if total else None
        summary['fallback_rate'] = summary['fallbacks'] / total if total else None
        summary['guardrail_rate'] = ((summary['blocked_topics'] + summary['privacy_unavailable']) / total
                                     if total else None)
        summary['cache_hit_rate_eligible'] = (summary['eligible_cache_hits'] / summary['cache_eligible']
                                               if summary['cache_eligible'] else None)
        return {**summary, 'spend_inr': str(spend), 'spend_time_basis': 'attempt_created_at',
                'trace_delivery': 'best_effort',
                'residual_timing': 'elapsed minus upstream HTTP awaits; includes backpressure and excludes HTTP client processing within those awaits'}

    @app.get('/api/admin/metrics/breakdown')
    async def metrics_breakdown(team_id: UUID, start: datetime, end: datetime, actor=Depends(current_actor)):
        require_team(actor, team_id)
        validate_window(start, end)
        bucket_seconds = (end - start).total_seconds() / 24
        params = {'team': team_id, 'start': start, 'end': end, 'bucket_seconds': bucket_seconds}
        async with app.state.engine.connect() as conn:
            buckets = (await conn.execute(text('''SELECT
                LEAST(23, GREATEST(0, floor(extract(epoch FROM (started_at - :start)) / :bucket_seconds)::integer)) AS bucket,
                count(*) AS requests,
                count(*) FILTER (WHERE http_status>=400 OR outcome IN ('stream_error','cancelled')) AS errors
                FROM request_traces WHERE team_id=:team AND started_at>=:start AND started_at<:end
                GROUP BY bucket ORDER BY bucket'''), params)).mappings().all()
            models = (await conn.execute(text('''SELECT requested_model,
                count(*) AS requests,
                count(*) FILTER (WHERE http_status>=400 OR outcome IN ('stream_error','cancelled')) AS errors,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_ms
                FROM request_traces WHERE team_id=:team AND started_at>=:start AND started_at<:end
                GROUP BY requested_model ORDER BY requests DESC, requested_model LIMIT 50'''), params)).mappings().all()
            spend = (await conn.execute(text('''SELECT a.actual_model, sum(l.charge_inr)::text AS spend_inr
                FROM usage_attempts a JOIN usage_ledger l ON l.attempt_id=a.id
                WHERE a.team_id=:team AND l.team_id=:team AND a.created_at>=:start AND a.created_at<:end
                GROUP BY a.actual_model ORDER BY sum(l.charge_inr) DESC, a.actual_model LIMIT 50'''),
                params)).mappings().all()
        by_bucket = {row['bucket']: row for row in buckets}
        series = []
        for index in range(24):
            row = by_bucket.get(index)
            requests = row['requests'] if row else 0
            errors = row['errors'] if row else 0
            series.append({'start': (start + timedelta(seconds=index * bucket_seconds)).isoformat(),
                           'requests': requests, 'errors': errors,
                           'error_rate': errors / requests if requests else None})
        return {'series': series, 'models': [dict(row) for row in models],
                'spend_by_actual_model': [dict(row) for row in spend],
                'spend_time_basis': 'attempt_created_at', 'trace_delivery': 'best_effort'}

    @app.get('/api/admin/health/providers')
    async def provider_health(actor=Depends(current_actor)):
        async with app.state.engine.connect() as conn:
            models = (await conn.execute(text('''SELECT id,provider,enabled,latency_ewma_ms,
                latency_samples,latency_observed_at,stream_ttft_ewma_ms,stream_ttft_samples,stream_ttft_observed_at
                FROM models ORDER BY id LIMIT 200'''))).mappings().all()
        states = []
        try:
            async with asyncio.timeout(3):
                async with app.state.redis.pipeline(transaction=False) as pipe:
                    for model in models:
                        pipe.hget(f"tomato:breaker:provider:{model['provider']}:{model['id']}", 'state')
                    states = await pipe.execute()
        except Exception:
            states = [None] * len(models)
            available = False
        else:
            available = True
        items = []
        for model, value in zip(models, states):
            state = value.decode('ascii', 'replace') if isinstance(value, bytes) else value
            items.append({**dict(model), 'breaker': (state or 'closed') if available else 'unknown'})
        return {'items': items, 'redis_available': available}

    @app.get('/api/admin/health/traces')
    async def trace_health(actor=Depends(current_actor)):
        if actor['role'] != 'admin' or actor['team_id'] is not None:
            raise HTTPException(403, 'Access denied')
        try:
            async with asyncio.timeout(3):
                length = await app.state.redis.xlen('tomato:trace:stream')
                drops = await app.state.redis.get('tomato:trace:stream:drops')
                dlq_length = await app.state.redis.xlen('tomato:trace:stream:dlq')
                dlq_drops = await app.state.redis.get('tomato:trace:stream:dlq:drops')
                try:
                    groups = await app.state.redis.xinfo_groups('tomato:trace:stream')
                except redis.ResponseError:
                    groups = []
        except Exception:
            raise HTTPException(503, 'Trace queue unavailable') from None
        return {'stream_length': length, 'reported_drops': int(drops or 0),
                'dlq_length': dlq_length, 'dlq_dropped_notices': int(dlq_drops or 0),
                'groups': [{'name': item.get(b'name', item.get('name')).decode() if isinstance(item.get(b'name', item.get('name')), bytes)
                            else item.get(b'name', item.get('name')),
                            'pending': item.get(b'pending', item.get('pending', 0)),
                            'lag': item.get(b'lag', item.get('lag'))} for item in groups]}

    @app.get('/metrics')
    async def prometheus_metrics(actor=Depends(current_actor)):
        if actor['role'] != 'admin' or actor['team_id'] is not None:
            raise HTTPException(403, 'Access denied')
        async with app.state.engine.connect() as conn:
            traces = (await conn.execute(text('''SELECT count(*) AS requests,
                count(*) FILTER (WHERE http_status>=400 OR outcome IN ('stream_error','cancelled')) AS errors
                FROM request_traces'''))).mappings().one()
            spend = await conn.execute(text('SELECT COALESCE(sum(charge_inr),0) FROM usage_ledger'))
            unsettled = (await conn.execute(text('''SELECT count(*) FROM usage_attempts
                WHERE status IN ('PREPARED','POSSIBLY_SENT','UNKNOWN')'''))).scalar_one()
        try:
            async with asyncio.timeout(3):
                trace_queue = await app.state.redis.xlen('tomato:trace:stream')
                trace_dlq = await app.state.redis.xlen('tomato:trace:stream:dlq')
        except (TimeoutError, redis.RedisError):
            raise HTTPException(503, 'Metrics unavailable') from None
        settled_inr = format(spend.scalar_one(), 'f')
        body = '\n'.join((
            '# HELP tomato_request_traces_retained Number of retained request traces.',
            '# TYPE tomato_request_traces_retained gauge',
            f'tomato_request_traces_retained {traces["requests"]}',
            '# HELP tomato_request_trace_errors_retained Number of retained traces with errors.',
            '# TYPE tomato_request_trace_errors_retained gauge',
            f'tomato_request_trace_errors_retained {traces["errors"]}',
            '# HELP tomato_usage_ledger_settled_inr Total settled usage charge in INR.',
            '# TYPE tomato_usage_ledger_settled_inr gauge',
            f'tomato_usage_ledger_settled_inr {settled_inr}',
            '# HELP tomato_usage_attempts_unsettled Number of attempts pending settlement or review.',
            '# TYPE tomato_usage_attempts_unsettled gauge',
            f'tomato_usage_attempts_unsettled {unsettled}',
            '# HELP tomato_trace_stream_length Current trace stream length.',
            '# TYPE tomato_trace_stream_length gauge',
            f'tomato_trace_stream_length {trace_queue}',
            '# HELP tomato_trace_dlq_length Current trace dead-letter stream length.',
            '# TYPE tomato_trace_dlq_length gauge',
            f'tomato_trace_dlq_length {trace_dlq}',
            '',
        ))
        return Response(body, media_type='text/plain; version=0.0.4; charset=utf-8')

    @app.post('/api/admin/eval/datasets')
    async def add_dataset(body: DatasetCreate, actor=Depends(current_actor)):
        require_team(actor, body.team_id, write=True)
        cases = [case.model_dump() for case in body.cases]
        try:
            if sensitive_identifier(body.name):
                raise ValueError()
            _, found = await app.state.cpu.run(app.state.privacy.structured, cases, timeout=15)
            if found:
                raise ValueError()
            async with app.state.engine.begin() as conn:
                identifier, version = await create_dataset(conn, body.team_id, body.name, cases)
                await audit(conn, actor, body.team_id, 'eval.dataset.create', identifier, version)
        except (ValueError, TypeError, EvaluationNotFound):
            raise HTTPException(400, 'Invalid evaluation dataset') from None
        except (PrivacyUnavailable, TimeoutError):
            raise HTTPException(503, 'Privacy analysis unavailable') from None
        return {'id': str(identifier), 'version': version, 'case_count': len(cases)}

    @app.get('/api/admin/eval/datasets')
    async def datasets(team_id: UUID, limit: int = 50, offset: int = 0, actor=Depends(current_actor)):
        require_team(actor, team_id)
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT id,name,version,created_at FROM eval_datasets
                WHERE team_id=:team ORDER BY created_at DESC,id LIMIT :limit OFFSET :offset'''),
                {'team': team_id, 'limit': limit, 'offset': offset})).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.post('/api/admin/eval/runs', status_code=202)
    async def add_run(body: RunCreate, actor=Depends(current_actor)):
        team = await owned_team('dataset', body.dataset_version_id, actor, write=True)
        try:
            async with app.state.engine.begin() as conn:
                identifier, count = await create_run(conn, team, body.dataset_version_id,
                                                     body.prompt_version_ids, body.model_ids)
                await audit(conn, actor, team, 'eval.run.create', identifier)
        except EvaluationNotFound:
            raise HTTPException(404, 'Evaluation resource not found') from None
        except ValueError:
            raise HTTPException(400, 'Invalid evaluation run') from None
        # Durable database rows are authoritative if notification fails.
        try:
            async with asyncio.timeout(0.5):
                await app.state.redis.xadd('tomato:eval:stream', {'run_id': str(identifier)})
        except Exception:
            pass
        return {'run_id': str(identifier), 'total_cases': count, 'status': 'PENDING'}

    @app.get('/api/admin/eval/runs')
    async def list_runs(team_id: UUID, limit: int = 50, offset: int = 0, actor=Depends(current_actor)):
        require_team(actor, team_id)
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT id,dataset_id,status,created_at,finished_at
                FROM eval_runs WHERE team_id=:team ORDER BY created_at DESC,id LIMIT :limit OFFSET :offset'''),
                {'team': team_id, 'limit': limit, 'offset': offset})).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.get('/api/admin/teams/{team_id}/usage-review')
    async def usage_review(team_id: UUID, limit: int = 50, offset: int = 0, actor=Depends(current_actor)):
        require_team(actor, team_id, write=True)
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT a.id,a.request_id,a.status,a.created_at,a.actual_model,
                a.reserved_tokens,a.reserved_inr,a.reservation_exceeded,
                (a.reservation_exceeded AND NOT EXISTS (
                    SELECT 1 FROM financial_reviews r
                    WHERE r.attempt_id=a.id AND r.action='acknowledged_discrepancy'
                )) AS needs_discrepancy_review,
                (a.status='SETTLED' AND (l.id IS NULL OR l.charge_inr IS NULL OR l.charge_tokens IS NULL))
                    AS missing_settlement
                FROM usage_attempts a LEFT JOIN usage_ledger l ON l.attempt_id=a.id
                WHERE a.team_id=:team AND (
                    a.status IN ('UNKNOWN','POSSIBLY_SENT')
                    OR (a.status='SETTLED' AND (l.id IS NULL OR l.charge_inr IS NULL OR l.charge_tokens IS NULL))
                    OR (a.reservation_exceeded AND NOT EXISTS (
                        SELECT 1 FROM financial_reviews r
                        WHERE r.attempt_id=a.id AND r.action='acknowledged_discrepancy'
                    ))
                )
                ORDER BY a.created_at DESC,a.id LIMIT :limit OFFSET :offset'''),
                {'team': team_id, 'limit': limit, 'offset': offset})).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.get('/api/admin/eval/runs/{run_id}')
    async def get_run(run_id: UUID, actor=Depends(current_actor)):
        team = await owned_team('run', run_id, actor)
        async with app.state.engine.connect() as conn:
            run = (await conn.execute(text('SELECT id,dataset_id,status,created_at,finished_at FROM eval_runs WHERE id=:id'),
                                      {'id': run_id})).mappings().one()
            stats = (await conn.execute(text('''SELECT count(*) AS total,
                count(*) FILTER (WHERE status='COMPLETED') AS completed,
                count(*) FILTER (WHERE status IN ('FAILED','INTERRUPTED')) AS failed
                FROM eval_results WHERE run_id=:id'''), {'id': run_id})).mappings().one()
            experiments = (await conn.execute(text('''SELECT prompt_version_id,model_id,count(*) AS total,
                count(*) FILTER (WHERE status='COMPLETED') AS completed,
                count(*) FILTER (WHERE status IN ('FAILED','INTERRUPTED')) AS failed,
                count(*) FILTER (WHERE status IN ('COMPLETED','FAILED','INTERRUPTED')) AS finished,
                count(*) FILTER (WHERE status='COMPLETED' AND score->>'correct'='true') AS correct,
                array_agg(DISTINCT COALESCE(generation_conditions->>'temperature','provider_default'))
                    FILTER (WHERE generation_conditions IS NOT NULL) AS sampling_conditions,
                avg(latency_ms) AS mean_latency_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_latency_ms,
                sum(cost_inr) AS known_cost_inr,
                count(*) FILTER (WHERE status IN ('COMPLETED','FAILED','INTERRUPTED')
                    AND (usage_source IS NULL OR usage_source='unknown')) AS unknown_usage
                FROM eval_results WHERE run_id=:id GROUP BY prompt_version_id,model_id
                ORDER BY prompt_version_id,model_id'''), {'id': run_id})).mappings().all()
        reports = []
        for row in experiments:
            result = dict(row)
            result['accuracy'] = (result['correct'] / result['total'] if result['finished'] == result['total'] else None)
            known_cost = result['known_cost_inr']
            result['cost_per_attempt_inr'] = (known_cost / result['finished'] if known_cost is not None
                and result['finished'] and not result['unknown_usage'] else None)
            result['cost_per_completed_inr'] = (known_cost / result['completed'] if known_cost is not None
                and result['completed'] and not result['unknown_usage'] else None)
            reports.append(result)
        try:
            worker = await app.state.redis.get(f'tomato:eval:worker:{team}:{run_id}')
            worker_status = 'recent' if worker else 'not_seen'
        except (RedisError, OSError, TimeoutError):
            logger.warning('Evaluation worker status unavailable')
            worker_status = 'unknown'
        return {**dict(run), **dict(stats), 'experiments': reports, 'worker_status': worker_status}

    @app.get('/api/admin/eval/runs/{run_id}/results')
    async def get_results(run_id: UUID, limit: int = 50, offset: int = 0, actor=Depends(current_actor)):
        await owned_team('run', run_id, actor)
        if not 1 <= limit <= 200 or offset < 0:
            raise HTTPException(400, 'Invalid pagination')
        async with app.state.engine.connect() as conn:
            rows = (await conn.execute(text('''SELECT id,case_id,prompt_version_id,model_id,status,score,
                generation_conditions,latency_ms,cost_inr,usage_source,request_id FROM eval_results WHERE run_id=:id
                ORDER BY case_id,prompt_version_id,model_id LIMIT :limit OFFSET :offset'''),
                {'id': run_id, 'limit': limit, 'offset': offset})).mappings().all()
        return {'items': [dict(row) for row in rows]}

    @app.post('/api/admin/eval/runs/{run_id}/approve')
    async def approve_score(run_id: UUID, body: ScoreApproval, actor=Depends(current_actor)):
        team = await owned_team('run', run_id, actor, write=True)
        async with app.state.engine.begin() as conn:
            run = (await conn.execute(text('''SELECT r.status,d.name FROM eval_runs r
                JOIN eval_datasets d ON d.id=r.dataset_id WHERE r.id=:id AND r.team_id=:team FOR UPDATE OF r'''),
                {'id': run_id, 'team': team})).mappings().one_or_none()
            if not run or run['status'] not in ('COMPLETED', 'PARTIAL') or body.task != run['name']:
                raise HTTPException(400, 'Evaluation is not eligible for approval')
            result = (await conn.execute(text('''SELECT count(*) AS total,
                count(*) FILTER (WHERE status='COMPLETED' AND score->>'correct'='true') AS correct,
                count(*) FILTER (WHERE status IN ('PENDING','RUNNING')) AS pending
                FROM eval_results WHERE run_id=:run AND prompt_version_id=:prompt AND model_id=:model'''),
                {'run': run_id, 'prompt': body.prompt_version_id, 'model': body.model_id})).mappings().one()
            if not result['total'] or result['pending']:
                raise HTTPException(400, 'Evaluation is not eligible for approval')
            score = (Decimal(result['correct']) / Decimal(result['total'])).quantize(Decimal('0.000000001'))
            await conn.execute(text('''INSERT INTO approved_model_scores
                (id,team_id,task,prompt_version_id,model_id,run_id,score,approved_at)
                VALUES (:id,:team,:task,:prompt,:model,:run,:score,CURRENT_TIMESTAMP)'''),
                {'id': uuid4(), 'team': team, 'task': body.task, 'prompt': body.prompt_version_id,
                 'model': body.model_id, 'run': run_id, 'score': score})
            await audit(conn, actor, team, 'eval.score.approve', run_id)
        return {'score': str(score), 'correct': result['correct'], 'total': result['total']}

    return app


app = create_app()
