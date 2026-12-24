"""Record allow and deny decisions without request bodies."""
from alembic import op
import sqlalchemy as sa

revision = '0023'
down_revision = '0022'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('control_audit_events', sa.Column('decision', sa.String(8), nullable=False, server_default='allow'))
    op.create_check_constraint('ck_control_audit_decision', 'control_audit_events', "decision IN ('allow','deny')")


def downgrade():
    op.drop_constraint('ck_control_audit_decision', 'control_audit_events', type_='check')
    op.drop_column('control_audit_events', 'decision')
