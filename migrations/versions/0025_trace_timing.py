"""Record measured HTTP await time and its disclosed residual."""
from alembic import op
import sqlalchemy as sa

revision = '0025'
down_revision = '0024'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('request_traces', sa.Column('upstream_http_wait_ms', sa.Float()))
    op.add_column('request_traces', sa.Column('residual_elapsed_ms', sa.Float()))


def downgrade():
    op.drop_column('request_traces', 'residual_elapsed_ms')
    op.drop_column('request_traces', 'upstream_http_wait_ms')
