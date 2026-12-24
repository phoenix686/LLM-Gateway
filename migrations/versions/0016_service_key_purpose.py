"""Mark trusted service credentials independently of client-supplied headers."""
from alembic import op
import sqlalchemy as sa

revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('team_keys', sa.Column('purpose', sa.String(16), nullable=False, server_default='interactive'))
    op.create_check_constraint('ck_team_keys_purpose', 'team_keys', "purpose IN ('interactive','evaluation','shadow')")


def downgrade():
    op.drop_constraint('ck_team_keys_purpose', 'team_keys', type_='check')
    op.drop_column('team_keys', 'purpose')
