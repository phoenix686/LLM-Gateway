"""Tenant-scoped provider origin for function calls."""
from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tool_call_origins",
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), primary_key=True),
        sa.Column("call_id", sa.String(256), primary_key=True),
        sa.Column("model_id", sa.String(128), sa.ForeignKey("models.id"), nullable=False),
        sa.Column("actual_model", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("expires_at > created_at"),
    )
    op.create_index("ix_tool_origins_expiry", "tool_call_origins", ["expires_at"])


def downgrade():
    op.drop_index("ix_tool_origins_expiry", table_name="tool_call_origins")
    op.drop_table("tool_call_origins")
