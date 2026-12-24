"""Keep a safe cache eligibility denominator in request traces."""
from alembic import op
import sqlalchemy as sa

revision = '0029'
down_revision = '0028'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('request_traces', sa.Column('cache_eligible', sa.Boolean()))


def downgrade():
    op.drop_column('request_traces', 'cache_eligible')
