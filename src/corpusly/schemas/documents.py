from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class Document(BaseModel):
    document_id: str
    workspace_id: str
    document_name: str
    error: str | None
    status: Literal["pending", "processing", "ready", "failed"]
    created_at: datetime
    updated_at: datetime


class DocumentRequest(BaseModel):
    document_name: str
    content: str = ""


class DocumentPatch(BaseModel):
    document_name: str | None = None
    status: Literal["pending", "processing", "ready", "failed"] | None = None


class DocumentsResponse(BaseModel):
    documents: list[Document]


class DocumentResponse(BaseModel):
    document: Document
