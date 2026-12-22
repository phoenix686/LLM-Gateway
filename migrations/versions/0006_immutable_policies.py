"""Backfill legacy policy allowlists and make policy versions immutable."""
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    # Day 1 implicitly allowed all enabled catalog models. Preserve that behavior
    # as an explicit snapshot; an empty catalog remains an empty, fail-closed list.
    op.execute("""
        UPDATE policies SET allowed_models=COALESCE(
            (SELECT json_agg(id ORDER BY id) FROM models WHERE enabled = true), '[]'::json)
        WHERE allowed_models IS NULL
    """)
    op.execute("""
        CREATE TRIGGER policies_immutable BEFORE UPDATE OR DELETE ON policies
        FOR EACH ROW EXECUTE FUNCTION tomato_immutable_version()
    """)


def downgrade():
    op.execute("DROP TRIGGER policies_immutable ON policies")
