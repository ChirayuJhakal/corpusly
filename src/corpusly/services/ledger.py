import logging
import random
import time
from uuid import UUID

from psycopg.errors import SerializationFailure
from sqlalchemy.exc import OperationalError

from corpusly.config import settings
from corpusly.database import SerializableSessionMaker
from corpusly.errors import DebitContention, WorkspaceNotFound
from corpusly.repositories.ledger import LedgerRepository
from corpusly.repositories.workspaces import WorkspaceRepository
from corpusly.schemas.ledger_entries import LedgerEntrySchema

logger = logging.getLogger(__name__)


def debit_serializable(workspace_id: UUID, amount: int) -> LedgerEntrySchema:
    for attempt in range(1, settings.max_retry_attempts + 1):
        try:
            with SerializableSessionMaker.begin() as session:
                if WorkspaceRepository(session).get(workspace_id) is None:
                    raise WorkspaceNotFound(workspace_id)
                return LedgerRepository(session).debit(workspace_id, amount)
        except OperationalError as exc:
            # Only 40001 is retried. InsufficientFunds / WorkspaceNotFound pass through
            # (the with block rolls back), and so does any other database error.
            if not isinstance(exc.orig, SerializationFailure):
                raise
            if attempt == settings.max_retry_attempts:
                raise DebitContention(workspace_id, attempt) from exc
            delay_ms = _backoff_ms(attempt)
            logger.warning(
                "debit serialization failure, retry %d workspace=%s after %.1f ms",
                attempt,
                workspace_id,
                delay_ms,
            )
            time.sleep(delay_ms / 1000)
    raise AssertionError("unreachable: the last attempt returns or raises")


def _backoff_ms(attempt: int) -> float:
    # Exponential growth spaces out successive attempts; the random part ("full
    # jitter") spreads out the many requests that lost the SAME round, so they
    # don't all come back at the same instant and collide again.
    ceiling = min(settings.retry_max_delay_ms, settings.retry_base_delay_ms * 2 ** (attempt - 1))
    return random.uniform(0, ceiling)
