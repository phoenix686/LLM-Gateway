"""Give legacy policies a migration-time topic baseline and snapshot new rows."""
from alembic import op

revision = '0024'
down_revision = '0023'
branch_labels = None
depends_on = None


def upgrade():
    # Historical topics were not versioned. Current team topics are the only
    # available baseline; no historical configuration is reconstructed.
    op.execute('ALTER TABLE policies DISABLE TRIGGER policies_immutable')
    op.execute('''UPDATE policies p SET blocked_topics_snapshot=t.blocked_topics FROM teams t
        WHERE p.team_id=t.id AND p.blocked_topics_snapshot IS NULL''')
    op.execute('ALTER TABLE policies ENABLE TRIGGER policies_immutable')
    op.execute('''CREATE FUNCTION tomato_policy_topic_default() RETURNS trigger AS $$
        BEGIN
          IF NEW.blocked_topics_snapshot IS NULL THEN
            SELECT blocked_topics INTO NEW.blocked_topics_snapshot FROM teams WHERE id=NEW.team_id;
          END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql''')
    op.execute('''CREATE TRIGGER policies_topic_default BEFORE INSERT ON policies
        FOR EACH ROW EXECUTE FUNCTION tomato_policy_topic_default()''')


def downgrade():
    op.execute('DROP TRIGGER policies_topic_default ON policies')
    op.execute('DROP FUNCTION tomato_policy_topic_default()')
