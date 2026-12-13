from uuid import UUID

from fastapi import APIRouter, HTTPException, Query

from corpusly.dependencies import (
    CurrentUser,
    WorkspaceRepo,
    WorkspaceViewer,
)
from corpusly.errors import WorkspaceNameTaken
from corpusly.schemas.workspace import (
    WorkspaceListResponse,
    WorkspaceReponse,
    WorkspaceRequest,
)

router = APIRouter(prefix="/workspaces", tags=["workspaces"])


# Only the workspaces the caller is a member of; the filter lives in the repository.
# An empty page is 200 with [], not 404: the collection exists, it's just empty.
@router.get("/")
def get_workspaces_with_documents(
    workspaces: WorkspaceRepo,
    current_user: CurrentUser,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> WorkspaceListResponse:
    return WorkspaceListResponse(
        workspaces=workspaces.get_workspaces_with_documents(UUID(current_user.user_id), limit, offset)
    )


@router.get("/{workspace_id}")
def get_workspace(
    workspace_id: UUID, membership: WorkspaceViewer, workspaces: WorkspaceRepo
) -> WorkspaceReponse:
    workspace = workspaces.get(workspace_id)
    if workspace is None:
        raise HTTPException(status_code=404, detail="workspace not found")
    return WorkspaceReponse(workspace=workspace)


@router.post("/")
def post_workspace(
    workspace: WorkspaceRequest, workspaces: WorkspaceRepo, current_user: CurrentUser
) -> WorkspaceReponse:
    try:
        created = workspaces.create(workspace.workspace_name, UUID(current_user.user_id))
    except WorkspaceNameTaken:
        raise HTTPException(status_code=409, detail="Workspace already exists") from None
    return WorkspaceReponse(workspace=created)
