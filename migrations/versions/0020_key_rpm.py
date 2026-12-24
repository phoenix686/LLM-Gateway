"""Optional per-key rate limit; null inherits the team default."""
from alembic import op
import sqlalchemy as sa

revision = '0020'
down_revision = '0019'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('team_keys', sa.Column('rpm_limit', sa.Integer(), nullable=True))
    op.create_check_constraint('ck_team_key_rpm', 'team_keys', 'rpm_limit IS NULL OR rpm_limit >= 0')


def downgrade():
    op.drop_constraint('ck_team_key_rpm', 'team_keys', type_='check')
    op.drop_column('team_keys', 'rpm_limit')
