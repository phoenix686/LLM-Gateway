"""Allow metadata-only audit records for global catalog changes."""
from alembic import op
import sqlalchemy as sa

revision = '0021'
down_revision = '0020'
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column('control_audit_events', 'team_id', nullable=True)
    op.add_column('control_audit_events', sa.Column('target_model_id', sa.String(128), nullable=True))


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM control_audit_events WHERE team_id IS NULL)
        THEN RAISE EXCEPTION 'Global audit records prevent downgrade'; END IF; END $$""")
    op.drop_column('control_audit_events', 'target_model_id')
    op.alter_column('control_audit_events', 'team_id', nullable=False)
