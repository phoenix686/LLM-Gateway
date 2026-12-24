"""Enforce dataset and prompt ownership for every evaluation result."""
from alembic import op

revision = '0035'
down_revision = '0034'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''CREATE OR REPLACE FUNCTION tomato_eval_result_membership_guard() RETURNS trigger AS $$
        DECLARE run_status text; run_team uuid; run_dataset uuid; case_dataset uuid; prompt_team uuid;
        BEGIN
          IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Evaluation results cannot be deleted'; END IF;
          SELECT status,team_id,dataset_id INTO run_status,run_team,run_dataset
            FROM eval_runs WHERE id=NEW.run_id FOR SHARE;
          IF run_status IS DISTINCT FROM 'PENDING' THEN RAISE EXCEPTION 'Evaluation run has started'; END IF;
          SELECT dataset_id INTO case_dataset FROM eval_cases WHERE id=NEW.case_id;
          SELECT t.team_id INTO prompt_team FROM prompt_versions v
            JOIN prompt_templates t ON t.id=v.template_id WHERE v.id=NEW.prompt_version_id;
          IF case_dataset IS DISTINCT FROM run_dataset OR prompt_team IS DISTINCT FROM run_team
          THEN RAISE EXCEPTION 'Evaluation result scope mismatch'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql''')


def downgrade():
    op.execute('''CREATE OR REPLACE FUNCTION tomato_eval_result_membership_guard() RETURNS trigger AS $$
        DECLARE run_status text;
        BEGIN
          IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Evaluation results cannot be deleted'; END IF;
          SELECT status INTO run_status FROM eval_runs WHERE id=NEW.run_id FOR SHARE;
          IF run_status IS DISTINCT FROM 'PENDING' THEN RAISE EXCEPTION 'Evaluation run has started'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql''')
