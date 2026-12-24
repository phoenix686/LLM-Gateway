"""Metadata-only, idempotent request trace projection."""
from alembic import op
import sqlalchemy as sa

revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('request_traces',
        sa.Column('event_id', sa.Uuid(), primary_key=True),
        sa.Column('request_id', sa.Uuid(), nullable=False, unique=True),
        sa.Column('team_id', sa.Uuid(), sa.ForeignKey('teams.id')),
        sa.Column('http_status', sa.Integer(), nullable=False),
        sa.Column('provider', sa.String(32)),
        sa.Column('cache_kind', sa.String(16)),
        sa.Column('fallback_count', sa.Integer()),
        sa.Column('latency_ms', sa.Float(), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('ix_request_traces_team_time', 'request_traces', ['team_id', 'started_at'])


def downgrade():
    op.drop_table('request_traces')
