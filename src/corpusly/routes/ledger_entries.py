from uuid import UUID

from fastapi import APIRouter, HTTPException

from corpusly.dependencies import LedgerRepo, WorkspaceRepo
from corpusly.errors import DebitContention, InsufficientFunds, WorkspaceNotFound
from corpusly.schemas.ledger_entries import (
    CreditDataRequest,
    CreditEntryResponse,
    DebitDataRequest,
    DebitEntryResponse,
    LedgerBalanceResponse,
)
from corpusly.services.ledger import debit_serializable

router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["ledger"])

@router.get('/balance')
def get_workspace_credit_balance(workspace_id: UUID, ledger: LedgerRepo, workspace: WorkspaceRepo) -> LedgerBalanceResponse:
    if workspace.get(workspace_id) is None:
        raise HTTPException(status_code=404, detail='Workspace doesnt exists')
    workspace_credit_balance = ledger.get_balance(workspace_id)
    return LedgerBalanceResponse(workspace_credit_balance=workspace_credit_balance)

@router.post('/credits')
def credit_into_ledger(workspace_id: UUID, credit_data: CreditDataRequest, ledger: LedgerRepo, workspace: WorkspaceRepo) -> CreditEntryResponse:
    if workspace.get(workspace_id) is None:
        raise HTTPException(status_code=404, detail='Workspace doesnt exists')
    if credit_data.amount <= 0:
        raise  HTTPException(status_code=422, detail='Invalid credit amount')
    credit_entry = ledger.grant(workspace_id, credit_data.amount)
    return CreditEntryResponse(credit_entry=credit_entry)

@router.post('/debits')
def debit_into_ledger(workspace_id: UUID, debit_data: DebitDataRequest) -> DebitEntryResponse:
    if debit_data.amount <= 0:
        raise HTTPException(status_code=422, detail='Invalid debit amount')
    try:
        debit_entry = debit_serializable(workspace_id, debit_data.amount)
        return DebitEntryResponse(debit_entry=debit_entry)
    except WorkspaceNotFound:
        raise HTTPException(status_code=404, detail='Workspace doesnt exists') from None
    except InsufficientFunds as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except DebitContention as exc:
        raise HTTPException(
            status_code=503, detail=str(exc), headers={"Retry-After": "1"}
        ) from exc
