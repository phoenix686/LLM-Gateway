"""Record safe guardrail decisions, never request content."""
from alembic import op
import sqlalchemy as sa

revision = '0027'
down_revision = '0026'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('request_traces', sa.Column('guardrail', sa.String(32)))


def downgrade():
    op.drop_column('request_traces', 'guardrail')
