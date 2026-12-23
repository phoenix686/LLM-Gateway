"""Tenant-scoped sanitized cache and explicit cache policy."""
from alembic import op
import sqlalchemy as sa

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.add_column("policies", sa.Column("cache_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("policies", sa.Column("cache_threshold", sa.Numeric(4, 3), nullable=False, server_default="0.950"))
    op.add_column("policies", sa.Column("cache_ttl_seconds", sa.Integer(), nullable=False, server_default="3600"))
    op.create_check_constraint("ck_policy_cache_threshold", "policies", "cache_threshold >= 0 AND cache_threshold <= 1")
    op.create_check_constraint("ck_policy_cache_ttl", "policies", "cache_ttl_seconds > 0 AND cache_ttl_seconds <= 86400")
    op.execute("""
        CREATE TABLE semantic_cache (
          id uuid PRIMARY KEY,
          team_id uuid NOT NULL REFERENCES teams(id),
          namespace_hash varchar(64) NOT NULL,
          exact_hash varchar(64) NOT NULL,
          sanitized_question text NOT NULL,
          sanitized_response json NOT NULL,
          embedding vector(384) NOT NULL,
          embedding_version varchar(128) NOT NULL,
          expires_at timestamptz NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE(team_id, namespace_hash, exact_hash)
        )
    """)
    op.create_index("ix_semantic_cache_scope_expiry", "semantic_cache", ["team_id", "namespace_hash", "expires_at"])


def downgrade():
    op.drop_index("ix_semantic_cache_scope_expiry", table_name="semantic_cache")
    op.drop_table("semantic_cache")
    op.drop_constraint("ck_policy_cache_ttl", "policies", type_="check")
    op.drop_constraint("ck_policy_cache_threshold", "policies", type_="check")
    op.drop_column("policies", "cache_ttl_seconds")
    op.drop_column("policies", "cache_threshold")
    op.drop_column("policies", "cache_enabled")
