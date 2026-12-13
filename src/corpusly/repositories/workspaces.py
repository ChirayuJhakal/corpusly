from uuid import UUID

from psycopg import errors
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from corpusly.errors import WorkspaceNameTaken
from corpusly.models import Members, MembersRoleEnum, Workspaces
from corpusly.repositories.documents import _to_document
from corpusly.schemas.workspace import Workspace, WorkspaceWithDocuments

# ORM objects never leave the repository: callers only ever get Pydantic schemas,
# so nothing outside can trigger a lazy load.


def _to_workspace(workspace: Workspaces) -> Workspace:
    # uuid columns load as uuid.UUID; the schema (and the API) use str.
    return Workspace(
        workspace_id=str(workspace.workspace_id),
        workspace_name=workspace.workspace_name,
        created_at=workspace.created_at,
        updated_at=workspace.updated_at,
    )


class WorkspaceRepository:
    # One Session per request, from get_session; it owns the transaction.
    def __init__(self, session: Session) -> None:
        self.session = session

    def create(self, workspace_name: str, owner_id: UUID) -> Workspace:
        new_workspace = Workspaces(workspace_name=workspace_name)
        self.session.add(new_workspace)
        try:
            # flush sends the INSERT now, inside this try, and RETURNING fills in
            # the server-generated id and timestamps. Without it the INSERT would
            # wait for the commit in get_session, outside this try: 500, not 409.
            self.session.flush()
        except IntegrityError as exc:
            # SQLAlchemy wraps the driver error; .orig is psycopg's own exception.
            # Only the UNIQUE violation means "name taken"; anything else re-raises.
            if isinstance(exc.orig, errors.UniqueViolation):
                raise WorkspaceNameTaken(workspace_name) from exc
            raise
        self.session.add(
            Members(
                user_id=owner_id,
                workspace_id=new_workspace.workspace_id,
                member_role=MembersRoleEnum.owner,
            )
        )
        self.session.flush()
        return _to_workspace(new_workspace)

    def get(self, workspace_id: UUID) -> Workspace | None:
        # session.get checks the identity map before querying.
        workspace = self.session.get(Workspaces, workspace_id)
        return _to_workspace(workspace) if workspace is not None else None

    def get_workspaces_with_documents(
        self, user_id: UUID, limit: int, offset: int
    ) -> list[WorkspaceWithDocuments]:
        # workspace_id breaks ties: rows created in one transaction share created_at
        # (now() is the transaction start), so it alone isn't a total order.
        stmt = (
            select(Workspaces)
            .join(Members)
            .where(Members.user_id == user_id)
            .options(selectinload(Workspaces.documents))
            .order_by(Workspaces.created_at, Workspaces.workspace_id)
            .limit(limit)
            .offset(offset)
        )
        # selectinload: one extra query (WHERE workspace_id IN (...)) for all pages'
        # documents, instead of one per workspace (N+1: 101 -> 2 queries at limit=100).
        # Not joinedload: for a collection it repeats every workspace column on each
        # of the ~2,000 joined rows. documents is lazy="raise", so this is required.
        return [
            WorkspaceWithDocuments(
                **_to_workspace(workspace).model_dump(),
                documents=[_to_document(document) for document in workspace.documents],
            )
            for workspace in self.session.scalars(stmt)
        ]

