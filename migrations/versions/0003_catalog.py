"""Versioned catalog, team routing policy, and pricing/FX records."""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("models", sa.Column("context_window", sa.BigInteger(), nullable=True))
    op.add_column("models", sa.Column("max_output_tokens", sa.Integer(), nullable=True))
    op.add_column("models", sa.Column("latency_prior_ms", sa.Numeric(16, 3), nullable=True))
    op.add_column("models", sa.Column("latency_ewma_ms", sa.Numeric(16, 3), nullable=True))
    op.add_column("models", sa.Column("latency_samples", sa.BigInteger(), nullable=False, server_default="0"))
    op.add_column("models", sa.Column("bootstrap_quality_rank", sa.Integer(), nullable=True))
    op.add_column("models", sa.Column("approved_quality", sa.Numeric(12, 9), nullable=True))
    op.add_column("models", sa.Column("catalog_version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("policies", sa.Column("strategy", sa.String(20), nullable=False, server_default="cheapest"))
    op.add_column("policies", sa.Column("allowed_models", sa.JSON(), nullable=True))
    op.add_column("policies", sa.Column("fallback_enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("teams", sa.Column("token_budget", sa.BigInteger(), nullable=False, server_default="1000000"))
    op.create_table(
        "model_prices",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("model_id", sa.String(128), sa.ForeignKey("models.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("input_usd_per_million", sa.Numeric(24, 9), nullable=False),
        sa.Column("output_usd_per_million", sa.Numeric(24, 9), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("model_id", "version"),
        sa.CheckConstraint("input_usd_per_million >= 0 AND output_usd_per_million >= 0"),
    )
    op.create_table(
        "fx_rates",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False, unique=True),
        sa.Column("inr_per_usd", sa.Numeric(24, 9), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("inr_per_usd > 0"),
    )


def downgrade():
    op.drop_table("fx_rates")
    op.drop_table("model_prices")
    op.drop_column("teams", "token_budget")
    for column in ("fallback_enabled", "allowed_models", "strategy"):
        op.drop_column("policies", column)
    for column in ("catalog_version", "approved_quality", "bootstrap_quality_rank", "latency_samples",
                   "latency_ewma_ms", "latency_prior_ms", "max_output_tokens", "context_window"):
        op.drop_column("models", column)
