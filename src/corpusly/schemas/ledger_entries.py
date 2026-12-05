from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class LedgerEntrySchema(BaseModel):
    entry_id: str
    amount: int
    entry_type: Literal['grant', 'debit']
    workspace_id: str
    created_at: datetime

class LedgerBalanceResponse(BaseModel):
    workspace_credit_balance: int

class CreditDataRequest(BaseModel):
    amount: int

class DebitDataRequest(BaseModel):
    amount: int

class CreditEntryResponse(BaseModel):
    credit_entry: LedgerEntrySchema

class DebitEntryResponse(BaseModel):
    debit_entry: LedgerEntrySchema