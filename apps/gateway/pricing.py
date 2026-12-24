"""Pinned attempt pricing and monthly budget period management."""
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from uuid import uuid4

from sqlalchemy import text

from .budgets import InvalidAttempt

NANOINR = Decimal("0.000000001")


def amount_inr(input_tokens: int, output_tokens: int, input_rate: Decimal,
               output_rate: Decimal, fx_rate: Decimal) -> Decimal:
    if min(input_tokens, output_tokens) < 0 or min(input_rate, output_rate, fx_rate) < 0:
        raise ValueError("Negative usage or price")
    value = (Decimal(input_tokens) * input_rate + Decimal(output_tokens) * output_rate)
    return (value * fx_rate / Decimal(1_000_000)).quantize(NANOINR, rounding=ROUND_CEILING)


def amount_inr_categories(categories, fx_rate: Decimal) -> Decimal:
    """Round the full invoice, rather than separately rounding each category."""
    if not fx_rate.is_finite() or fx_rate < 0:
        raise ValueError("Invalid exchange rate")
    total = Decimal(0)
    for tokens, rate in categories:
        if type(tokens) is not int or tokens < 0 or not rate.is_finite() or rate < 0:
            raise ValueError("Invalid usage category")
        total += Decimal(tokens) * rate
    return (total * fx_rate / Decimal(1_000_000)).quantize(NANOINR, rounding=ROUND_CEILING)


def reservation_rates(tiers):
    """Cover any lower actual tier and any configured input billing category."""
    if not tiers:
        raise ValueError("Reservation price tiers unavailable")
    input_names = ('input_usd_per_million','cache_read_usd_per_million',
                   'cache_write_5m_usd_per_million','cache_write_1h_usd_per_million')
    inputs = [tier[name] for tier in tiers for name in input_names if tier[name] is not None]
    outputs = [tier['output_usd_per_million'] for tier in tiers]
    return max(inputs), max(outputs)


def monthly_period(now: datetime):
    now = now.astimezone(timezone.utc)
    start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    end = datetime(now.year + (now.month == 12), (now.month % 12) + 1, 1, tzinfo=timezone.utc)
    return start, end


async def ensure_periods(connection, *, team_id, global_limit_inr: Decimal,
                         global_token_limit: int, now: datetime):
    if global_limit_inr < 0 or global_token_limit < 0:
        raise ValueError("Global budget limits must be nonnegative")
    team = (await connection.execute(text(
        "SELECT budget_inr,token_budget FROM teams WHERE id=:id AND enabled=true FOR SHARE"
    ), {"id": team_id})).mappings().one_or_none()
    if team is None:
        raise InvalidAttempt("Team is unavailable")
    start, end = monthly_period(now)
    for owner, money, tokens in ((None, global_limit_inr, global_token_limit),
                                 (team_id, team["budget_inr"], team["token_budget"])):
        await connection.execute(text("""
            INSERT INTO budget_periods (id,team_id,period_start,period_end,limit_tokens,limit_inr)
            VALUES (:id,:team,:start,:end,:tokens,:money) ON CONFLICT DO NOTHING
        """), {"id": uuid4(), "team": owner, "start": start, "end": end,
               "tokens": tokens, "money": money})
    global_id = (await connection.execute(text("""
        SELECT id FROM budget_periods WHERE team_id IS NULL AND period_start=:start
        """), {"start": start})).scalar_one()
    team_id_period = (await connection.execute(text("""
        SELECT id FROM budget_periods WHERE team_id=:team AND period_start=:start
        """), {"team": team_id, "start": start})).scalar_one()
    return global_id, team_id_period
