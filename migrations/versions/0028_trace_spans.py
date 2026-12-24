"""Store bounded, payload-free gateway stage timings."""
from alembic import op
import sqlalchemy as sa

revision = '0028'
down_revision = '0027'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('trace_spans',
        sa.Column('event_id', sa.Uuid(), sa.ForeignKey('request_traces.event_id', ondelete='CASCADE'), primary_key=True),
        sa.Column('ordinal', sa.Integer(), primary_key=True),
        sa.Column('stage', sa.String(32), nullable=False),
        sa.Column('start_offset_ms', sa.Float(), nullable=False),
        sa.Column('duration_ms', sa.Float(), nullable=False))


def downgrade():
    op.drop_table('trace_spans')
