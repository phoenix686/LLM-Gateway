"""Record when each measured provider latency sample was last observed."""
from alembic import op
import sqlalchemy as sa

revision = '0030'
down_revision = '0029'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('models', sa.Column('latency_observed_at', sa.DateTime(timezone=True)))
    op.add_column('models', sa.Column('stream_ttft_observed_at', sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column('models', 'stream_ttft_observed_at')
    op.drop_column('models', 'latency_observed_at')
