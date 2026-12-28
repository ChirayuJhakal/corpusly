"""pending sweep index

Revision ID: 0734cc8aa6a8
Revises: fd03d6260961
Create Date: 2026-12-24 18:42:32.707092

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '0734cc8aa6a8'
down_revision: str | Sequence[str] | None = 'fd03d6260961'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(
        "ix_documents_pending_updated_at",
        "documents",
        ["updated_at"],
        postgresql_where=sa.text("document_status = 'pending'"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_documents_pending_updated_at", table_name="documents")
