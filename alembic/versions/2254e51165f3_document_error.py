"""document error

Revision ID: 2254e51165f3
Revises: 9e84a7c2307d
Create Date: 2026-12-21 17:43:51.031348

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '2254e51165f3'
down_revision: str | Sequence[str] | None = '9e84a7c2307d'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("documents", sa.Column("error", sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("documents", "error")
