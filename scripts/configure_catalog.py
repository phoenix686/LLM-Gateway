"""Install explicit, versioned catalog configuration for the active demo models.

FX is intentionally supplied by the operator with a source and timestamp.
Without --apply this only validates and shows non-sensitive model configuration.
"""
import argparse
import asyncio
import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

PROFILES = {
    "claude-haiku-5-5": {
        "provider": "anthropic", "context": 1000000, "output": 128000,
        "source": "https://platform.claude.com/docs/en/models/haiku-5-5/overview",
        "tiers": [(100000, "0.10", "0.50"), (1000000, "0.50", "2.50")],
        "quality_rank": 1,
    },
    "openai/gpt-oss-20b": {
        "provider": "groq", "context": 131072, "output": 65536,
        "source": "https://console.groq.com/docs/models",
        "tiers": [(131072, "0.17", "0.36")],
        "quality_rank": 2,
    },
}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fx-inr-per-usd", type=Decimal, required=True)
    parser.add_argument("--fx-source", required=True)
    parser.add_argument("--fx-version", type=int, required=True)
    parser.add_argument("--price-version", type=int, required=True,
                        help="Base version; each tier uses base*10 plus its 1-based index.")
    parser.add_argument("--effective-at", required=True, help="UTC ISO timestamp for price and FX snapshots.")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if (not args.fx_inr_per_usd.is_finite() or args.fx_inr_per_usd <= 0
            or args.fx_inr_per_usd.as_tuple().exponent < -9
            or args.fx_version < 1 or args.price_version < 1
            or not args.fx_source.strip()):
        parser.error("positive versioned FX with a source and at most 9 decimal places is required")
    try:
        args.effective_at = datetime.fromisoformat(args.effective_at.replace("Z", "+00:00"))
    except ValueError:
        parser.error("effective-at must be an ISO timestamp")
    if args.effective_at.tzinfo is None or args.effective_at > datetime.now(timezone.utc):
        parser.error("effective-at must be timezone-aware and not in the future")
    return args


async def apply(args):
    url = os.getenv("DATABASE_URL")
    if not url:
        raise ValueError("DATABASE_URL is required")
    engine = create_async_engine(url)
    try:
        async with engine.begin() as connection:
            for model, profile in PROFILES.items():
                capabilities = json.dumps({"chat":True, "stream":True, "tools":True,
                                           "signed_state_required":False, "signed_state_replay":False,
                                           "sampling":profile["provider"] in ("gemini", "groq")})
                await connection.execute(text("""
                    INSERT INTO models (id,provider,upstream_model_id,capabilities,enabled,
                                        context_window,max_output_tokens,latency_prior_ms,bootstrap_quality_rank)
                    VALUES (:model,:provider,:model,CAST(:caps AS JSON),true,:context,:output,1000,:quality)
                    ON CONFLICT (id) DO UPDATE SET provider=EXCLUDED.provider,
                        upstream_model_id=EXCLUDED.upstream_model_id,capabilities=EXCLUDED.capabilities,
                        context_window=EXCLUDED.context_window,max_output_tokens=EXCLUDED.max_output_tokens,
                        latency_prior_ms=EXCLUDED.latency_prior_ms,bootstrap_quality_rank=EXCLUDED.bootstrap_quality_rank
                """), {"model": model, "provider": profile["provider"], "caps": capabilities,
                       "context": profile["context"], "output": profile["output"], "quality": profile["quality_rank"]})
                for index, (ceiling, input_price, output_price) in enumerate(profile["tiers"], 1):
                    version = args.price_version * 10 + index
                    input_decimal = Decimal(input_price)
                    cache_read = input_decimal * (Decimal("0.5") if profile["provider"] == "groq" else Decimal("0.1"))
                    cache_write_5m = input_decimal * Decimal("1.25") if profile["provider"] == "anthropic" else None
                    cache_write_1h = input_decimal * Decimal("2") if profile["provider"] == "anthropic" else None
                    row = {"model":model, "version":version, "ceiling":ceiling,
                           "input":input_decimal, "output":Decimal(output_price),
                           "cache_read":cache_read, "cache_write_5m":cache_write_5m,
                           "cache_write_1h":cache_write_1h,
                           "source":profile["source"], "effective":args.effective_at}
                    existing = (await connection.execute(text("""
                        SELECT input_token_ceiling,input_usd_per_million,output_usd_per_million,source,effective_at,
                               cache_read_usd_per_million,cache_write_5m_usd_per_million,cache_write_1h_usd_per_million
                        FROM model_prices WHERE model_id=:model AND version=:version
                    """), row)).mappings().one_or_none()
                    if existing:
                        expected = (ceiling, Decimal(input_price), Decimal(output_price),
                                    profile["source"], args.effective_at, cache_read, cache_write_5m, cache_write_1h)
                        if tuple(existing.values()) != expected:
                            raise ValueError("Existing price version differs; select a new version")
                        continue
                    await connection.execute(text("""
                        INSERT INTO model_prices(id,model_id,version,input_token_ceiling,input_usd_per_million,
                                                 output_usd_per_million,source,effective_at,cache_read_usd_per_million,
                                                 cache_write_5m_usd_per_million,cache_write_1h_usd_per_million)
                        VALUES (:id,:model,:version,:ceiling,:input,:output,:source,:effective,
                                :cache_read,:cache_write_5m,:cache_write_1h)
                    """), {"id":uuid4(), **row})
            existing = (await connection.execute(text("""
                SELECT inr_per_usd,source,effective_at FROM fx_rates WHERE version=:version
            """), {"version":args.fx_version})).mappings().one_or_none()
            if existing and tuple(existing.values()) != (args.fx_inr_per_usd, args.fx_source, args.effective_at):
                raise ValueError("Existing FX version differs; select a new version")
            if not existing:
                await connection.execute(text("""
                    INSERT INTO fx_rates(id,version,inr_per_usd,source,effective_at)
                    VALUES (:id,:version,:rate,:source,:effective)
                """), {"id":uuid4(), "version":args.fx_version, "rate":args.fx_inr_per_usd,
                       "source":args.fx_source, "effective":args.effective_at})
    finally:
        await engine.dispose()


def main():
    args = parse_args()
    if args.apply:
        asyncio.run(apply(args))
        print("Catalog snapshots committed")
    else:
        print("Configuration validated; add --apply to commit snapshots")
        for model, profile in PROFILES.items():
            print(model, profile["provider"], profile["tiers"])


if __name__ == "__main__":
    main()
