"""Milestone 1 initial schema."""
from alembic import op
import sqlalchemy as sa

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('teams', sa.Column('id', sa.Uuid(), primary_key=True), sa.Column('name', sa.String(128), nullable=False), sa.Column('rpm', sa.Integer(), nullable=False), sa.Column('budget_inr', sa.Numeric(24, 9), nullable=False), sa.Column('blocked_topics', sa.JSON(), nullable=False), sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.true()))
    op.create_table('team_keys', sa.Column('id', sa.Uuid(), primary_key=True), sa.Column('team_id', sa.Uuid(), sa.ForeignKey('teams.id'), nullable=False), sa.Column('digest', sa.String(64), nullable=False, unique=True), sa.Column('revoked_at', sa.DateTime(timezone=True)))
    op.create_table('models', sa.Column('id', sa.String(128), primary_key=True), sa.Column('provider', sa.String(32), nullable=False), sa.Column('upstream_model_id', sa.String(128), nullable=False), sa.Column('capabilities', sa.JSON(), nullable=False), sa.Column('enabled', sa.Boolean(), nullable=False))
    op.create_table('policies', sa.Column('id', sa.Uuid(), primary_key=True), sa.Column('team_id', sa.Uuid(), sa.ForeignKey('teams.id'), nullable=False), sa.Column('version', sa.Integer(), nullable=False), sa.Column('primary_model_id', sa.String(128), sa.ForeignKey('models.id'), nullable=False), sa.UniqueConstraint('team_id', 'version'))
    op.create_table('usage_ledger', sa.Column('id', sa.Uuid(), primary_key=True), sa.Column('team_id', sa.Uuid(), sa.ForeignKey('teams.id'), nullable=False), sa.Column('attempt_id', sa.Uuid(), nullable=False, unique=True), sa.Column('charge_tokens', sa.Integer()), sa.Column('charge_inr', sa.Numeric(24, 9)), sa.Column('source', sa.String(32), nullable=False))


def downgrade():
    for table in ('usage_ledger', 'policies', 'models', 'team_keys', 'teams'):
        op.drop_table(table)
