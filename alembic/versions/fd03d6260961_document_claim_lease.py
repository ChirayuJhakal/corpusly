"""document claim lease

Revision ID: fd03d6260961
Revises: 2254e51165f3
Create Date: 2026-12-21 22:24:36.257495

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'fd03d6260961'
down_revision: str | Sequence[str] | None = '2254e51165f3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("documents", sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("documents", sa.Column("claim_token", sa.Uuid(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("documents", "claim_token")
    op.drop_column("documents", "claimed_at")
