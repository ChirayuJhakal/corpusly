import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from corpusly.database import Base

if TYPE_CHECKING:
    from corpusly.models.workspaces import Workspaces

class EntryTypeEnum(str, enum.Enum):
    grant = 'grant'
    debit = 'debit'

class LedgerEntries(Base):
    __tablename__ = 'ledger_entries'

    entry_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=func.gen_random_uuid())
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    entry_type: Mapped[EntryTypeEnum] = mapped_column(Enum(EntryTypeEnum, name="entry_type_enum", values_callable=lambda e: [m.value for m in e]), nullable=False)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('workspaces.workspace_id', ondelete='RESTRICT'))
    workspace: Mapped["Workspaces"] = relationship(back_populates='ledger_entries', lazy='raise')
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (
        Index("ix_ledger_entries_workspace_id", "workspace_id"),
        CheckConstraint(
            "(entry_type = 'grant' AND amount > 0) OR (entry_type = 'debit' AND amount < 0)",
            name="ck_ledger_entries_amount_sign",
        ),
        CheckConstraint("entry_type = 'grant' OR idempotency_key IS NOT NULL", name='ck_ledger_entries_debit_has_idempotency_key'),
        UniqueConstraint('idempotency_key', 'workspace_id', name='uq_ledger_entries_workspace_id_idempotency_key')
    )
