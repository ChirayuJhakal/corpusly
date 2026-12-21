import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from corpusly.cache.keys import balance_key
from corpusly.errors import IdempotencyKeyReused, InsufficientFunds
from corpusly.models.ledger_entries import EntryTypeEnum, LedgerEntries
from corpusly.models.workspaces import Workspaces
from corpusly.redis_client import after_commit, redis_client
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
        after_commit(self.session, lambda: redis_client.delete(balance_key(workspace_id)))
        return _to_ledger_entry(new_entry)

    def debit(self, workspace_id: uuid.UUID, amount: int, idempotency_key: str) -> LedgerEntrySchema:
        # Lock the workspace row first, so debits on the same workspace run one at a
        # time: a second debit waits here until the first commits or rolls back.
        # Why this row: it always exists (even before the first ledger entry) and it
        # is one row however long the ledger grows. Plain reads (GET /balance) don't
        # wait; only other lockers do. Debits on other workspaces never wait.
        # Why the read below is then correct: at READ COMMITTED each statement sees
        # everything committed before it started, so it includes the previous debit.
        # Without the lock: 12-18 of 50 concurrent debits of 10 succeeded against 100.
        # Keep this section short: every waiter holds a pool connection while it waits.
        self.session.execute(
            select(Workspaces.workspace_id)
            .where(Workspaces.workspace_id == workspace_id)
            .with_for_update()
        )
        # Idempotency lookup goes after the lock, not before: a retry that arrives
        # while the first request is still in flight waits on the lock, then sees
        # its committed row here and replays it. Looked up before the lock, both
        # would find nothing and the second INSERT would hit the UNIQUE constraint (500).
        # Debits are stored negative, so compare against -amount.
        existing_ledger_entry = self.session.scalar(
            select(LedgerEntries).where(
                LedgerEntries.workspace_id == workspace_id,
                LedgerEntries.idempotency_key == idempotency_key,
            )
        )
        if existing_ledger_entry is not None:
            if existing_ledger_entry.amount == -amount:
                return _to_ledger_entry(existing_ledger_entry)
            raise IdempotencyKeyReused(idempotency_key, -existing_ledger_entry.amount, amount)

        current_balance = self.get_balance(workspace_id)
        if current_balance < amount:
            raise InsufficientFunds(workspace_id, current_balance, amount)
        new_entry = LedgerEntries(
            amount=-amount,
            entry_type=EntryTypeEnum.debit,
            workspace_id=workspace_id,
            idempotency_key=idempotency_key,
        )
        self.session.add(new_entry)
        self.session.flush()
        after_commit(self.session, lambda: redis_client.delete(balance_key(workspace_id)))
        return _to_ledger_entry(new_entry)


