from datetime import datetime

from pydantic import BaseModel

from corpusly.schemas.documents import Document


class Workspace(BaseModel):
    """A stored workspace. Every field is required: if the repository ever hands
    up an object missing one, construction fails loudly instead of inventing it."""

    workspace_id: str
    workspace_name: str
    created_at: datetime
    updated_at: datetime


class WorkspaceWithDocuments(Workspace):
    """Only GET /workspaces/ returns this shape. Workspace itself stays flat, so
    POST and GET /workspaces/{id} are unaffected, and Document never nests a
    workspace back: a response schema is one shape, not the ORM's two-way graph."""

    documents: list[Document]


class WorkspaceRequest(BaseModel):
    workspace_name: str


class WorkspaceReponse(BaseModel):
    workspace: Workspace


class WorkspaceListResponse(BaseModel):
    workspaces: list[WorkspaceWithDocuments]
