"""Make terminal evaluations immutable and prohibit automatic paid replay."""
from alembic import op

revision = '0033'
down_revision = '0032'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''CREATE OR REPLACE FUNCTION tomato_eval_binding_immutable() RETURNS trigger AS $$
        BEGIN
          IF ROW(NEW.id,NEW.run_id,NEW.case_id,NEW.prompt_version_id,NEW.model_id)
             IS DISTINCT FROM ROW(OLD.id,OLD.run_id,OLD.case_id,OLD.prompt_version_id,OLD.model_id)
          THEN RAISE EXCEPTION 'Evaluation case bindings are immutable'; END IF;
          IF OLD.status IN ('COMPLETED','FAILED','INTERRUPTED') AND to_jsonb(NEW) IS DISTINCT FROM to_jsonb(OLD)
          THEN RAISE EXCEPTION 'Terminal evaluation cases are immutable'; END IF;
          IF NEW.status <> OLD.status AND NOT (
              (OLD.status='PENDING' AND NEW.status='RUNNING') OR
              (OLD.status='RUNNING' AND NEW.status IN ('COMPLETED','FAILED','INTERRUPTED')))
          THEN RAISE EXCEPTION 'Invalid evaluation case transition'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql''')
    op.execute('''CREATE OR REPLACE FUNCTION tomato_eval_run_binding_immutable() RETURNS trigger AS $$
        BEGIN
          IF ROW(NEW.id,NEW.team_id,NEW.dataset_id) IS DISTINCT FROM ROW(OLD.id,OLD.team_id,OLD.dataset_id)
          THEN RAISE EXCEPTION 'Evaluation run bindings are immutable'; END IF;
          IF OLD.status IN ('COMPLETED','PARTIAL','FAILED') AND to_jsonb(NEW) IS DISTINCT FROM to_jsonb(OLD)
          THEN RAISE EXCEPTION 'Terminal evaluation runs are immutable'; END IF;
          IF NEW.status <> OLD.status AND NOT (
              (OLD.status='PENDING' AND NEW.status IN ('RUNNING','FAILED')) OR
              (OLD.status='RUNNING' AND NEW.status IN ('COMPLETED','PARTIAL','FAILED')))
          THEN RAISE EXCEPTION 'Invalid evaluation run transition'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql''')


def downgrade():
    # Restore the binding-only guards from revision 0032.
    op.execute('''CREATE OR REPLACE FUNCTION tomato_eval_binding_immutable() RETURNS trigger AS $$
        BEGIN
          IF ROW(NEW.id,NEW.run_id,NEW.case_id,NEW.prompt_version_id,NEW.model_id)
             IS DISTINCT FROM ROW(OLD.id,OLD.run_id,OLD.case_id,OLD.prompt_version_id,OLD.model_id)
          THEN RAISE EXCEPTION 'Evaluation case bindings are immutable'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql''')
    op.execute('''CREATE OR REPLACE FUNCTION tomato_eval_run_binding_immutable() RETURNS trigger AS $$
        BEGIN
          IF ROW(NEW.id,NEW.team_id,NEW.dataset_id) IS DISTINCT FROM ROW(OLD.id,OLD.team_id,OLD.dataset_id)
          THEN RAISE EXCEPTION 'Evaluation run bindings are immutable'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql''')
