"""Operator-reviewed reconciliation. Invoke inside an authorized DB transaction."""
from uuid import UUID, uuid4
from decimal import Decimal

from sqlalchemy import text

from .budgets import InvalidAttempt, settle_attempt


async def settle_from_statement(connection, *, attempt_id: UUID, reviewer_id: UUID,
                                actual_tokens: int, actual_inr: Decimal):
    """Record independently verified provider-billed usage without replaying a call."""
    state = (await connection.execute(text("SELECT status FROM usage_attempts WHERE id=:id"),
                                      {"id":attempt_id})).scalar_one_or_none()
    if state not in ("UNKNOWN", "SETTLED"):
        raise InvalidAttempt("Only unknown attempts can be reconciled from a statement")
    changed = await settle_attempt(connection, attempt_id, actual_tokens=actual_tokens,
                                   actual_inr=actual_inr, source="provider_statement")
    if changed:
        await connection.execute(text("""
            INSERT INTO financial_reviews(id,attempt_id,reviewer_id,action)
            VALUES (:id,:attempt,:reviewer,'verified_usage')
        """), {"id":uuid4(),"attempt":attempt_id,"reviewer":reviewer_id})
    return changed


async def acknowledge_discrepancy(connection, *, attempt_id: UUID, reviewer_id: UUID):
    """Clear blocks only after every discrepancy in each period is reviewed."""
    attempt = (await connection.execute(text("SELECT * FROM usage_attempts WHERE id=:id"),
                                        {"id":attempt_id})).mappings().one_or_none()
    if not attempt:
        raise InvalidAttempt("Attempt unavailable")
    for period_id in (attempt["global_period_id"], attempt["team_period_id"]):
        await connection.execute(text("SELECT id FROM budget_periods WHERE id=:id FOR UPDATE"), {"id":period_id})
    attempt = (await connection.execute(text("SELECT * FROM usage_attempts WHERE id=:id FOR UPDATE"),
                                        {"id":attempt_id})).mappings().one()
    if attempt["status"] != "SETTLED" or not attempt["reservation_exceeded"]:
        raise InvalidAttempt("Only a settled discrepancy can be acknowledged")
    inserted = (await connection.execute(text("""
        INSERT INTO financial_reviews(id,attempt_id,reviewer_id,action)
        VALUES (:id,:attempt,:reviewer,'acknowledged_discrepancy')
        ON CONFLICT(attempt_id,action) DO NOTHING RETURNING id
    """), {"id":uuid4(),"attempt":attempt_id,"reviewer":reviewer_id})).scalar_one_or_none()
    for period_id in (attempt["global_period_id"], attempt["team_period_id"]):
        await connection.execute(text("""
            UPDATE budget_periods p SET admission_blocked=false
            WHERE p.id=:period AND NOT EXISTS (
                SELECT 1 FROM usage_attempts a
                WHERE (a.global_period_id=p.id OR a.team_period_id=p.id)
                  AND a.reservation_exceeded=true
                  AND NOT EXISTS (SELECT 1 FROM financial_reviews r
                                  WHERE r.attempt_id=a.id AND r.action='acknowledged_discrepancy'))
        """), {"period":period_id})
    return inserted is not None
