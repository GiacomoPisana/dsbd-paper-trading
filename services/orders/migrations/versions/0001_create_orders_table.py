"""create orders table

Revision ID: 0001
Revises:
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('orders',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('idempotency_key', sa.String(length=128), nullable=False),
    sa.Column('request_hash', sa.String(length=64), nullable=False),
    sa.Column('symbol', sa.String(length=16), nullable=False),
    sa.Column('side', sa.String(length=4), nullable=False),
    sa.Column('quantity', sa.BigInteger(), nullable=False),
    sa.Column('status', sa.String(length=8), nullable=False),
    sa.Column('reject_reason', sa.String(length=32), nullable=True),
    sa.Column('price', sa.Numeric(precision=19, scale=4), nullable=True),
    sa.Column('price_date', sa.Date(), nullable=True),
    sa.Column('amount', sa.Numeric(precision=19, scale=4), nullable=True),
    sa.Column('cash_after', sa.Numeric(precision=19, scale=4), nullable=True),
    sa.Column('position_after', sa.BigInteger(), nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_error', sa.String(length=200), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("side IN ('BUY', 'SELL')", name=op.f('ck_orders_side')),
    sa.CheckConstraint("status <> 'EXECUTED' OR price IS NOT NULL", name=op.f('ck_orders_executed_has_price')),
    sa.CheckConstraint("status IN ('PENDING', 'EXECUTED', 'REJECTED')", name=op.f('ck_orders_status')),
    sa.CheckConstraint('quantity > 0', name=op.f('ck_orders_quantity_positive')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_orders')),
    sa.UniqueConstraint('user_id', 'idempotency_key', name='uq_orders_user_id_idempotency_key')
    )
    op.create_index('ix_orders_due', 'orders', ['next_attempt_at'], unique=False, postgresql_where=sa.text("status = 'PENDING'"))
    op.create_index('ix_orders_user_id_created_at', 'orders', ['user_id', sa.literal_column('created_at DESC')], unique=False)


def downgrade() -> None:
    op.drop_index('ix_orders_user_id_created_at', table_name='orders')
    op.drop_index('ix_orders_due', table_name='orders', postgresql_where=sa.text("status = 'PENDING'"))
    op.drop_table('orders')
