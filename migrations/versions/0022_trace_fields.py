"""Add safe request outcomes and timing to metadata-only traces."""
from alembic import op
import sqlalchemy as sa

revision = '0022'
down_revision = '0021'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('request_traces', sa.Column('outcome', sa.String(16)))
    op.add_column('request_traces', sa.Column('ttft_ms', sa.Float()))
    op.add_column('request_traces', sa.Column('requested_model', sa.String(128)))
    op.add_column('request_traces', sa.Column('prompt_version', sa.Integer()))
    op.add_column('request_traces', sa.Column('privacy_detected', sa.Boolean()))


def downgrade():
    for column in ('privacy_detected', 'prompt_version', 'requested_model', 'ttft_ms', 'outcome'):
        op.drop_column('request_traces', column)
