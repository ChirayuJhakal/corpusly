import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from corpusly.database import Base

if TYPE_CHECKING:  # for the annotation only; a runtime import would be circular
    from corpusly.models.documents import Documents
    from corpusly.models.ledger_entries import LedgerEntries


class Workspaces(Base):
    __tablename__ = 'workspaces'

    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=func.gen_random_uuid())
    workspace_name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    documents: Mapped[list["Documents"]] = relationship(back_populates='workspace', passive_deletes=True, order_by='[asc(Documents.created_at), Documents.document_id]', lazy="raise")
    ledger_entries: Mapped[list["LedgerEntries"]] = relationship(back_populates='workspace', passive_deletes= 'all', lazy='raise')
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
