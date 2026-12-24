"""Load a pinned routing decision from the team's database configuration."""
import json
from dataclasses import dataclass, replace
from decimal import Decimal

from sqlalchemy import text

from .routing import ModelCandidate, RoutingRequest, rank_candidates


class CatalogUnavailable(Exception):
    pass


class ModelDenied(Exception):
    pass


class NoCompatibleModel(Exception):
    pass


@dataclass(frozen=True)
class SelectedModel:
    candidate: ModelCandidate
    native_model: str
    price_id: str
    price_version: int
    price_source: str
    price_input_ceiling: int
    cache_read_rate: Decimal | None
    cache_write_5m_rate: Decimal | None
    cache_write_1h_rate: Decimal | None


@dataclass(frozen=True)
class RoutingDecision:
    models: tuple[SelectedModel, ...]
    strategy: str
    fallback_enabled: bool
    policy_version: int
    fx_id: str
    fx_version: int
    fx_rate: Decimal
    fx_source: str


def conservative_input_tokens(body: dict) -> int:
    """Count UTF-8 bytes plus provider framing headroom; not a tokenizer guarantee."""
    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return len(encoded) + 256 + 256 * len(body.get("tools") or [])


async def resolve_routing(connection, *, team_id, requested_model: str, request: RoutingRequest,
                          configured_models: set[str], configured_providers: set[str], synthetic: bool = False,
                          as_of=None, policy_version=None) -> RoutingDecision:
    policy_condition = ('version=:version' if policy_version is not None else '''id=COALESCE(
            (SELECT active_policy_id FROM teams WHERE id=:team),
            (SELECT id FROM policies WHERE team_id=:team ORDER BY version DESC LIMIT 1))''')
    policy = (await connection.execute(text(f"""
        SELECT version,strategy,allowed_models,fallback_enabled,quality_task,quality_prompt_version_id
        FROM policies WHERE team_id=:team AND {policy_condition}
        """), {"team": team_id, "version": policy_version})).mappings().one_or_none()
    if not policy or not isinstance(policy["allowed_models"], list):
        raise CatalogUnavailable("Team policy is unavailable")
    allowed = set(policy["allowed_models"])
    if not allowed or not all(isinstance(model, str) for model in allowed):
        raise CatalogUnavailable("Team policy has no valid allowlist")
    fx = (await connection.execute(text("""
        SELECT id,version,inr_per_usd,source FROM fx_rates
        WHERE effective_at <= COALESCE(CAST(:as_of AS timestamptz),now())
          AND ((:synthetic = true AND source = 'synthetic-test-only')
               OR (:synthetic = false AND source <> 'synthetic-test-only'))
        ORDER BY effective_at DESC,version DESC LIMIT 1
        """), {"synthetic": synthetic, "as_of":as_of})).mappings().one_or_none()
    if not fx:
        raise CatalogUnavailable("FX configuration is unavailable")
    rows = (await connection.execute(text("""
        SELECT m.*, p.id AS price_id,p.version AS price_version,p.source AS price_source,
               p.input_usd_per_million,p.output_usd_per_million,p.input_token_ceiling,
               p.cache_read_usd_per_million,p.cache_write_5m_usd_per_million,p.cache_write_1h_usd_per_million,
               approved.score AS scoped_quality
        FROM models m
        LEFT JOIN LATERAL (
            SELECT id,version,source,input_usd_per_million,output_usd_per_million,input_token_ceiling,
                   cache_read_usd_per_million,cache_write_5m_usd_per_million,cache_write_1h_usd_per_million
            FROM model_prices WHERE model_id=m.id AND effective_at <= COALESCE(CAST(:as_of AS timestamptz),now())
              AND input_token_ceiling IS NOT NULL AND input_token_ceiling >= :input_tokens
              AND ((:synthetic = true AND source = 'synthetic-test-only')
                   OR (:synthetic = false AND source <> 'synthetic-test-only'))
            ORDER BY input_token_ceiling ASC, effective_at DESC, version DESC LIMIT 1
        ) p ON TRUE
        LEFT JOIN LATERAL (
            SELECT score FROM approved_model_scores
            WHERE team_id=:team AND task=:task AND prompt_version_id=:prompt AND model_id=m.id
            ORDER BY approved_at DESC,id DESC LIMIT 1
        ) approved ON TRUE
    """), {"synthetic": synthetic, "input_tokens": request.input_tokens, "team": team_id, "as_of":as_of,
               "task": policy["quality_task"], "prompt": policy["quality_prompt_version_id"]})).mappings().all()
    known = {row["id"] for row in rows}
    if requested_model in known and requested_model not in allowed:
        raise ModelDenied("Model is not allowed")
    candidates = []
    lookup = {}
    for row in rows:
        model_id = row["id"]
        if (row["provider"] not in configured_providers or model_id not in allowed
                or synthetic and model_id not in configured_models):
            continue
        fields = ("price_id", "context_window", "max_output_tokens", "latency_prior_ms", "bootstrap_quality_rank")
        if any(row[name] is None for name in fields):
            continue
        caps = row["capabilities"] or {}
        if not caps.get("chat"):
            continue
        model = ModelCandidate(
            model_id=model_id, provider=row["provider"], enabled=row["enabled"],
            supports_stream=bool(caps.get("stream")), supports_tools=bool(caps.get("tools")),
            context_window=row["context_window"], max_output_tokens=row["max_output_tokens"],
            input_usd_per_million=row["input_usd_per_million"],
            output_usd_per_million=row["output_usd_per_million"],
            latency_ms=(row["stream_ttft_ewma_ms"] if row["stream_ttft_samples"] > 0 else None)
                if request.stream else (row["latency_ewma_ms"] if row["latency_samples"] > 0 else None),
            latency_prior_ms=row["latency_prior_ms"], approved_quality=row["scoped_quality"],
            bootstrap_quality_rank=row["bootstrap_quality_rank"],
            supports_sampling=bool(caps.get("sampling", synthetic)),
            signed_state_replay=bool(caps.get("signed_state_replay")),
            signed_state_required=bool(caps.get("signed_state_required", not synthetic)),
            catalog_version=row["catalog_version"],
        )
        candidates.append(model)
        lookup[model_id] = SelectedModel(
            model, row["upstream_model_id"], str(row["price_id"]),
            row["price_version"], row["price_source"], row["input_token_ceiling"],
            row["cache_read_usd_per_million"], row["cache_write_5m_usd_per_million"],
            row["cache_write_1h_usd_per_million"])
    ranked = rank_candidates(candidates, request, allowed_models=allowed, strategy=policy["strategy"])
    if requested_model in known:
        row = next(item for item in rows if item["id"] == requested_model)
        if not row["enabled"]:
            raise ModelDenied("Model is disabled")
        candidate = next((model for model in candidates if model.model_id == requested_model), None)
        if candidate is None:
            raise CatalogUnavailable("Requested model configuration is unavailable")
        explicit = next((model for model in ranked if model.model_id == requested_model), None)
        if explicit is None:
            raise NoCompatibleModel("Requested model does not support this request")
        ranked = [explicit] + [model for model in ranked if model.model_id != requested_model]
    if not ranked:
        if candidates:
            raise NoCompatibleModel("No compatible configured model")
        raise CatalogUnavailable("No compatible configured model")
    if not policy["fallback_enabled"]:
        ranked = ranked[:1]
    return RoutingDecision(tuple(lookup[model.model_id] for model in ranked), policy["strategy"],
                           policy["fallback_enabled"], policy["version"], str(fx["id"]),
                           fx["version"], fx["inr_per_usd"], fx["source"])


async def load_price_tiers(connection, *, model_ids, as_of, synthetic):
    """Snapshot the latest applicable version of every tier before network I/O."""
    rows = (await connection.execute(text("""
        SELECT DISTINCT ON (model_id,input_token_ceiling)
               model_id,id,version,source,input_token_ceiling,input_usd_per_million,output_usd_per_million,
               cache_read_usd_per_million,cache_write_5m_usd_per_million,cache_write_1h_usd_per_million
        FROM model_prices WHERE model_id=ANY(:models) AND input_token_ceiling IS NOT NULL
          AND effective_at<=:as_of
          AND ((:synthetic=true AND source='synthetic-test-only')
               OR (:synthetic=false AND source<>'synthetic-test-only'))
        ORDER BY model_id,input_token_ceiling,effective_at DESC,version DESC
    """), {"models":list(model_ids),"as_of":as_of,"synthetic":synthetic})).mappings().all()
    result = {model:[] for model in model_ids}
    for row in rows:
        result[row['model_id']].append(dict(row))
    return {model:tuple(tiers) for model,tiers in result.items()}


def price_for_tokens(tiers, input_tokens):
    return next((tier for tier in tiers if tier['input_token_ceiling'] >= input_tokens), None)


def selected_for_tokens(selected, tiers, input_tokens):
    tier = price_for_tokens(tiers, input_tokens)
    if tier is None:
        return None
    candidate = replace(selected.candidate, input_usd_per_million=tier['input_usd_per_million'],
                        output_usd_per_million=tier['output_usd_per_million'])
    return replace(selected, candidate=candidate, price_id=str(tier['id']),price_version=tier['version'],
                   price_source=tier['source'],price_input_ceiling=tier['input_token_ceiling'],
                   cache_read_rate=tier['cache_read_usd_per_million'],
                   cache_write_5m_rate=tier['cache_write_5m_usd_per_million'],
                   cache_write_1h_rate=tier['cache_write_1h_usd_per_million'])
async def bootstrap_test_catalog(connection, providers: dict):
    """Seed deterministic prices only for explicitly named synthetic test models."""
    from datetime import datetime, timezone
    from uuid import NAMESPACE_URL, uuid5

    start = datetime(2000, 1, 1, tzinfo=timezone.utc)
    models = [model for model in providers if model.startswith("test-")]
    for model in models:
        await connection.execute(text("""
            UPDATE models SET context_window=COALESCE(context_window,131072),
                max_output_tokens=COALESCE(max_output_tokens,8192),
                latency_prior_ms=COALESCE(latency_prior_ms,1000),
                bootstrap_quality_rank=COALESCE(bootstrap_quality_rank,1),
                capabilities=CASE WHEN capabilities ? 'stream' THEN capabilities
                    ELSE CAST(CAST(capabilities AS jsonb) || jsonb_build_object('stream',true) AS json) END
            WHERE id=:model
            """.replace("capabilities ? 'stream'", "CAST(capabilities AS jsonb) ? 'stream'")),
            {"model": model})
        await connection.execute(text("""
            INSERT INTO model_prices (id,model_id,version,input_usd_per_million,
                                      output_usd_per_million,source,effective_at,input_token_ceiling)
            VALUES (:id,:model,1,1,1,'synthetic-test-only',:start,131072)
            ON CONFLICT (model_id,version) DO NOTHING
            """), {"id": uuid5(NAMESPACE_URL, "tomato-test-price:" + model), "model": model, "start": start})
    if models:
        await connection.execute(text("""
            INSERT INTO fx_rates (id,version,inr_per_usd,source,effective_at)
            VALUES (:id,-1,1,'synthetic-test-only',:start)
            ON CONFLICT (version) DO NOTHING
            """), {"id": uuid5(NAMESPACE_URL, "tomato-test-fx"), "start": start})
