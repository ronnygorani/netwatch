"""Pre-approval diff on changes.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-24
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("changes", sa.Column("preview", sa.JSON(), nullable=True))
    op.add_column("changes", sa.Column("preview_status", sa.String(length=16), nullable=True))
    op.add_column("changes", sa.Column("preview_error", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("changes", "preview_error")
    op.drop_column("changes", "preview_status")
    op.drop_column("changes", "preview")
