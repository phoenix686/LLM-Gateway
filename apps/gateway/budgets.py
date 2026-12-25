"""PostgreSQL transactions for durable, per-attempt financial admission.

All calls receive an active transaction. No database transaction is held over
provider network I/O. The caller must mark an attempt possibly sent before it
performs an upstream call.
"""
import json
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import text


class BudgetExceeded(Exception):
    def __init__(self, code="budget_exceeded"):
        self.code = code
        super().__init__(code)


class InvalidAttempt(Exception):
    pass


class ReconciliationRequired(Exception):
    pass


async def reserve_attempt(connection, *, attempt_id: UUID, team_id: UUID,
                          global_period_id: UUID, team_period_id: UUID,
                          tokens: int, amount_inr: Decimal, price_snapshot: dict,
                          request_id: UUID | None = None, ordinal: int | None = None, session_ref: str | None = None,
                          global_limit_inr: Decimal | None = None,
                          global_token_limit: int | None = None):
    if (tokens < 0 or not amount_inr.is_finite() or amount_inr < 0
            or amount_inr.as_tuple().exponent < -9):
        raise ValueError("Reservation must be nonnegative and precise to 9 decimals")
    if (request_id is None) != (ordinal is None) or (ordinal is not None and ordinal < 1):
        raise ValueError("Request and positive ordinal must be provided together")
    if ((global_limit_inr is not None and (not global_limit_inr.is_finite() or global_limit_inr < 0))
            or (global_token_limit is not None and global_token_limit < 0)):
        raise ValueError("Global budget limits must be nonnegative")
    if global_period_id == team_period_id:
        raise InvalidAttempt("Global and team budget periods must differ")
    # Global then team order is shared by every transaction.
    periods = []
    for period_id in (global_period_id, team_period_id):
        row = (await connection.execute(text(
            "SELECT * FROM budget_periods WHERE id=:id FOR UPDATE"), {"id": period_id})).mappings().one_or_none()
        if row is None:
            raise InvalidAttempt("Budget period unavailable")
        periods.append(row)
    global_period, team_period = periods
    if global_period["team_id"] is not None or team_period["team_id"] != team_id:
        raise InvalidAttempt("Budget period does not match authority")
    if global_period["period_start"] != team_period["period_start"] or global_period["period_end"] != team_period["period_end"]:
        raise InvalidAttempt("Budget periods do not match")
    now = datetime.now(timezone.utc)
    if not global_period["period_start"] <= now < global_period["period_end"]:
        raise InvalidAttempt("Budget period is not active")
    for row in periods:
        token_limit = row["limit_tokens"]
        money_limit = row["limit_inr"]
        if row["id"] == global_period_id:
            if global_token_limit is not None:
                token_limit = min(token_limit, global_token_limit)
            if global_limit_inr is not None:
                money_limit = min(money_limit, global_limit_inr)
        if row["admission_blocked"]:
            raise ReconciliationRequired("Budget period requires reconciliation")
        if (token_limit == 0
                or row["spent_tokens"] + row["reserved_tokens"] + tokens > token_limit):
            raise BudgetExceeded("token_budget_exceeded")
        if (money_limit == 0
                or row["spent_inr"] + row["reserved_inr"] + amount_inr > money_limit):
            raise BudgetExceeded("budget_exceeded")
    await connection.execute(text("""
        INSERT INTO usage_attempts
        (id,team_id,team_period_id,global_period_id,reserved_tokens,reserved_inr,status,price_snapshot,request_id,ordinal,session_ref)
        VALUES (:id,:team,:team_period,:global_period,:tokens,:amount,'PREPARED',CAST(:snapshot AS JSON),:request_id,:ordinal,:session_ref)
        """), {"id": attempt_id, "team": team_id, "team_period": team_period_id,
               "global_period": global_period_id, "tokens": tokens, "amount": amount_inr,
               "snapshot": json.dumps(price_snapshot), "request_id": request_id, "ordinal": ordinal,
               "session_ref": session_ref})
    for row in periods:
        await connection.execute(text("""
            UPDATE budget_periods SET reserved_tokens=reserved_tokens+:tokens,
            reserved_inr=reserved_inr+:amount WHERE id=:id
            """), {"tokens": tokens, "amount": amount_inr, "id": row["id"]})


async def mark_possibly_sent(connection, attempt_id: UUID):
    result = await connection.execute(text("""
        UPDATE usage_attempts SET status='POSSIBLY_SENT',updated_at=now()
        WHERE id=:id AND status='PREPARED' RETURNING id
        """), {"id": attempt_id})
    if result.scalar_one_or_none() is None:
        raise InvalidAttempt("Attempt is not prepared")


async def settle_attempt(connection, attempt_id: UUID, *, actual_tokens: int, actual_inr: Decimal,
                         actual_model: str | None = None, reported_usage: dict | None = None,
                         source: str = "provider_reported", settlement_price: dict | None = None):
    if (actual_tokens < 0 or not actual_inr.is_finite() or actual_inr < 0
            or actual_inr.as_tuple().exponent < -9):
        raise ValueError("Actual usage must be nonnegative and precise to 9 decimals")
    if source not in ("provider_reported", "provider_statement"):
        raise ValueError("Invalid usage source")
    # Lock budget rows before the attempt to match the global lock order.
    attempt = (await connection.execute(text("SELECT * FROM usage_attempts WHERE id=:id"),
                                        {"id": attempt_id})).mappings().one_or_none()
    if not attempt:
        raise InvalidAttempt("Attempt unavailable")
    for period_id in (attempt["global_period_id"], attempt["team_period_id"]):
        await connection.execute(text("SELECT id FROM budget_periods WHERE id=:id FOR UPDATE"), {"id": period_id})
    attempt = (await connection.execute(text("SELECT * FROM usage_attempts WHERE id=:id FOR UPDATE"),
                                        {"id": attempt_id})).mappings().one()
    if attempt["status"] == "SETTLED":
        if (attempt["actual_tokens"] != actual_tokens or attempt["actual_inr"] != actual_inr
                or (actual_model is not None and attempt["actual_model"] != actual_model)
                or (reported_usage is not None and attempt["reported_usage"] != reported_usage)
                or (settlement_price is not None and attempt["settlement_price"] != settlement_price)):
            raise InvalidAttempt("Settlement conflicts with recorded usage")
        recorded_source = (await connection.execute(text(
            "SELECT source FROM usage_ledger WHERE attempt_id=:id"), {"id":attempt_id})).scalar_one()
        if recorded_source != source:
            raise InvalidAttempt("Settlement conflicts with recorded source")
        return False
    if attempt["status"] not in ("POSSIBLY_SENT", "UNKNOWN"):
        raise InvalidAttempt("Attempt is not eligible for settlement")
    exceeded = actual_tokens > attempt["reserved_tokens"] or actual_inr > attempt["reserved_inr"]
    for period_id in (attempt["global_period_id"], attempt["team_period_id"]):
        await connection.execute(text("""
            UPDATE budget_periods SET reserved_tokens=reserved_tokens-:reserved_tokens,
            reserved_inr=reserved_inr-:reserved_inr,spent_tokens=spent_tokens+:actual_tokens,
            spent_inr=spent_inr+:actual_inr,
            admission_blocked=admission_blocked OR :exceeded WHERE id=:id
            """), {"id": period_id, "reserved_tokens": attempt["reserved_tokens"],
                   "reserved_inr": attempt["reserved_inr"], "actual_tokens": actual_tokens,
                   "actual_inr": actual_inr, "exceeded": exceeded})
    await connection.execute(text("""
        INSERT INTO usage_ledger (id,attempt_id,team_id,charge_tokens,charge_inr,source)
        VALUES (:id,:attempt,:team,:tokens,:amount,:source)
        """), {"id": uuid4(), "attempt": attempt_id, "team": attempt["team_id"],
               "tokens": actual_tokens, "amount": actual_inr, "source": source})
    await connection.execute(text("""
        UPDATE usage_attempts SET status='SETTLED',actual_tokens=:tokens,actual_inr=:amount,
        actual_model=COALESCE(:model,actual_model),reported_usage=COALESCE(CAST(:usage AS JSON),reported_usage),
        settlement_price=COALESCE(CAST(:settlement_price AS JSON),settlement_price),
        reservation_exceeded=reservation_exceeded OR :exceeded,updated_at=now()
        WHERE id=:id
        """), {"id": attempt_id, "tokens": actual_tokens, "amount": actual_inr,
               "model": actual_model, "usage": json.dumps(reported_usage) if reported_usage is not None else None,
               "settlement_price":json.dumps(settlement_price) if settlement_price is not None else None,
               "exceeded": exceeded})
    return True


async def mark_unknown(connection, attempt_id: UUID, *, actual_model: str | None = None,
                       reported_usage: dict | None = None):
    result = await connection.execute(text("""
        UPDATE usage_attempts SET status='UNKNOWN',
            actual_model=COALESCE(:model,actual_model),
            reported_usage=COALESCE(CAST(:usage AS JSON),reported_usage),updated_at=now()
        WHERE id=:id AND status IN ('POSSIBLY_SENT','UNKNOWN') RETURNING id
        """), {"id": attempt_id, "model": actual_model,
               "usage": json.dumps(reported_usage) if reported_usage is not None else None})
    if result.scalar_one_or_none() is None:
        raise InvalidAttempt("Attempt is not possibly sent")


async def release_prepared(connection, attempt_id: UUID, *, stale_before=None):
    attempt = (await connection.execute(text("SELECT * FROM usage_attempts WHERE id=:id"),
                                        {"id": attempt_id})).mappings().one_or_none()
    if not attempt:
        raise InvalidAttempt("Attempt unavailable")
    for period_id in (attempt["global_period_id"], attempt["team_period_id"]):
        await connection.execute(text("SELECT id FROM budget_periods WHERE id=:id FOR UPDATE"), {"id": period_id})
    attempt = (await connection.execute(text("SELECT * FROM usage_attempts WHERE id=:id FOR UPDATE"),
                                        {"id": attempt_id})).mappings().one()
    if attempt["status"] == "RELEASED":
        return False
    if stale_before is not None and attempt["updated_at"] > stale_before:
        return False
    if attempt["status"] != "PREPARED":
        raise InvalidAttempt("A potentially sent attempt cannot be released")
    for period_id in (attempt["global_period_id"], attempt["team_period_id"]):
        await connection.execute(text("""
            UPDATE budget_periods SET reserved_tokens=reserved_tokens-:tokens,
            reserved_inr=reserved_inr-:amount WHERE id=:id
            """), {"id": period_id, "tokens": attempt["reserved_tokens"],
                   "amount": attempt["reserved_inr"]})
    await connection.execute(text("UPDATE usage_attempts SET status='RELEASED',updated_at=now() WHERE id=:id"),
                             {"id": attempt_id})
    return True

async def hold_uncertain_usage(connection, attempt_id: UUID, *, actual_model: str | None,
                               reported_usage: dict, block_admission: bool):
    """Keep the reservation and, if it may understate usage, block new admission."""
    attempt = (await connection.execute(text("SELECT * FROM usage_attempts WHERE id=:id"),
                                        {"id": attempt_id})).mappings().one_or_none()
    if not attempt:
        raise InvalidAttempt("Attempt unavailable")
    for period_id in (attempt["global_period_id"], attempt["team_period_id"]):
        await connection.execute(text("SELECT id FROM budget_periods WHERE id=:id FOR UPDATE"), {"id":period_id})
    attempt = (await connection.execute(text("SELECT * FROM usage_attempts WHERE id=:id FOR UPDATE"),
                                        {"id":attempt_id})).mappings().one()
    if attempt["status"] not in ("POSSIBLY_SENT", "UNKNOWN"):
        raise InvalidAttempt("Attempt is not eligible for an uncertainty hold")
    if block_admission:
        for period_id in (attempt["global_period_id"], attempt["team_period_id"]):
            await connection.execute(text("UPDATE budget_periods SET admission_blocked=true WHERE id=:id"),
                                     {"id":period_id})
    await connection.execute(text("""
        UPDATE usage_attempts SET status='UNKNOWN',actual_model=:model,reported_usage=CAST(:usage AS JSON),
               reservation_exceeded=reservation_exceeded OR :blocked,updated_at=now()
        WHERE id=:id
    """), {"id":attempt_id,"model":actual_model,"usage":json.dumps(reported_usage),"blocked":block_admission})
