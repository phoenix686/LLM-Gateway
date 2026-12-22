"""Deterministic candidate filtering and ranking for the Milestone 2 catalog."""
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

Strategy = Literal["cheapest", "fastest", "best_quality"]


@dataclass(frozen=True)
class ModelCandidate:
    model_id: str
    provider: str
    enabled: bool
    supports_stream: bool
    supports_tools: bool
    context_window: int
    max_output_tokens: int
    input_usd_per_million: Decimal
    output_usd_per_million: Decimal
    # Measured latency is None until an eligible, real observation exists.
    latency_ms: Decimal | None
    latency_prior_ms: Decimal
    approved_quality: Decimal | None
    bootstrap_quality_rank: int
    supports_sampling: bool = True
    signed_state_replay: bool = False
    signed_state_required: bool = False
    catalog_version: int = 1


@dataclass(frozen=True)
class RoutingRequest:
    input_tokens: int
    output_tokens: int
    stream: bool = False
    tools: bool = False
    requires_signed_state: bool = False
    sampling: bool = False


def estimated_cost(model: ModelCandidate, request: RoutingRequest) -> Decimal:
    return (Decimal(request.input_tokens) * model.input_usd_per_million
            + Decimal(request.output_tokens) * model.output_usd_per_million) / Decimal(1_000_000)


def rank_candidates(models: list[ModelCandidate], request: RoutingRequest, *,
                    allowed_models: set[str], strategy: Strategy) -> list[ModelCandidate]:
    if request.input_tokens < 0 or request.output_tokens <= 0:
        raise ValueError("Token estimates must be nonnegative with positive output")
    if strategy not in ("cheapest", "fastest", "best_quality"):
        raise ValueError("Unknown routing strategy")
    eligible = [
        model for model in models
        if model.enabled and model.model_id in allowed_models
        and request.input_tokens + request.output_tokens <= model.context_window
        and request.output_tokens <= model.max_output_tokens
        and (not request.stream or model.supports_stream)
        and (not request.tools or model.supports_tools)
        and (not request.sampling or model.supports_sampling)
        and (not model.signed_state_required or model.signed_state_replay)
        and (not request.requires_signed_state or model.signed_state_replay)
    ]
    if strategy == "cheapest":
        return sorted(eligible, key=lambda model: (estimated_cost(model, request), model.model_id))
    if strategy == "fastest":
        return sorted(eligible, key=lambda model: (
            model.latency_ms if model.latency_ms is not None else model.latency_prior_ms, model.model_id))
    # Approved evaluation scores take priority over explicitly labelled bootstrap ranks.
    return sorted(eligible, key=lambda model: (
        model.approved_quality is None,
        -model.approved_quality if model.approved_quality is not None else Decimal(model.bootstrap_quality_rank),
        model.model_id))
