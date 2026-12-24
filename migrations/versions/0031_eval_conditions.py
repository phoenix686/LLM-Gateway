"""Persist the actual per-case generation conditions used by evaluations."""
from alembic import op
import sqlalchemy as sa

revision = '0031'
down_revision = '0030'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('eval_results', sa.Column('generation_conditions', sa.JSON()))


def downgrade():
    op.drop_column('eval_results', 'generation_conditions')
