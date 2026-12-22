"""Scoped approved quality scores and streaming latency observations."""
from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("models", sa.Column("stream_ttft_ewma_ms", sa.Numeric(16, 3), nullable=True))
    op.add_column("models", sa.Column("stream_ttft_samples", sa.BigInteger(), nullable=False, server_default="0"))
    op.add_column("policies", sa.Column("quality_task", sa.String(128), nullable=True))
    op.add_column("policies", sa.Column("quality_prompt_version_id", sa.Uuid(), nullable=True))
    op.create_table(
        "approved_model_scores",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), nullable=False),
        sa.Column("task", sa.String(128), nullable=False),
        sa.Column("prompt_version_id", sa.Uuid(), nullable=False),
        sa.Column("model_id", sa.String(128), sa.ForeignKey("models.id"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("score", sa.Numeric(12, 9), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("score >= 0 AND score <= 1"),
    )
    op.create_index("ix_approved_scores_scope", "approved_model_scores",
                    ["team_id", "task", "prompt_version_id", "model_id", "approved_at"])


def downgrade():
    op.drop_index("ix_approved_scores_scope", table_name="approved_model_scores")
    op.drop_table("approved_model_scores")
    op.drop_column("policies", "quality_prompt_version_id")
    op.drop_column("policies", "quality_task")
    op.drop_column("models", "stream_ttft_samples")
    op.drop_column("models", "stream_ttft_ewma_ms")
