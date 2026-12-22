"""Block further admission after actual cost exceeds the reservation."""
from alembic import op
import sqlalchemy as sa

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("budget_periods", sa.Column("admission_blocked", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("usage_attempts", sa.Column("reservation_exceeded", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("usage_attempts", "reservation_exceeded")
    op.drop_column("budget_periods", "admission_blocked")
