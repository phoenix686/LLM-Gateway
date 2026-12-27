"""Fixed, parameterized spend query used by the MCP analytics tool."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import text

BUSINESS_TIMEZONE = ZoneInfo("Asia/Kolkata")
UNSETTLED_STATUSES = ("PREPARED", "POSSIBLY_SENT", "UNKNOWN")


def yesterday_utc_bounds(now: datetime) -> tuple[date, datetime, datetime]:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    today = now.astimezone(BUSINESS_TIMEZONE).date()
    yesterday = today - timedelta(days=1)
    local_start = datetime.combine(yesterday, time.min, BUSINESS_TIMEZONE)
    local_end = datetime.combine(today, time.min, BUSINESS_TIMEZONE)
    return yesterday, local_start.astimezone(timezone.utc), local_end.astimezone(timezone.utc)


async def top_spending_team_yesterday(conn, team_scope, *, now: datetime) -> dict:
    """Rank settled ledger charges by attempt creation date; keep reservations separate."""
    day, start_utc, end_utc = yesterday_utc_bounds(now)
    rows = (await conn.execute(text("""
        WITH ledger_per_attempt AS (
          SELECT attempt_id, team_id, SUM(charge_inr) AS settled_inr
          FROM usage_ledger
          GROUP BY attempt_id, team_id
        ), per_team AS (
          SELECT a.team_id,
                 COALESCE(SUM(l.settled_inr), 0) AS settled_inr,
                 COUNT(*) FILTER (WHERE a.status IN ('PREPARED','POSSIBLY_SENT','UNKNOWN'))
                   AS unsettled_count,
                 COALESCE(SUM(a.reserved_inr) FILTER
                   (WHERE a.status IN ('PREPARED','POSSIBLY_SENT','UNKNOWN')), 0)
                   AS unsettled_reserved_inr
          FROM usage_attempts a
          LEFT JOIN ledger_per_attempt l ON l.attempt_id=a.id AND l.team_id=a.team_id
          WHERE a.created_at >= :start_utc AND a.created_at < :end_utc
            AND (CAST(:scope_team AS uuid) IS NULL OR a.team_id=CAST(:scope_team AS uuid))
          GROUP BY a.team_id
        )
        SELECT t.id AS team_id, t.name AS team_name,
               COALESCE(p.settled_inr, 0) AS settled_inr,
               COALESCE(p.unsettled_count, 0) AS unsettled_count,
               COALESCE(p.unsettled_reserved_inr, 0) AS unsettled_reserved_inr
        FROM teams t LEFT JOIN per_team p ON p.team_id=t.id
        WHERE (CAST(:scope_team AS uuid) IS NULL OR t.id=CAST(:scope_team AS uuid))
        ORDER BY COALESCE(p.settled_inr, 0) DESC, t.name ASC, t.id ASC
    """), {"start_utc": start_utc, "end_utc": end_utc, "scope_team": team_scope})).mappings().all()

    if not rows:
        raise LookupError("Authorized team scope was not found")

    maximum = Decimal(rows[0]["settled_inr"] or 0)
    winners = [] if maximum <= 0 else [
        {"team_id": str(row["team_id"]), "team_name": row["team_name"]}
        for row in rows if Decimal(row["settled_inr"] or 0) == maximum
    ]
    # The caller's scope bounds this aggregate. For a scoped token, this contains only its team.
    unsettled_count = sum(int(row["unsettled_count"] or 0) for row in rows)
    unsettled_reserved = sum((Decimal(row["unsettled_reserved_inr"] or 0) for row in rows), Decimal(0))
    return {
        "date": day.isoformat(),
        "timezone": "Asia/Kolkata",
        "interval_utc": {"start_inclusive": start_utc.isoformat(), "end_exclusive": end_utc.isoformat()},
        "scope": "all_teams" if team_scope is None else "authorized_team_only",
        "top_teams": winners,
        "settled_spend_inr": str(maximum),
        "unsettled_usage": {
            "attempt_count": unsettled_count,
            "reserved_inr_not_counted_as_spend": str(unsettled_reserved),
            "statuses": list(UNSETTLED_STATUSES),
        },
        "spend_basis": "usage_ledger.charge_inr grouped by usage_attempts.created_at",
    }
