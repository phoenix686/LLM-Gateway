"""Separate immutable policy creation from atomic activation."""
from alembic import op
import sqlalchemy as sa

revision = '0018'
down_revision = '0017'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('teams', sa.Column('active_policy_id', sa.Uuid(), nullable=True))
    op.create_unique_constraint('uq_policies_team_id', 'policies', ['team_id', 'id'])
    op.create_foreign_key('fk_team_active_policy', 'teams', 'policies',
                          ['id', 'active_policy_id'], ['team_id', 'id'])
    op.execute('''UPDATE teams t SET active_policy_id=(SELECT p.id FROM policies p
        WHERE p.team_id=t.id ORDER BY p.version DESC LIMIT 1)''')


def downgrade():
    op.drop_constraint('fk_team_active_policy', 'teams', type_='foreignkey')
    op.drop_constraint('uq_policies_team_id', 'policies', type_='unique')
    op.drop_column('teams', 'active_policy_id')
