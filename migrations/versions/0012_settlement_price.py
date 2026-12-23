"""Record the exact immutable price tier used when actual usage is settled."""
from alembic import op
import sqlalchemy as sa

revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('usage_attempts', sa.Column('settlement_price', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('usage_attempts', 'settlement_price')
