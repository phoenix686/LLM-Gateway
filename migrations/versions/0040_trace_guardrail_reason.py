"""Record bounded, non-sensitive privacy failure reasons in traces."""
from alembic import op
import sqlalchemy as sa

revision = '0040'
down_revision = '0039'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('request_traces', sa.Column('guardrail_reason', sa.String(32)))


def downgrade():
    op.drop_column('request_traces', 'guardrail_reason')
