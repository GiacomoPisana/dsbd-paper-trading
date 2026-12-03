"""create portfolio tables

Revision ID: 0001
Revises:
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from alembic import op

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('applied_orders',
    sa.Column('order_id', sa.Uuid(), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('symbol', sa.String(length=16), nullable=False),
    sa.Column('side', sa.String(length=4), nullable=False),
    sa.Column('quantity', sa.BigInteger(), nullable=False),
    sa.Column('price', sa.Numeric(precision=19, scale=4), nullable=False),
    sa.Column('amount', sa.Numeric(precision=19, scale=4), nullable=False),
    sa.Column('outcome', sa.String(length=8), nullable=False),
    sa.Column('reject_reason', sa.String(length=32), nullable=True),
    sa.Column('cash_after', sa.Numeric(precision=19, scale=4), nullable=True),
    sa.Column('position_after', sa.BigInteger(), nullable=True),
    sa.Column('applied_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("outcome IN ('APPLIED', 'REJECTED')", name=op.f('ck_applied_orders_outcome')),
    sa.CheckConstraint("side IN ('BUY', 'SELL')", name=op.f('ck_applied_orders_side')),
    sa.CheckConstraint('quantity > 0 AND price > 0', name=op.f('ck_applied_orders_positive')),
    sa.PrimaryKeyConstraint('order_id', name=op.f('pk_applied_orders'))
    )
    op.create_index(op.f('ix_applied_orders_user_id'), 'applied_orders', ['user_id'], unique=False)
    op.create_table('portfolios',
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('status', sa.String(length=8), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('initial_capital', sa.Numeric(precision=19, scale=4), nullable=False),
    sa.Column('cash', sa.Numeric(precision=19, scale=4), nullable=False),
    sa.Column('opened_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status IN ('OPEN', 'CLOSED')", name=op.f('ck_portfolios_status')),
    sa.CheckConstraint('cash >= 0', name=op.f('ck_portfolios_cash_not_negative')),
    sa.PrimaryKeyConstraint('user_id', name=op.f('pk_portfolios'))
    )
    op.create_table('positions',
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('symbol', sa.String(length=16), nullable=False),
    sa.Column('quantity', sa.BigInteger(), nullable=False),
    sa.CheckConstraint('quantity >= 0', name=op.f('ck_positions_quantity_not_negative')),
    sa.ForeignKeyConstraint(['user_id'], ['portfolios.user_id'], name=op.f('fk_positions_user_id_portfolios')),
    sa.PrimaryKeyConstraint('user_id', 'symbol', name=op.f('pk_positions'))
    )


def downgrade() -> None:
    op.drop_table('positions')
    op.drop_table('portfolios')
    op.drop_index(op.f('ix_applied_orders_user_id'), table_name='applied_orders')
    op.drop_table('applied_orders')
