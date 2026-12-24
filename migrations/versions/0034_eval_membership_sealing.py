"""Seal dataset membership and prevent adding cases after a run starts."""
from alembic import op
import sqlalchemy as sa

revision = '0034'
down_revision = '0033'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('eval_datasets', sa.Column('sealed', sa.Boolean(), nullable=False, server_default=sa.true()))
    op.execute('DROP TRIGGER eval_datasets_immutable ON eval_datasets')
    op.execute('''CREATE FUNCTION tomato_eval_dataset_seal() RETURNS trigger AS $$
        BEGIN
          IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Evaluation datasets are immutable'; END IF;
          IF NOT OLD.sealed AND NEW.sealed AND
             (to_jsonb(NEW)-'sealed') IS NOT DISTINCT FROM (to_jsonb(OLD)-'sealed')
          THEN RETURN NEW; END IF;
          RAISE EXCEPTION 'Evaluation datasets are immutable';
        END; $$ LANGUAGE plpgsql''')
    op.execute('''CREATE TRIGGER eval_datasets_immutable BEFORE UPDATE OR DELETE ON eval_datasets
        FOR EACH ROW EXECUTE FUNCTION tomato_eval_dataset_seal()''')
    op.execute('''CREATE FUNCTION tomato_eval_case_insert_guard() RETURNS trigger AS $$
        DECLARE is_sealed boolean;
        BEGIN
          SELECT sealed INTO is_sealed FROM eval_datasets WHERE id=NEW.dataset_id FOR SHARE;
          IF is_sealed IS DISTINCT FROM FALSE THEN RAISE EXCEPTION 'Evaluation dataset is sealed'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql''')
    op.execute('''CREATE TRIGGER eval_case_insert_guard BEFORE INSERT ON eval_cases
        FOR EACH ROW EXECUTE FUNCTION tomato_eval_case_insert_guard()''')
    op.execute('''CREATE FUNCTION tomato_eval_result_membership_guard() RETURNS trigger AS $$
        DECLARE run_status text;
        BEGIN
          IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Evaluation results cannot be deleted'; END IF;
          SELECT status INTO run_status FROM eval_runs WHERE id=NEW.run_id FOR SHARE;
          IF run_status IS DISTINCT FROM 'PENDING' THEN RAISE EXCEPTION 'Evaluation run has started'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql''')
    op.execute('''CREATE TRIGGER eval_result_membership_guard BEFORE INSERT OR DELETE ON eval_results
        FOR EACH ROW EXECUTE FUNCTION tomato_eval_result_membership_guard()''')


def downgrade():
    op.execute('DROP TRIGGER eval_result_membership_guard ON eval_results')
    op.execute('DROP FUNCTION tomato_eval_result_membership_guard()')
    op.execute('DROP TRIGGER eval_case_insert_guard ON eval_cases')
    op.execute('DROP FUNCTION tomato_eval_case_insert_guard()')
    op.execute('DROP TRIGGER eval_datasets_immutable ON eval_datasets')
    op.execute('DROP FUNCTION tomato_eval_dataset_seal()')
    op.execute('''CREATE TRIGGER eval_datasets_immutable BEFORE UPDATE OR DELETE ON eval_datasets
        FOR EACH ROW EXECUTE FUNCTION tomato_immutable_version()''')
    op.drop_column('eval_datasets', 'sealed')
