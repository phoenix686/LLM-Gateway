"""Auditable, idempotent operator reviews for financial reconciliation."""
from alembic import op
import sqlalchemy as sa

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "financial_reviews",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("attempt_id", sa.Uuid(), sa.ForeignKey("usage_attempts.id"), nullable=False),
        sa.Column("reviewer_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("action IN ('verified_usage','acknowledged_discrepancy')"),
        sa.UniqueConstraint("attempt_id", "action"),
    )
    op.execute("""
        CREATE TRIGGER financial_reviews_immutable BEFORE UPDATE OR DELETE ON financial_reviews
        FOR EACH ROW EXECUTE FUNCTION tomato_immutable_version()
    """)


def downgrade():
    op.execute("DROP TRIGGER financial_reviews_immutable ON financial_reviews")
    op.drop_table("financial_reviews")
