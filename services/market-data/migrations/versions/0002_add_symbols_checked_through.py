"""add symbols.checked_through

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable: a symbol never checked has no date, and the collection treats it as behind.
    op.add_column("symbols", sa.Column("checked_through", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("symbols", "checked_through")
