"""Authoritative budget periods and per-attempt reservations."""
from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "budget_periods",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), nullable=True),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("limit_tokens", sa.BigInteger(), nullable=False),
        sa.Column("limit_inr", sa.Numeric(24, 9), nullable=False),
        sa.Column("spent_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("spent_inr", sa.Numeric(24, 9), nullable=False, server_default="0"),
        sa.Column("reserved_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("reserved_inr", sa.Numeric(24, 9), nullable=False, server_default="0"),
        sa.CheckConstraint("limit_tokens >= 0 AND limit_inr >= 0"),
        sa.CheckConstraint("spent_tokens >= 0 AND spent_inr >= 0 AND reserved_tokens >= 0 AND reserved_inr >= 0"),
        sa.CheckConstraint("period_end > period_start"),
    )
    op.create_index("uq_team_budget_period", "budget_periods", ["team_id", "period_start"],
                    unique=True, postgresql_where=sa.text("team_id IS NOT NULL"))
    op.create_index("uq_global_budget_period", "budget_periods", ["period_start"],
                    unique=True, postgresql_where=sa.text("team_id IS NULL"))
    op.create_table(
        "usage_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), nullable=False),
        sa.Column("team_period_id", sa.Uuid(), sa.ForeignKey("budget_periods.id"), nullable=False),
        sa.Column("global_period_id", sa.Uuid(), sa.ForeignKey("budget_periods.id"), nullable=False),
        sa.Column("reserved_tokens", sa.BigInteger(), nullable=False),
        sa.Column("reserved_inr", sa.Numeric(24, 9), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("actual_tokens", sa.BigInteger(), nullable=True),
        sa.Column("actual_inr", sa.Numeric(24, 9), nullable=True),
        sa.Column("price_snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("reserved_tokens >= 0 AND reserved_inr >= 0"),
        sa.CheckConstraint("status IN ('PREPARED','POSSIBLY_SENT','SETTLED','RELEASED','UNKNOWN')"),
    )


def downgrade():
    op.drop_table("usage_attempts")
    op.drop_index("uq_global_budget_period", table_name="budget_periods")
    op.drop_index("uq_team_budget_period", table_name="budget_periods")
    op.drop_table("budget_periods")
