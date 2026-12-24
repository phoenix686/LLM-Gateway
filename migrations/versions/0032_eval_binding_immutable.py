"""Prevent an existing evaluation case from changing its pinned inputs."""
from alembic import op

revision = '0032'
down_revision = '0031'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''CREATE FUNCTION tomato_eval_binding_immutable() RETURNS trigger AS $$
        BEGIN
          IF ROW(NEW.id,NEW.run_id,NEW.case_id,NEW.prompt_version_id,NEW.model_id)
             IS DISTINCT FROM ROW(OLD.id,OLD.run_id,OLD.case_id,OLD.prompt_version_id,OLD.model_id)
          THEN RAISE EXCEPTION 'Evaluation case bindings are immutable'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql''')
    op.execute('''CREATE TRIGGER eval_result_binding_immutable BEFORE UPDATE ON eval_results
        FOR EACH ROW EXECUTE FUNCTION tomato_eval_binding_immutable()''')
    op.execute('''CREATE FUNCTION tomato_eval_run_binding_immutable() RETURNS trigger AS $$
        BEGIN
          IF ROW(NEW.id,NEW.team_id,NEW.dataset_id) IS DISTINCT FROM ROW(OLD.id,OLD.team_id,OLD.dataset_id)
          THEN RAISE EXCEPTION 'Evaluation run bindings are immutable'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql''')
    op.execute('''CREATE TRIGGER eval_run_binding_immutable BEFORE UPDATE ON eval_runs
        FOR EACH ROW EXECUTE FUNCTION tomato_eval_run_binding_immutable()''')


def downgrade():
    op.execute('DROP TRIGGER eval_run_binding_immutable ON eval_runs')
    op.execute('DROP FUNCTION tomato_eval_run_binding_immutable()')
    op.execute('DROP TRIGGER eval_result_binding_immutable ON eval_results')
    op.execute('DROP FUNCTION tomato_eval_binding_immutable()')
