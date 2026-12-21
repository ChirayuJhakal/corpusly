from uuid import UUID

from fastapi import APIRouter, HTTPException, Query

from corpusly.dependencies import DocumentRepo, WorkspaceEditor, WorkspaceViewer
from corpusly.schemas.documents import (
    DocumentPatch,
    DocumentRequest,
    DocumentResponse,
    DocumentsResponse,
)

router = APIRouter(prefix="/workspaces/{workspace_id}/documents", tags=["documents"])


@router.get("/")
def fetch_documents_from_workspace(
    workspace_id: UUID,
    documents: DocumentRepo,
    membership: WorkspaceViewer,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> DocumentsResponse:
    return DocumentsResponse(
        documents=documents.list_for_workspace(workspace_id, limit, offset)
    )


@router.post("/", status_code=202)
def add_document_into_workspace(
    workspace_id: UUID,
    document: DocumentRequest,
    membership: WorkspaceEditor,
    documents: DocumentRepo,
) -> DocumentResponse:
    return DocumentResponse(
        document=documents.create(workspace_id, document.document_name, document.content)
    )


@router.get("/{document_id}")
def fetch_document(
    workspace_id: UUID, membership: WorkspaceViewer, document_id: UUID, documents: DocumentRepo
) -> DocumentResponse:
    document = documents.get(workspace_id, document_id)
    if document is None:
        raise HTTPException(status_code=404, detail="Document doesnt exists")
    return DocumentResponse(document=document)


@router.patch("/{document_id}")
def update_document(
    workspace_id: UUID,
    document_id: UUID,
    membership: WorkspaceEditor,
    new_document: DocumentPatch,
    documents: DocumentRepo,
) -> DocumentResponse:
    document = documents.update(
        workspace_id,
        document_id,
        document_name=new_document.document_name,
        status=new_document.status,
    )
    if document is None:
        raise HTTPException(status_code=404, detail="document doesnt exists")
    return DocumentResponse(document=document)
