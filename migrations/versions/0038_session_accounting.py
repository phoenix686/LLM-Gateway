"""Persist team-scoped synthetic session and attempt correlation."""
from alembic import op
import sqlalchemy as sa

revision = '0038'
down_revision = '0037'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('mock_sessions', sa.Column('team_id', sa.Uuid(), sa.ForeignKey('teams.id')))
    op.add_column('mock_sessions', sa.Column('session_ref', sa.String(64)))
    op.create_index('uq_mock_sessions_team_ref', 'mock_sessions', ['team_id', 'session_ref'], unique=True)
    op.create_check_constraint(
        'ck_mock_sessions_team_ref', 'mock_sessions',
        '(team_id IS NULL AND session_ref IS NULL) OR (team_id IS NOT NULL AND session_ref IS NOT NULL)',
    )
    op.add_column('usage_attempts', sa.Column('session_ref', sa.String(64)))
    op.create_index('ix_usage_attempts_team_session', 'usage_attempts', ['team_id', 'session_ref'])
    op.execute('''UPDATE usage_attempts a SET session_ref=t.session_ref FROM request_traces t
        WHERE a.team_id=t.team_id AND a.request_id=t.request_id AND t.session_ref IS NOT NULL''')


def downgrade():
    op.drop_index('ix_usage_attempts_team_session', table_name='usage_attempts')
    op.drop_column('usage_attempts', 'session_ref')
    op.drop_constraint('ck_mock_sessions_team_ref', 'mock_sessions', type_='check')
    op.drop_index('uq_mock_sessions_team_ref', table_name='mock_sessions')
    op.drop_column('mock_sessions', 'session_ref')
    op.drop_column('mock_sessions', 'team_id')
