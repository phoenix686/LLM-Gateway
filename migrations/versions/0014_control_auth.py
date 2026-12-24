"""Control-plane administrators, revocable sessions, and metadata-only audit."""
from alembic import op
import sqlalchemy as sa

revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('control_admins',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('login', sa.String(128), nullable=False, unique=True),
        sa.Column('password_hash', sa.String(256), nullable=False),
        sa.Column('role', sa.String(16), nullable=False),
        sa.Column('team_id', sa.Uuid(), sa.ForeignKey('teams.id')),
        sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.CheckConstraint("role IN ('admin','viewer')"))
    op.create_table('control_sessions',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('admin_id', sa.Uuid(), sa.ForeignKey('control_admins.id'), nullable=False),
        sa.Column('digest', sa.String(64), nullable=False, unique=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True)))
    op.create_index('ix_control_sessions_admin', 'control_sessions', ['admin_id'])
    op.create_table('control_audit_events',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('actor_id', sa.Uuid(), sa.ForeignKey('control_admins.id'), nullable=False),
        sa.Column('team_id', sa.Uuid(), sa.ForeignKey('teams.id'), nullable=False),
        sa.Column('action', sa.String(64), nullable=False),
        sa.Column('target_id', sa.Uuid()),
        sa.Column('version', sa.Integer()),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))


def downgrade():
    op.drop_table('control_audit_events')
    op.drop_table('control_sessions')
    op.drop_table('control_admins')
