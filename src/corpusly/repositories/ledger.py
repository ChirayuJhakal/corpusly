import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from corpusly.errors import InsufficientFunds
from corpusly.models.ledger_entries import EntryTypeEnum, LedgerEntries
from corpusly.schemas.ledger_entries import LedgerEntrySchema


def _to_ledger_entry(ledger_entry: LedgerEntries) -> LedgerEntrySchema:
    return LedgerEntrySchema(
        workspace_id=str(ledger_entry.workspace_id),
        amount=ledger_entry.amount,
        entry_type=ledger_entry.entry_type,
        entry_id=str(ledger_entry.entry_id),
        created_at=ledger_entry.created_at
    )

class LedgerRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get_balance(self, workspace_id: uuid.UUID) -> int:
        stmt = (select(func.coalesce(func.sum(LedgerEntries.amount), 0)).where(LedgerEntries.workspace_id == workspace_id))
        # Postgres returns SUM(bigint) as numeric (so a huge sum can't overflow),
        # which psycopg loads as Decimal. Credits are whole numbers: convert back.
        return int(self.session.scalar(stmt))

    def grant(self, workspace_id: uuid.UUID, amount: int) -> LedgerEntrySchema:
        new_entry = LedgerEntries(amount=amount, entry_type=EntryTypeEnum.grant, workspace_id=workspace_id)
        self.session.add(new_entry)
        self.session.flush()
        return _to_ledger_entry(new_entry)

    def debit(self, workspace_id: uuid.UUID, amount: int) -> LedgerEntrySchema:
        current_balance = self.get_balance(workspace_id) # RACE Condition
        if current_balance < amount:
            raise InsufficientFunds(workspace_id, current_balance, amount)
        new_entry = LedgerEntries(amount=-amount, entry_type=EntryTypeEnum.debit, workspace_id=workspace_id)
        self.session.add(new_entry)
        self.session.flush()
        return _to_ledger_entry(new_entry)


