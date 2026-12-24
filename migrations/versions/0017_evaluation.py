"""Durable evaluation datasets, runs and individually pinned results."""
from alembic import op
import sqlalchemy as sa

revision = '0017'
down_revision = '0016'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('eval_datasets',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('team_id', sa.Uuid(), sa.ForeignKey('teams.id'), nullable=False),
        sa.Column('name', sa.String(128), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('team_id', 'name', 'version'),
        sa.CheckConstraint('version > 0'))
    op.create_table('eval_cases',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('dataset_id', sa.Uuid(), sa.ForeignKey('eval_datasets.id'), nullable=False),
        sa.Column('ordinal', sa.Integer(), nullable=False),
        sa.Column('category', sa.String(64), nullable=False),
        sa.Column('input', sa.JSON(), nullable=False),
        sa.Column('expected', sa.JSON(), nullable=False),
        sa.UniqueConstraint('dataset_id', 'ordinal'))
    op.create_table('eval_runs',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('team_id', sa.Uuid(), sa.ForeignKey('teams.id'), nullable=False),
        sa.Column('dataset_id', sa.Uuid(), sa.ForeignKey('eval_datasets.id'), nullable=False),
        sa.Column('status', sa.String(16), nullable=False, server_default='PENDING'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('finished_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('PENDING','RUNNING','COMPLETED','PARTIAL','FAILED')"))
    op.create_table('eval_results',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('run_id', sa.Uuid(), sa.ForeignKey('eval_runs.id'), nullable=False),
        sa.Column('case_id', sa.Uuid(), sa.ForeignKey('eval_cases.id'), nullable=False),
        sa.Column('prompt_version_id', sa.Uuid(), sa.ForeignKey('prompt_versions.id'), nullable=False),
        sa.Column('model_id', sa.String(128), sa.ForeignKey('models.id'), nullable=False),
        sa.Column('status', sa.String(16), nullable=False, server_default='PENDING'),
        sa.Column('score', sa.JSON()),
        sa.Column('latency_ms', sa.Float()),
        sa.Column('cost_inr', sa.Numeric(24, 9)),
        sa.Column('usage_source', sa.String(32)),
        sa.Column('request_id', sa.Uuid()),
        sa.Column('started_at', sa.DateTime(timezone=True)),
        sa.Column('finished_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('run_id', 'case_id', 'prompt_version_id', 'model_id'),
        sa.CheckConstraint("status IN ('PENDING','RUNNING','COMPLETED','FAILED','INTERRUPTED')"))
    op.create_index('ix_eval_results_pending', 'eval_results', ['status', 'run_id'])
    for table in ('eval_datasets', 'eval_cases'):
        op.execute(f'''CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION tomato_immutable_version()''')


def downgrade():
    op.drop_table('eval_results')
    op.drop_table('eval_runs')
    op.drop_table('eval_cases')
    op.drop_table('eval_datasets')
