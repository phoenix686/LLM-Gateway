"""Record a safe provider failure class alongside each accounting attempt."""
from alembic import op
import sqlalchemy as sa

revision = '0026'
down_revision = '0025'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('usage_attempts', sa.Column('error_class', sa.String(32)))
    op.add_column('usage_attempts', sa.Column('attempt_elapsed_ms', sa.Float()))


def downgrade():
    op.drop_column('usage_attempts', 'attempt_elapsed_ms')
    op.drop_column('usage_attempts', 'error_class')
