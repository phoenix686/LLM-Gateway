"""Admission, routing and per-attempt accounting for gateway requests.

Callers hand ownership of the admission guard to an opened stream until the
stream is finished or cancelled. Financial records are always settled or left
conservatively reserved before another upstream attempt begins.
"""
import asyncio
from packages.common.timing import trace_stage
import hashlib
import os
import secrets
import anyio
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .admission import (FinancialAdmissionPaused, acquire_lease, breaker_admit, breaker_complete, breaker_abandon,
                        consume_rate_limit, release_lease, renew_lease)
from .budgets import (BudgetExceeded, InvalidAttempt, hold_uncertain_usage, mark_possibly_sent,
                      mark_unknown, reserve_attempt, settle_attempt)
from .catalog import RoutingRequest, conservative_input_tokens, resolve_routing, load_price_tiers, price_for_tokens
from .pricing import amount_inr, amount_inr_categories, ensure_periods, reservation_rates
from .providers import ProviderError
from .resilience import retry_delay
from .tool_origins import InvalidToolOrigin, record_tool_origins, resolve_tool_origin


class AdmissionRejected(Exception):
    def __init__(self, status, code, message, *, retry_after=None):
        self.status, self.code, self.message = status, code, message
        self.retry_after = retry_after
        super().__init__(message)


def configured_limit(name, default):
    try:
        value = int(os.getenv(name, default))
        if value < 1:
            raise ValueError
        return value
    except ValueError:
        raise AdmissionRejected(503, "dependency_unavailable", "Admission configuration unavailable") from None


async def finalise_safely(coroutine):
    """Complete settlement and release even if the caller is cancelled."""
    task = asyncio.create_task(coroutine)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


async def run_guarded(awaitable, deadline, *leases):
    """Cancel upstream work if a shared capacity lease is lost or the deadline expires."""
    if any(lease.lost.is_set() for lease in leases):
        if hasattr(awaitable, "close"):
            awaitable.close()
        raise AdmissionRejected(503, "dependency_unavailable", "Admission authority unavailable")
    operation = asyncio.create_task(awaitable)
    watchers = [asyncio.create_task(lease.lost.wait()) for lease in leases]
    try:
        async with asyncio.timeout_at(deadline):
            completed, _ = await asyncio.wait([operation, *watchers], return_when=asyncio.FIRST_COMPLETED)
            if any(watcher in completed and watcher.result() for watcher in watchers):
                raise AdmissionRejected(503, "dependency_unavailable", "Admission authority unavailable")
            return await operation
    finally:
        for task in [operation, *watchers]:
            if not task.done():
                task.cancel()
        await asyncio.gather(operation, *watchers, return_exceptions=True)


async def enforce_rate(app, *, key_id, rpm, namespace):
    key = f"{namespace}:rpm:{key_id}"
    if not await consume_rate_limit(app.state.redis, key, rpm):
        ttl_ms = await app.state.redis.pttl(key)
        retry_after = max(1, (ttl_ms + 999) // 1000) if ttl_ms > 0 else None
        raise AdmissionRejected(429, "rate_limit_exceeded", "Rate limit exceeded", retry_after=retry_after)


class LeaseSet:
    def __init__(self, redis, *, ttl_ms=90000):
        self.redis = redis
        self.ttl_ms = ttl_ms
        self.owned = []
        self.renewal = None
        self.lost = asyncio.Event()

    async def add(self, key, limit, *, pause_key=None):
        owner = secrets.token_urlsafe(24)
        operation = asyncio.create_task(acquire_lease(self.redis, key, limit, None, self.ttl_ms,
                                                      owner=owner, pause_key=pause_key))
        try:
            owner = await asyncio.shield(operation)
        except asyncio.CancelledError:
            try:
                acquired = await operation
                if acquired:
                    await release_lease(self.redis, key, acquired)
            except RedisError:
                # Any unknown acquisition expires automatically.
                pass
            raise
        if owner is None:
            return False
        self.owned.append((key, owner))
        if self.renewal is None:
            self.renewal = asyncio.create_task(self._renew())
        return True

    async def _renew(self):
        try:
            while True:
                await asyncio.sleep(self.ttl_ms / 3000)
                for key, owner in list(self.owned):
                    if not await renew_lease(self.redis, key, owner, None, self.ttl_ms):
                        self.lost.set()
                        return
        except asyncio.CancelledError:
            raise
        except RedisError:
            self.lost.set()

    async def close(self):
        if self.renewal:
            self.renewal.cancel()
            try:
                await self.renewal
            except asyncio.CancelledError:
                pass
        for key, owner in reversed(self.owned):
            try:
                await release_lease(self.redis, key, owner)
            except RedisError:
                # Expiring owner tokens prevent a failed release from becoming permanent.
                pass
        self.owned.clear()


@dataclass
class RequestContext:
    app: object
    team_id: object
    body: dict
    routing: object
    request: RoutingRequest
    deadline: float
    leases: LeaseSet
    namespace: str
    chaos: str | None
    global_limit: Decimal
    global_token_limit: int
    request_id: UUID
    price_as_of: datetime
    price_tiers: dict
    session_ref: str | None = None
    attempt_ordinal: int = 0
    service_purpose: str = 'interactive'
    initial_model_id: str | None = None
    repairing: bool = False
    single_attempt: bool = False


async def admit(app, *, team_id, key_id, rpm, body, chaos, namespace, request_id, service_purpose='interactive',
                policy_version=None, session_ref=None, single_attempt=False):
    if app.state.financial_paused or await app.state.redis.get(f"{namespace}:accounting:paused"):
        raise AdmissionRejected(503, "dependency_unavailable", "Financial reconciliation required")
    now = asyncio.get_running_loop().time()
    price_as_of = datetime.now(timezone.utc)
    request = RoutingRequest(
        input_tokens=conservative_input_tokens(body),
        output_tokens=body.get("max_completion_tokens") or body.get("max_tokens") or 1024,
        stream=body.get("stream", False), tools=bool(body.get("tools")),
        sampling=body.get("temperature") is not None or body.get("top_p") is not None)
    body["max_tokens"] = request.output_tokens
    body.pop("max_completion_tokens", None)
    async with app.state.engine.connect() as connection:
        await connection.execution_options(isolation_level="REPEATABLE READ")
        origin = await resolve_tool_origin(connection, team_id=team_id, messages=body["messages"])
        requested_model = body["model"]
        if origin:
            known = (await connection.execute(text("SELECT id FROM models WHERE id=:id"),
                                             {"id": requested_model})).scalar_one_or_none()
            if known and known != origin[0]:
                raise InvalidToolOrigin("Tool history belongs to another model")
            requested_model = origin[0]
        routing = await resolve_routing(connection, team_id=team_id,
                    requested_model=requested_model, request=request,
                    configured_models=set(app.state.providers),
                    configured_providers=set(app.state.provider_clients),
                    synthetic=app.state.synthetic_catalog, as_of=price_as_of, policy_version=policy_version)
        if service_purpose in ('evaluation', 'shadow'):
            if not routing.models or routing.models[0].candidate.model_id != body['model']:
                raise AdmissionRejected(400, 'invalid_request_error', 'Service requests require an explicit eligible model')
            routing = replace(routing, models=routing.models[:1], fallback_enabled=False)
        if origin:
            pinned = replace(routing.models[0], native_model=origin[1])
            routing = replace(routing, models=(pinned,))
        price_tiers = await load_price_tiers(connection,
            model_ids={model.candidate.model_id for model in routing.models},
            as_of=price_as_of, synthetic=app.state.synthetic_catalog)
    if any(message.get("tool_calls") or message.get("role") == "tool" for message in body["messages"]):
        # Provider-specific tool history cannot safely be replayed across providers.
        routing = type(routing)(routing.models[:1], routing.strategy, False, routing.policy_version,
                                routing.fx_id, routing.fx_version, routing.fx_rate, routing.fx_source)
    try:
        global_limit = Decimal(os.environ.get("GLOBAL_BUDGET_INR", "500"))
        global_tokens = int(os.environ.get("GLOBAL_TOKEN_BUDGET", "100000000"))
    except (InvalidOperation, ValueError):
        raise AdmissionRejected(503, "dependency_unavailable", "Budget configuration unavailable") from None
    if not global_limit.is_finite() or global_limit < 0 or global_tokens < 0:
        raise AdmissionRejected(503, "dependency_unavailable", "Budget configuration unavailable")
    leases = LeaseSet(app.state.redis)
    try:
        global_capacity = configured_limit("GATEWAY_MAX_INFLIGHT", "100")
        if service_purpose in ('evaluation', 'shadow'):
            headroom = configured_limit('SERVICE_PRODUCTION_HEADROOM', '20')
            service_limit = min(configured_limit('SERVICE_MAX_INFLIGHT', '2'), global_capacity - headroom)
            if service_limit < 1 or not await leases.add(f'{namespace}:service:combined', global_capacity - headroom):
                raise AdmissionRejected(503, 'overloaded', 'Service capacity unavailable')
            if not await leases.add(f'{namespace}:service:{service_purpose}', service_limit):
                raise AdmissionRejected(503, 'overloaded', 'Service capacity unavailable')
        if not await leases.add(f"{namespace}:global", global_capacity,
                                pause_key=f"{namespace}:accounting:paused"):
            raise AdmissionRejected(503, "overloaded", "Gateway overloaded")
        if not await leases.add(f"{namespace}:team:{team_id}", configured_limit("TEAM_MAX_INFLIGHT", "20")):
            raise AdmissionRejected(429, "team_concurrency_exceeded", "Team concurrency exceeded")
    except FinancialAdmissionPaused:
        await leases.close()
        raise AdmissionRejected(503, "dependency_unavailable", "Financial reconciliation required") from None
    except BaseException:
        await leases.close()
        raise
    return RequestContext(app, team_id, body, routing, request, now + (60 if request.stream else 30),
                          leases, namespace, chaos, global_limit, global_tokens, UUID(request_id), price_as_of,
                          price_tiers, session_ref=session_ref, service_purpose=service_purpose,
                          initial_model_id=routing.models[0].candidate.model_id, single_attempt=single_attempt)


async def reserve(context, selected):
    attempt_id = uuid4()
    model = selected.candidate
    reachable_tiers = [tier for tier in context.price_tiers.get(model.model_id, ())
                       if tier['input_token_ceiling'] <= selected.price_input_ceiling]
    if not reachable_tiers:
        raise AdmissionRejected(503, "dependency_unavailable", "Price configuration unavailable")
    input_rate, output_rate = reservation_rates(reachable_tiers)
    charge = amount_inr(context.request.input_tokens, context.request.output_tokens,
                        input_rate, output_rate,
                        context.routing.fx_rate)
    context.attempt_ordinal += 1
    attempt_kind = ('repair' if context.repairing else
                    'fallback' if model.model_id != context.initial_model_id else
                    'retry' if context.attempt_ordinal > 1 else 'initial')
    snapshot = {"model": model.model_id, "provider": model.provider,
                "attempt_kind": attempt_kind,
                "catalog_version": model.catalog_version, "policy_version": context.routing.policy_version,
                "native_model_requested": selected.native_model, "input_token_ceiling": selected.price_input_ceiling,
                "price_id": selected.price_id, "price_version": selected.price_version,
                "input_usd_per_million": str(model.input_usd_per_million),
                "output_usd_per_million": str(model.output_usd_per_million),
                "reservation_input_rate":str(input_rate),"reservation_output_rate":str(output_rate),
                "cache_read_usd_per_million": str(selected.cache_read_rate) if selected.cache_read_rate is not None else None,
                "cache_write_5m_usd_per_million": str(selected.cache_write_5m_rate) if selected.cache_write_5m_rate is not None else None,
                "cache_write_1h_usd_per_million": str(selected.cache_write_1h_rate) if selected.cache_write_1h_rate is not None else None,
                "fx_id": context.routing.fx_id, "fx_version": context.routing.fx_version,
                "inr_per_usd": str(context.routing.fx_rate),
                "price_source": selected.price_source, "fx_source": context.routing.fx_source}
    async with context.app.state.engine.begin() as connection:
        global_period, team_period = await ensure_periods(
            connection, team_id=context.team_id, global_limit_inr=context.global_limit,
            global_token_limit=context.global_token_limit, now=datetime.now(timezone.utc))
        await reserve_attempt(connection, attempt_id=attempt_id, team_id=context.team_id,
                              global_period_id=global_period, team_period_id=team_period,
                              tokens=context.request.input_tokens + context.request.output_tokens,
                              amount_inr=charge, price_snapshot=snapshot,
                              request_id=context.request_id, ordinal=context.attempt_ordinal, session_ref=context.session_ref,
                              global_limit_inr=context.global_limit,
                              global_token_limit=context.global_token_limit)
        # Commit "possibly sent" before network I/O. Crashes can over-reserve, never silently refund.
        await mark_possibly_sent(connection, attempt_id)
    return attempt_id


async def settle(context, selected, attempt_id, usage, actual_model=None, error_class=None, attempt_elapsed_ms=None):
    async with context.app.state.engine.begin() as connection:
        allowed_errors = {'rate_limited', 'credential_error', 'provider_error', 'invalid_request',
                          'timeout', 'network_error', 'invalid_response', 'ignore'}
        if error_class is not None and error_class not in allowed_errors:
            error_class = 'unknown'
        await connection.execute(text("""UPDATE usage_attempts SET error_class=COALESCE(error_class,:error),
            attempt_elapsed_ms=COALESCE(attempt_elapsed_ms,:elapsed) WHERE id=:id
            AND status IN ('POSSIBLY_SENT','UNKNOWN')"""),
            {'error': error_class, 'elapsed': attempt_elapsed_ms, 'id': attempt_id})
        if not usage or usage.get("prompt_tokens") is None or usage.get("completion_tokens") is None:
            await mark_unknown(connection, attempt_id, actual_model=actual_model)
            return
        prompt, completion = usage["prompt_tokens"], usage["completion_tokens"]
        if (type(prompt) is not int or type(completion) is not int or min(prompt, completion) < 0
                or usage.get("total_tokens", prompt + completion) != prompt + completion):
            await mark_unknown(connection, attempt_id, actual_model=actual_model)
            return
        if (not context.app.state.synthetic_catalog and actual_model != selected.native_model):
            # An unverified alias can carry different pricing; never guess a charge.
            await hold_uncertain_usage(connection, attempt_id, actual_model=actual_model,
                                       reported_usage=usage, block_admission=True)
            return
        details = usage.get("prompt_tokens_details") or {}
        if prompt > selected.price_input_ceiling:
            # A provider can report more input than estimated; the selected tier is no longer authoritative.
            await hold_uncertain_usage(connection, attempt_id, actual_model=actual_model,
                                       reported_usage=usage, block_admission=True)
            return
        tier = price_for_tokens(context.price_tiers.get(selected.candidate.model_id, ()), prompt)
        if tier is None:
            await hold_uncertain_usage(connection, attempt_id, actual_model=actual_model,
                                       reported_usage=usage, block_admission=True)
            return
        cached = details.get("cached_tokens", 0)
        writes = details.get("cache_write_tokens", 0)
        write5 = details.get("cache_write_5m_tokens", 0 if not writes else None)
        write1 = details.get("cache_write_1h_tokens", 0 if not writes else None)
        counts = (cached, writes, write5, write1)
        if (any(type(value) is not int or value < 0 for value in counts)
                or cached + writes > prompt or write5 + write1 != writes
                or (cached and tier['cache_read_usd_per_million'] is None)
                or (write5 and tier['cache_write_5m_usd_per_million'] is None)
                or (write1 and tier['cache_write_1h_usd_per_million'] is None)):
            await hold_uncertain_usage(connection, attempt_id, actual_model=actual_model,
                                       reported_usage=usage, block_admission=True)
            return
        categories = [(prompt - cached - writes, tier['input_usd_per_million']),
                      (completion, tier['output_usd_per_million'])]
        for tokens, rate in ((cached, tier['cache_read_usd_per_million']),
                             (write5, tier['cache_write_5m_usd_per_million']),
                             (write1, tier['cache_write_1h_usd_per_million'])):
            if tokens:
                categories.append((tokens, rate))
        cost = amount_inr_categories(categories, context.routing.fx_rate)
        settlement_price = {"price_id":str(tier['id']),"version":tier['version'],"source":tier['source'],
            "input_token_ceiling":tier['input_token_ceiling'],
            **{name:str(tier[name]) if tier[name] is not None else None for name in
               ('input_usd_per_million','output_usd_per_million','cache_read_usd_per_million',
                'cache_write_5m_usd_per_million','cache_write_1h_usd_per_million')}}
        await settle_attempt(connection, attempt_id, actual_tokens=prompt + completion, actual_inr=cost,
                             actual_model=actual_model, reported_usage=usage, settlement_price=settlement_price)


@dataclass(frozen=True)
class AttemptHandle:
    attempt_id: UUID
    lease: LeaseSet
    provider_breaker_key: str
    provider_mode: str
    provider_owner: str | None
    credential_breaker_key: str
    credential_mode: str
    credential_owner: str | None
    credential_disabled_key: str
    started: float


async def _release_probe(context, key, mode, owner):
    if mode == "probe":
        await breaker_abandon(context.app.state.redis, key, owner, None)


async def _complete_breakers(context, acquired, category):
    if context.chaos:
        return
    provider_observation = category in ("success", "provider_error", "network_error", "timeout")
    credential_observation = category in ("success", "rate_limited")
    for key, mode, owner, observe in (
        (acquired.provider_breaker_key, acquired.provider_mode, acquired.provider_owner, provider_observation),
        (acquired.credential_breaker_key, acquired.credential_mode, acquired.credential_owner, credential_observation),
    ):
        if observe:
            await breaker_complete(context.app.state.redis, key, mode, owner, category == "success", None)
        else:
            await _release_probe(context, key, mode, owner)
    if category == "credential_error":
        # Credential identity changes when the configured secret rotates.
        await context.app.state.redis.set(acquired.credential_disabled_key, "1", ex=300)
        await context.app.state.redis.incr(f"{context.namespace}:metrics:credential_rejections")


def _adapter(context, selected):
    original = context.app.state.provider_clients[selected.candidate.provider]
    return type(original)(original.client, original.api_key, selected.native_model)


async def store_tool_calls(context, selected, actual_model, call_ids):
    if not call_ids:
        return
    async with context.app.state.engine.begin() as connection:
        await record_tool_origins(connection, team_id=context.team_id,
                                  model_id=selected.candidate.model_id,
                                  actual_model=actual_model, call_ids=call_ids)


async def record_latency(context, selected, milliseconds, *, streaming):
    """Record successful real observations; never include request-local chaos."""
    if context.chaos or context.service_purpose != 'interactive':
        return
    column = "stream_ttft_ewma_ms" if streaming else "latency_ewma_ms"
    samples = "stream_ttft_samples" if streaming else "latency_samples"
    observed_at = "stream_ttft_observed_at" if streaming else "latency_observed_at"
    value = Decimal(str(max(0.0, milliseconds))).quantize(Decimal("0.001"))
    async with context.app.state.engine.begin() as connection:
        await connection.execute(text(f"""
            UPDATE models SET {column}=CASE WHEN {samples}=0 THEN :value
                ELSE ({column} * 0.8 + :value * 0.2) END,
                {samples}={samples}+1,{observed_at}=CURRENT_TIMESTAMP
            WHERE id=:model
            """), {"value": value, "model": selected.candidate.model_id})


def _schedule(context):
    models = list(context.routing.models)
    if context.chaos:
        models = [model for model in models if model.candidate.provider != context.chaos]
    if not models:
        return []
    if context.service_purpose != 'interactive' or context.single_attempt:
        return models[:1]
    # One retry on the primary, then prefer an independent provider.
    alternate = next((model for model in models[1:]
                      if model.candidate.provider != models[0].candidate.provider), None)
    if alternate is None and len(models) > 1:
        alternate = models[1]
    return [models[0], models[0], *([alternate] if alternate else [])]


async def _acquire_attempt(context, selected):
    if (context.app.state.financial_paused or
            await context.app.state.redis.get(f"{context.namespace}:accounting:paused")):
        raise AdmissionRejected(503, "dependency_unavailable", "Financial reconciliation required")
    provider = selected.candidate.provider
    original = context.app.state.provider_clients[provider]
    fingerprint = hashlib.sha256(original.api_key.encode("utf-8")).hexdigest()[:24]
    provider_key = f"{context.namespace}:breaker:provider:{provider}:{selected.candidate.model_id}"
    credential_key = f"{context.namespace}:breaker:credential:{provider}:{fingerprint}"
    disabled_key = f"{context.namespace}:credential:disabled:{provider}:{fingerprint}"
    if await context.app.state.redis.exists(disabled_key):
        return None
    if context.chaos:
        provider_mode, provider_owner = "closed", None
        credential_mode, credential_owner = "closed", None
    else:
        provider_mode, provider_owner = await breaker_admit(context.app.state.redis, provider_key, None)
        if provider_mode == "open":
            return None
        credential_mode, credential_owner = await breaker_admit(context.app.state.redis, credential_key, None)
        if credential_mode == "open":
            await _release_probe(context, provider_key, provider_mode, provider_owner)
            return None
    lease = LeaseSet(context.app.state.redis)
    try:
        if not await lease.add(f"{context.namespace}:provider:{provider}",
                               configured_limit("PROVIDER_MAX_INFLIGHT", "60")):
            await _release_probe(context, provider_key, provider_mode, provider_owner)
            await _release_probe(context, credential_key, credential_mode, credential_owner)
            return None
        with trace_stage('budget_reserve'):
            attempt = await reserve(context, selected)
    except BaseException:
        await lease.close()
        await _release_probe(context, provider_key, provider_mode, provider_owner)
        await _release_probe(context, credential_key, credential_mode, credential_owner)
        raise
    return AttemptHandle(attempt, lease, provider_key, provider_mode, provider_owner,
                         credential_key, credential_mode, credential_owner, disabled_key,
                         asyncio.get_running_loop().time())


async def _finish_attempt(context, selected, acquired, usage, category, actual_model=None):
    try:
        try:
            with trace_stage('settlement'):
                await settle(context, selected, acquired.attempt_id, usage, actual_model,
                             error_class=None if category == 'success' else category,
                             attempt_elapsed_ms=(asyncio.get_running_loop().time()-acquired.started)*1000)
        except (SQLAlchemyError, InvalidAttempt):
            context.app.state.financial_paused = True
            try:
                await context.app.state.redis.set(f"{context.namespace}:accounting:paused", uuid4().hex)
            except RedisError:
                pass
            raise
        await _complete_breakers(context, acquired, category)
    finally:
        await acquired.lease.close()


async def complete(context, *, attempt_limit=3):
    last_failure = None
    exhausted_budget = False
    schedule = _schedule(context)
    previous = None
    initial_attempts = context.attempt_ordinal
    for ordinal, selected in enumerate(schedule):
        if context.attempt_ordinal >= 3 or context.attempt_ordinal - initial_attempts >= attempt_limit:
            break
        if context.leases.lost.is_set():
            raise AdmissionRejected(503, "dependency_unavailable", "Admission authority unavailable")
        if previous and previous[0] == selected.candidate.model_id:
            if not previous[1].retryable:
                continue
            delay = retry_delay(previous[1], 1, context.deadline - asyncio.get_running_loop().time())
            if delay is None:
                continue
            await asyncio.sleep(delay)
        if asyncio.get_running_loop().time() >= context.deadline:
            break
        try:
            acquired = await _acquire_attempt(context, selected)
        except BudgetExceeded as exc:
            exhausted_budget = exc.code
            continue
        if acquired is None:
            continue
        try:
            with trace_stage('provider_attempt'):
                response = await run_guarded(_adapter(context, selected).complete(context.body),
                                             context.deadline, context.leases, acquired.lease)
        except BaseException as exc:
            category = ("timeout" if isinstance(exc, TimeoutError) else
                        exc.failure.category if isinstance(exc, ProviderError) else "ignore")
            await finalise_safely(_finish_attempt(context, selected, acquired, None, category))
            if isinstance(exc, asyncio.CancelledError):
                raise
            if isinstance(exc, TimeoutError):
                raise AdmissionRejected(504, "deadline_exceeded", "Provider deadline exceeded") from None
            if not isinstance(exc, ProviderError):
                raise
            last_failure = exc.failure
            previous = (selected.candidate.model_id, exc.failure)
            if exc.failure.category == "invalid_request":
                raise AdmissionRejected(400, "invalid_request_error", "Provider rejected request") from None
            continue
        latency = (asyncio.get_running_loop().time() - acquired.started) * 1000
        await finalise_safely(_finish_attempt(context, selected, acquired, response.get("usage"), "success",
                                              actual_model=response.get("model")))
        calls = [call["id"] for choice in response["choices"]
                 for call in (choice["message"].get("tool_calls") or [])]
        await store_tool_calls(context, selected, response["model"], calls)
        await record_latency(context, selected, latency, streaming=False)
        return selected, response
    if exhausted_budget and last_failure is None:
        message = "Token budget exceeded" if exhausted_budget == "token_budget_exceeded" else "Team budget exceeded"
        raise AdmissionRejected(429, exhausted_budget, message)
    if last_failure and last_failure.category == "timeout":
        raise AdmissionRejected(504, "deadline_exceeded", "Provider deadline exceeded")
    raise AdmissionRejected(503, "provider_unavailable", "Provider unavailable")


@dataclass
class OpenedStream:
    context: RequestContext
    selected: object
    acquired: tuple
    upstream: object
    prefetched: list
    actual_model: str
    ttft_ms: float
    schedule_index: int

    async def events(self):
        usage = None
        tool_ids = {}
        success = False
        failure_category = "ignore"
        try:
            async with asyncio.timeout_at(self.context.deadline):
                for event in self.prefetched:
                    if event[2] is not None:
                        usage = event[2]
                    for call in event[0].get("tool_calls", []):
                        if call.get("id"):
                            tool_ids[call["index"]] = call["id"]
                    yield event
                while True:
                    try:
                        delta, finish, current_usage = await run_guarded(
                            anext(self.upstream), self.context.deadline, self.context.leases, self.acquired.lease)
                    except StopAsyncIteration:
                        break
                    delta = dict(delta)
                    model = delta.pop("_provider_model", None)
                    if model and model != self.actual_model:
                        raise ProviderError("Provider model changed during stream")
                    if current_usage is not None:
                        usage = current_usage
                    for call in delta.get("tool_calls", []):
                        if call.get("id"):
                            if call["index"] in tool_ids and tool_ids[call["index"]] != call["id"]:
                                raise ProviderError("Provider changed tool call ID")
                            tool_ids[call["index"]] = call["id"]
                    if delta or finish or current_usage is not None:
                        yield delta, finish, current_usage
                success = True
        except ProviderError as exc:
            failure_category = exc.failure.category
            raise
        except TimeoutError:
            failure_category = "timeout"
            raise
        finally:
            # Starlette cancels the streaming task on disconnect. Shield durable
            # settlement and lease cleanup from the surrounding cancellation scope.
            with anyio.CancelScope(shield=True):
                try:
                    await self.upstream.aclose()
                finally:
                    await _finish_attempt(self.context, self.selected, self.acquired,
                                          usage if success else None, "success" if success else failure_category,
                                          self.actual_model)
                if success:
                    await store_tool_calls(self.context, self.selected, self.actual_model, list(tool_ids.values()))
                    await record_latency(self.context, self.selected, self.ttft_ms, streaming=True)


async def open_stream(context, *, start_index=0):
    last_failure = None
    exhausted_budget = False
    previous = None
    for schedule_index, selected in enumerate(_schedule(context)):
        if schedule_index < start_index:
            continue
        if context.leases.lost.is_set():
            raise AdmissionRejected(503, "dependency_unavailable", "Admission authority unavailable")
        if previous and previous[0] == selected.candidate.model_id:
            if not previous[1].retryable:
                continue
            delay = retry_delay(previous[1], 1, context.deadline - asyncio.get_running_loop().time())
            if delay is None:
                continue
            await asyncio.sleep(delay)
        if asyncio.get_running_loop().time() >= context.deadline:
            break
        try:
            acquired = await _acquire_attempt(context, selected)
        except BudgetExceeded as exc:
            exhausted_budget = exc.code
            continue
        if acquired is None:
            continue
        upstream = _adapter(context, selected).stream(context.body)
        buffered = []
        actual_model = None
        meaningful = False
        try:
            async with asyncio.timeout_at(context.deadline):
                while True:
                    delta, finish, usage = await run_guarded(
                        anext(upstream), context.deadline, context.leases, acquired.lease)
                    delta = dict(delta)
                    model = delta.pop("_provider_model", None)
                    if model:
                        if actual_model and model != actual_model:
                            raise ProviderError("Provider model changed during stream")
                        actual_model = model
                    if delta or finish or usage is not None:
                        buffered.append((delta, finish, usage))
                    meaningful = meaningful or bool(delta.get("content") or delta.get("tool_calls") or finish)
                    if meaningful and actual_model:
                        return OpenedStream(context, selected, acquired, upstream, buffered, actual_model,
                                            (asyncio.get_running_loop().time() - acquired.started) * 1000,
                                            schedule_index)
                    if len(buffered) > 16:
                        raise ProviderError("Invalid initial stream")
        except BaseException as exc:
            await upstream.aclose()
            category = ("timeout" if isinstance(exc, TimeoutError) else
                        exc.failure.category if isinstance(exc, ProviderError) else "ignore")
            await finalise_safely(_finish_attempt(context, selected, acquired, None, category))
            if isinstance(exc, asyncio.CancelledError):
                raise
            if isinstance(exc, TimeoutError):
                raise AdmissionRejected(504, "deadline_exceeded", "Provider deadline exceeded") from None
            if not isinstance(exc, (ProviderError, StopAsyncIteration)):
                raise
            if isinstance(exc, ProviderError):
                last_failure = exc.failure
                previous = (selected.candidate.model_id, exc.failure)
                if exc.failure.category == "invalid_request":
                    raise AdmissionRejected(400, "invalid_request_error", "Provider rejected request") from None
    if exhausted_budget and last_failure is None:
        message = "Token budget exceeded" if exhausted_budget == "token_budget_exceeded" else "Team budget exceeded"
        raise AdmissionRejected(429, exhausted_budget, message)
    if last_failure and last_failure.category == "timeout":
        raise AdmissionRejected(504, "deadline_exceeded", "Provider deadline exceeded")
    raise AdmissionRejected(503, "provider_unavailable", "Provider unavailable")
