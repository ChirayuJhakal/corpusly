"""document content and chunks

Revision ID: 9e84a7c2307d
Revises: 6cff223f8089
Create Date: 2026-12-20 11:39:12.691882

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '9e84a7c2307d'
down_revision: str | Sequence[str] | None = '6cff223f8089'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # NOT NULL with a server default: existing rows get '' instead of failing the ALTER.
    op.add_column(
        "documents",
        sa.Column("content", sa.Text(), nullable=False, server_default=""),
    )
    # The pair must be unique on documents so chunks can reference it.
    op.create_unique_constraint(
        "uq_documents_workspace_id_document_id", "documents", ["workspace_id", "document_id"]
    )
    op.create_table(
        "chunks",
        sa.Column("chunk_id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("chunk_id", name="pk_chunks"),
        # A rerun of the same document can't insert the same chunk twice.
        sa.UniqueConstraint("document_id", "chunk_index", name="uq_chunks_document_id_chunk_index"),
        # The chunk's workspace_id must be its document's: a mismatched pair is
        # rejected, so a search filtered by chunks.workspace_id can't return another
        # tenant's text. CASCADE: chunks are derived data and go with their document.
        sa.ForeignKeyConstraint(
            ["workspace_id", "document_id"],
            ["documents.workspace_id", "documents.document_id"],
            name="fk_chunks_workspace_id_document_id_documents",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("chunk_index >= 0", name="ck_chunks_chunk_index_non_negative"),
    )
    # No extra index yet: the cascade from documents finds chunks by document_id,
    # which leads the unique index. A workspace_id index waits for the search query.


def downgrade() -> None:
    """Downgrade schema."""
    # Reverse order: the chunks FK depends on the documents constraint.
    op.drop_table("chunks")
    op.drop_constraint("uq_documents_workspace_id_document_id", "documents", type_="unique")
    op.drop_column("documents", "content")
