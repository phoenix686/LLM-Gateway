"""Add immutable tenant-scoped prompt versions and deployment pointers."""
from alembic import op
import sqlalchemy as sa

revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'prompt_templates',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('team_id', sa.Uuid(), sa.ForeignKey('teams.id'), nullable=False),
        sa.Column('name', sa.String(128), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('team_id', 'name'),
        sa.UniqueConstraint('team_id', 'id'),
    )
    op.create_table(
        'prompt_versions',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('template_id', sa.Uuid(), sa.ForeignKey('prompt_templates.id'), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('variables_schema', sa.JSON(), nullable=False),
        sa.Column('created_by', sa.String(128), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('template_id', 'version'),
        sa.UniqueConstraint('template_id', 'id'),
        sa.CheckConstraint('version > 0'),
    )
    op.create_table(
        'prompt_deployments',
        sa.Column('template_id', sa.Uuid(), primary_key=True),
        sa.Column('label', sa.String(64), primary_key=True),
        sa.Column('active_version_id', sa.Uuid(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(['template_id', 'active_version_id'], ['prompt_versions.template_id', 'prompt_versions.id']),
    )
    op.execute('''CREATE TRIGGER prompt_versions_immutable BEFORE UPDATE OR DELETE ON prompt_versions
        FOR EACH ROW EXECUTE FUNCTION tomato_immutable_version()''')


def downgrade():
    op.drop_table('prompt_deployments')
    op.drop_table('prompt_versions')
    op.drop_table('prompt_templates')
