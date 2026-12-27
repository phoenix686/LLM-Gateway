"""Add separately scoped, revocable MCP analytics read tokens."""
from alembic import op
import sqlalchemy as sa

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mcp_read_tokens",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("token_digest", sa.String(64), nullable=False, unique=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), nullable=True),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("control_admins.id"), nullable=False),
        sa.Column("label", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_mcp_read_tokens_team", "mcp_read_tokens", ["team_id"])


def downgrade():
    op.drop_index("ix_mcp_read_tokens_team", table_name="mcp_read_tokens")
    op.drop_table("mcp_read_tokens")
