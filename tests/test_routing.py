from dataclasses import replace
from decimal import Decimal
import pytest

from apps.gateway.routing import ModelCandidate, RoutingRequest, estimated_cost, rank_candidates


def candidate(name, **changes):
    base = ModelCandidate(name, name, True, True, True, 1000, 200,
                          Decimal("1"), Decimal("2"), None, Decimal("100"), None, 1)
    return replace(base, **changes)


def test_cheapest_uses_input_and_output_token_mix():
    a = candidate("a", input_usd_per_million=Decimal("1"), output_usd_per_million=Decimal("9"))
    b = candidate("b", input_usd_per_million=Decimal("2"), output_usd_per_million=Decimal("1"))
    allowed = {"a", "b"}
    assert [x.model_id for x in rank_candidates([a, b], RoutingRequest(800, 10), allowed_models=allowed, strategy="cheapest")] == ["a", "b"]
    assert [x.model_id for x in rank_candidates([a, b], RoutingRequest(100, 200), allowed_models=allowed, strategy="cheapest")] == ["b", "a"]
    assert estimated_cost(a, RoutingRequest(100, 200)) == Decimal("0.0019")


def test_filters_capabilities_allowlist_and_context_before_ranking():
    models = [candidate("eligible"), candidate("disabled", enabled=False),
              candidate("no_tools", supports_tools=False), candidate("short", context_window=101),
              candidate("foreign")]
    result = rank_candidates(models, RoutingRequest(100, 10, tools=True),
                             allowed_models={"eligible", "disabled", "no_tools", "short"}, strategy="cheapest")
    assert [model.model_id for model in result] == ["eligible"]
    assert rank_candidates(models, RoutingRequest(100, 10, requires_signed_state=True),
                           allowed_models={"eligible"}, strategy="fastest") == []


def test_fastest_uses_observation_or_explicit_prior_and_stable_tie_break():
    models = [candidate("b", latency_ms=Decimal("40")), candidate("a", latency_prior_ms=Decimal("40")),
              candidate("c", latency_ms=Decimal("90"))]
    assert [x.model_id for x in rank_candidates(models, RoutingRequest(2, 1),
            allowed_models={"a", "b", "c"}, strategy="fastest")] == ["a", "b", "c"]


def test_quality_uses_approved_scores_then_bootstrap_priority():
    models = [candidate("bootstrap", bootstrap_quality_rank=1),
              candidate("measured_low", approved_quality=Decimal("0.6")),
              candidate("measured_high", approved_quality=Decimal("0.9"))]
    assert [x.model_id for x in rank_candidates(models, RoutingRequest(2, 1),
            allowed_models={m.model_id for m in models}, strategy="best_quality")] == ["measured_high", "measured_low", "bootstrap"]


def test_invalid_input_fails_closed():
    with pytest.raises(ValueError):
        rank_candidates([candidate("a")], RoutingRequest(5, 0), allowed_models={"a"}, strategy="cheapest")
