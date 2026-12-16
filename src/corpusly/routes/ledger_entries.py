from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException

from corpusly.dependencies import (
    CachedBalanceDep,
    LedgerRepo,
    WorkspaceEditor,
    WorkspaceOwner,
    WorkspaceViewer,
)
from corpusly.errors import IdempotencyKeyReused, InsufficientFunds
from corpusly.schemas.ledger_entries import (
    CreditDataRequest,
    CreditEntryResponse,
    DebitDataRequest,
    DebitEntryResponse,
    LedgerBalanceResponse,
)

router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["ledger"])

# The role dependency runs first and 404s a workspace that doesn't exist or isn't
# the caller's (no members row either way), so routes don't look the workspace up.

@router.get('/balance')
def get_workspace_credit_balance(workspace_id: UUID, membership: WorkspaceViewer, balances: CachedBalanceDep) -> LedgerBalanceResponse:
    workspace_credit_balance = balances.get(workspace_id)
    return LedgerBalanceResponse(workspace_credit_balance=workspace_credit_balance)

@router.post('/credits')
def credit_into_ledger(workspace_id: UUID, membership: WorkspaceOwner, credit_data: CreditDataRequest, ledger: LedgerRepo) -> CreditEntryResponse:
    if credit_data.amount <= 0:
        raise  HTTPException(status_code=422, detail='Invalid credit amount')
    credit_entry = ledger.grant(workspace_id, credit_data.amount)
    return CreditEntryResponse(credit_entry=credit_entry)

@router.post('/debits')
def debit_into_ledger(workspace_id: UUID, membership: WorkspaceEditor, debit_data: DebitDataRequest, idempotency_key: Annotated[str, Header(min_length=1, max_length=255)], ledger: LedgerRepo) -> DebitEntryResponse:
    if debit_data.amount <= 0:
        raise HTTPException(status_code=422, detail='Invalid debit amount')
    try:
        debit_entry = ledger.debit(workspace_id, debit_data.amount, idempotency_key)
        return DebitEntryResponse(debit_entry=debit_entry)
    except InsufficientFunds as exc:
        # 409, not 422: the request is valid, it conflicts with the workspace's
        # current balance (the same request succeeds after a grant). Not 402:
        # "reserved for future use" in the spec, so client handling is inconsistent.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IdempotencyKeyReused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

