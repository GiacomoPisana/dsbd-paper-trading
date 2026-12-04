"""add account closure state

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('users', sa.Column('closure_attempts', sa.Integer(), server_default='0', nullable=False))
    op.add_column('users', sa.Column('closure_next_attempt_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('users', sa.Column('closure_last_error', sa.String(length=200), nullable=True))
    op.add_column('users', sa.Column('closure_request_id', sa.String(length=128), nullable=True))
    # Closures started before this revision: due now, so that the closure worker completes them.
    op.execute("UPDATE users SET closure_next_attempt_at = now() WHERE status = 'DELETING'")
    op.create_index('ix_users_closure_due', 'users', ['closure_next_attempt_at'], unique=False, postgresql_where=sa.text("status = 'DELETING'"))


def downgrade() -> None:
    op.drop_index('ix_users_closure_due', table_name='users', postgresql_where=sa.text("status = 'DELETING'"))
    op.drop_column('users', 'closure_request_id')
    op.drop_column('users', 'closure_last_error')
    op.drop_column('users', 'closure_next_attempt_at')
    op.drop_column('users', 'closure_attempts')
