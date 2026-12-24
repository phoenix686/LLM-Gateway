"""Add team-scoped application session correlation to request traces."""
from alembic import op
import sqlalchemy as sa

revision = '0036'
down_revision = '0035'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('request_traces', sa.Column('session_ref', sa.String(64)))
    op.create_index('ix_request_traces_team_session_time', 'request_traces',
                    ['team_id', 'session_ref', 'started_at'])


def downgrade():
    op.drop_index('ix_request_traces_team_session_time', table_name='request_traces')
    op.drop_column('request_traces', 'session_ref')
