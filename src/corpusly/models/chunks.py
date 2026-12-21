from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from corpusly.database import Base


class Chunks(Base):
    __tablename__ = 'chunks'
    chunk_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=func.gen_random_uuid())
    workspace_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    document_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint('document_id', 'chunk_index', name='uq_chunks_document_id_chunk_index'),
        ForeignKeyConstraint(
            ['workspace_id', 'document_id'],
            ['documents.workspace_id', 'documents.document_id'],
            name='fk_chunks_workspace_id_document_id_documents',
            ondelete='CASCADE',
        ),
        CheckConstraint('chunk_index >= 0', name='ck_chunks_chunk_index_non_negative'),
    )
