"""Add isolated synthetic refund orders, sessions and confirmations."""
from alembic import op
import sqlalchemy as sa

revision = '0037'
down_revision = '0036'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'mock_customers',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('login', sa.String(128), unique=True),
        sa.Column('password_hash', sa.String(256)),
        sa.CheckConstraint('(login IS NULL) = (password_hash IS NULL)'),
    )
    op.create_table(
        'mock_orders',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('customer_id', sa.Uuid(), sa.ForeignKey('mock_customers.id'), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('paid_paise', sa.BigInteger(), nullable=False),
        sa.Column('delivered_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('delivered', 'cancelled')"),
        sa.CheckConstraint('paid_paise BETWEEN 0 AND 1000000000'),
        sa.CheckConstraint("status <> 'delivered' OR delivered_at IS NOT NULL"),
    )
    op.create_index('ix_mock_orders_customer_id', 'mock_orders', ['customer_id'])
    op.create_table(
        'mock_sessions',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('customer_id', sa.Uuid(), sa.ForeignKey('mock_customers.id'), nullable=False),
        sa.Column('token_digest', sa.String(64), nullable=False, unique=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True)),
        sa.Column('gateway_calls', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint('gateway_calls >= 0'),
    )
    op.create_table(
        'mock_refund_proposals',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('session_id', sa.Uuid(), sa.ForeignKey('mock_sessions.id'), nullable=False),
        sa.Column('order_id', sa.Uuid(), sa.ForeignKey('mock_orders.id'), nullable=False),
        sa.Column('amount_paise', sa.BigInteger(), nullable=False),
        sa.Column('reason', sa.String(16), nullable=False),
        sa.Column('proposal_hash', sa.String(64), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('status', sa.String(16), nullable=False, server_default='PENDING'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('decided_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint('amount_paise > 0'),
        sa.CheckConstraint("reason IN ('damaged', 'cancelled')"),
        sa.CheckConstraint("status IN ('PENDING', 'APPROVED', 'DENIED')"),
    )
    op.create_table(
        'mock_refunds',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('order_id', sa.Uuid(), sa.ForeignKey('mock_orders.id'), nullable=False, unique=True),
        sa.Column('session_id', sa.Uuid(), sa.ForeignKey('mock_sessions.id'), nullable=False),
        sa.Column('proposal_id', sa.Uuid(), sa.ForeignKey('mock_refund_proposals.id'), nullable=False, unique=True),
        sa.Column('amount_paise', sa.BigInteger(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint('amount_paise > 0'),
    )


def downgrade():
    op.drop_table('mock_refunds')
    op.drop_table('mock_refund_proposals')
    op.drop_table('mock_sessions')
    op.drop_index('ix_mock_orders_customer_id', table_name='mock_orders')
    op.drop_table('mock_orders')
    op.drop_table('mock_customers')
