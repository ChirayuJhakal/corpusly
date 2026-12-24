import enum
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from corpusly.database import Base

if TYPE_CHECKING:  # for the annotation only; a runtime import would be circular
    from corpusly.models.workspaces import Workspaces


class DocumentStatusEnum(str, enum.Enum):
    pending = 'pending'
    processing = 'processing'
    ready = 'ready'
    failed = 'failed'

class Documents(Base):
    __tablename__ = 'documents'

    document_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=func.gen_random_uuid())
    document_name: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, server_default='')
    error: Mapped[str | None] = mapped_column(Text)
    document_status: Mapped[DocumentStatusEnum] = mapped_column(Enum(DocumentStatusEnum, name="document_status_enum", values_callable=lambda e: [m.value for m in e]), nullable=False, server_default='pending')
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey('workspaces.workspace_id', ondelete='CASCADE'))
    workspace: Mapped["Workspaces"] = relationship(back_populates='documents', lazy="raise")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_token: Mapped[UUID | None] = mapped_column(Uuid)
    __table_args__ = (
        Index("ix_documents_workspace_id_created_at", "workspace_id", "created_at"),
        Index(
            "ix_documents_pending_updated_at",
            "updated_at",
            postgresql_where=text("document_status = 'pending'"),
        ),
        UniqueConstraint('workspace_id', 'document_id', name='uq_documents_workspace_id_document_id'),
    )