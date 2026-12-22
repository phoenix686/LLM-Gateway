"""Snapshot catalog changes and retain billing reconciliation metadata."""
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("model_prices", sa.Column("input_token_ceiling", sa.BigInteger(), nullable=True))
    op.execute("UPDATE model_prices SET input_token_ceiling=131072 WHERE source='synthetic-test-only'")
    op.add_column("usage_attempts", sa.Column("actual_model", sa.String(128), nullable=True))
    op.add_column("usage_attempts", sa.Column("reported_usage", sa.JSON(), nullable=True))
    op.add_column("usage_attempts", sa.Column("request_id", sa.Uuid(), nullable=True))
    op.add_column("usage_attempts", sa.Column("ordinal", sa.Integer(), nullable=True))
    op.create_unique_constraint("uq_request_attempt_ordinal", "usage_attempts", ["request_id", "ordinal"])
    op.create_table(
        "model_catalog_versions",
        sa.Column("model_id", sa.String(128), sa.ForeignKey("models.id"), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.execute("""
        INSERT INTO model_catalog_versions(model_id,version,snapshot)
        SELECT id,catalog_version,json_build_object(
          'provider',provider,'upstream_model_id',upstream_model_id,'enabled',enabled,
          'capabilities',capabilities,'context_window',context_window,'max_output_tokens',max_output_tokens,
          'latency_prior_ms',latency_prior_ms,'bootstrap_quality_rank',bootstrap_quality_rank)
        FROM models
    """)
    op.execute("""
        CREATE FUNCTION tomato_catalog_version() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF ROW(NEW.provider,NEW.upstream_model_id,NEW.enabled,NEW.capabilities::text,
                 NEW.context_window,NEW.max_output_tokens,NEW.latency_prior_ms,NEW.bootstrap_quality_rank)
             IS DISTINCT FROM
             ROW(OLD.provider,OLD.upstream_model_id,OLD.enabled,OLD.capabilities::text,
                 OLD.context_window,OLD.max_output_tokens,OLD.latency_prior_ms,OLD.bootstrap_quality_rank)
          THEN NEW.catalog_version := OLD.catalog_version + 1;
          ELSE NEW.catalog_version := OLD.catalog_version;
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER models_version_before BEFORE UPDATE ON models
        FOR EACH ROW EXECUTE FUNCTION tomato_catalog_version()
    """)
    op.execute("""
        CREATE FUNCTION tomato_catalog_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP='INSERT' OR NEW.catalog_version <> OLD.catalog_version THEN
            INSERT INTO model_catalog_versions(model_id,version,snapshot)
            VALUES (NEW.id,NEW.catalog_version,json_build_object(
              'provider',NEW.provider,'upstream_model_id',NEW.upstream_model_id,'enabled',NEW.enabled,
              'capabilities',NEW.capabilities,'context_window',NEW.context_window,'max_output_tokens',NEW.max_output_tokens,
              'latency_prior_ms',NEW.latency_prior_ms,'bootstrap_quality_rank',NEW.bootstrap_quality_rank));
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER models_version_after AFTER INSERT OR UPDATE ON models
        FOR EACH ROW EXECUTE FUNCTION tomato_catalog_snapshot()
    """)
    op.execute("""
        CREATE FUNCTION tomato_immutable_version() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'versioned records are immutable';
        END $$
    """)
    for table in ("model_prices", "fx_rates", "model_catalog_versions"):
        op.execute(f"""CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table}
                    FOR EACH ROW EXECUTE FUNCTION tomato_immutable_version()""")



def downgrade():
    for table in ("model_catalog_versions", "fx_rates", "model_prices"):
        op.execute(f"DROP TRIGGER {table}_immutable ON {table}")
    op.execute("DROP FUNCTION tomato_immutable_version()")
    op.execute("DROP TRIGGER models_version_after ON models")
    op.execute("DROP TRIGGER models_version_before ON models")
    op.execute("DROP FUNCTION tomato_catalog_snapshot()")
    op.execute("DROP FUNCTION tomato_catalog_version()")
    op.drop_table("model_catalog_versions")
    op.drop_constraint("uq_request_attempt_ordinal", "usage_attempts", type_="unique")
    for column in ("ordinal", "request_id", "reported_usage", "actual_model"):
        op.drop_column("usage_attempts", column)
    op.drop_column("model_prices", "input_token_ceiling")
