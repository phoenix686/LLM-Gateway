"""Add immutable cache billing rates to each new model-price snapshot."""
from alembic import op
import sqlalchemy as sa

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    for name in ("cache_read_usd_per_million", "cache_write_5m_usd_per_million",
                 "cache_write_1h_usd_per_million"):
        op.add_column("model_prices", sa.Column(name, sa.Numeric(24, 9), nullable=True))
        op.create_check_constraint("ck_model_prices_" + name, "model_prices", f"{name} >= 0")


def downgrade():
    for name in ("cache_write_1h_usd_per_million", "cache_write_5m_usd_per_million",
                 "cache_read_usd_per_million"):
        op.drop_constraint("ck_model_prices_" + name, "model_prices", type_="check")
        op.drop_column("model_prices", name)
