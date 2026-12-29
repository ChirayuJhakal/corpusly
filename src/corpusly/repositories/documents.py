from datetime import timedelta
from uuid import UUID

from sqlalchemy import and_, func, literal, or_, select, update
from sqlalchemy.orm import Session

from corpusly.models import Documents, DocumentStatusEnum
from corpusly.redis_client import after_commit
from corpusly.schemas.documents import Document


def _to_document(document: Documents) -> Document:
    # uuid columns load as uuid.UUID; the schema (and the API) use str.
    # The ORM attribute is document_status; the API field is `status`.
    return Document(
        document_id=str(document.document_id),
        workspace_id=str(document.workspace_id),
        document_name=document.document_name,
        status=document.document_status,
        error=document.error,
        created_at=document.created_at,
        updated_at=document.updated_at,
    )


class DocumentRepository:
    # One Session per request, from get_session; it owns the transaction.
    def __init__(self, session: Session) -> None:
        self.session = session

    def create(self, workspace_id: UUID, document_name: str, content: str) -> Document:
        new_document = Documents(
            document_name=document_name, content=content, workspace_id=workspace_id
        )
        self.session.add(new_document)
        # flush sends the INSERT now; RETURNING fills in id, status and timestamps.
        self.session.flush()
        from corpusly.worker import enqueue_ingest

        document_id = new_document.document_id
        after_commit(self.session, lambda: enqueue_ingest(workspace_id, document_id))
        return _to_document(new_document)

    def get(self, workspace_id: UUID, document_id: UUID) -> Document | None:
        # Tenant scoping is in the WHERE clause: another workspace's document is
        # simply not found, so the route returns 404.
        stmt = select(Documents).where(
            Documents.workspace_id == workspace_id,
            Documents.document_id == document_id,
        )
        document = self.session.scalars(stmt).one_or_none()
        return _to_document(document) if document is not None else None

    def get_content(self, workspace_id: UUID, document_id: UUID) -> str | None:
        stmt = select(Documents.content).where(
            Documents.workspace_id == workspace_id,
            Documents.document_id == document_id,
        )
        return self.session.scalar(stmt)

    def list_for_workspace(
        self, workspace_id: UUID, limit: int, offset: int
    ) -> list[Document]:
        # document_id breaks ties: rows inserted in one transaction share created_at,
        # and without a total order LIMIT/OFFSET pages can skip or repeat rows.
        stmt = (
            select(Documents)
            .where(Documents.workspace_id == workspace_id)
            .order_by(Documents.created_at, Documents.document_id)
            .limit(limit)
            .offset(offset)
        )
        return [_to_document(document) for document in self.session.scalars(stmt)]

    def update(
        self,
        workspace_id: UUID,
        document_id: UUID,
        *,
        document_name: str | None = None,
        status: str | None = None,
    ) -> Document | None:
        # One statement for a partial update: COALESCE keeps the current value when
        # the field was not sent (None). No row matched -> wrong id or other tenant.
        # status is bound with the column's enum type: as a plain str it would be
        # sent as VARCHAR, and Postgres can't COALESCE varchar with the enum.
        stmt = (
            update(Documents)
            .where(
                Documents.workspace_id == workspace_id,
                Documents.document_id == document_id,
            )
            .values(
                document_name=func.coalesce(document_name, Documents.document_name),
                document_status=func.coalesce(
                    literal(status, Documents.document_status.type),
                    Documents.document_status,
                ),
                updated_at=func.now(),
            )
            .returning(Documents)
        )
        document = self.session.scalars(stmt).one_or_none()
        return _to_document(document) if document is not None else None

    def claim(self, workspace_id: UUID, document_id: UUID, lease: timedelta) -> UUID | None:
        stmt = (
            update(Documents)
            .where(
                Documents.workspace_id == workspace_id,
                Documents.document_id == document_id,
                or_(
                    Documents.document_status == DocumentStatusEnum.pending,
                    and_(
                        Documents.document_status == DocumentStatusEnum.processing,
                        Documents.claimed_at < func.now() - lease,
                    ),
                ),
            )
            .values(
                document_status=DocumentStatusEnum.processing,
                claimed_at=func.now(),
                claim_token=func.gen_random_uuid(),
                updated_at=func.now(),
            )
            .returning(Documents.claim_token)
        )
        return self.session.scalar(stmt)

    def lease_remaining(self, workspace_id: UUID, document_id: UUID, lease: timedelta) -> float | None:
        stmt = select(
            func.extract("epoch", Documents.claimed_at + lease - func.now())
        ).where(
            Documents.workspace_id == workspace_id,
            Documents.document_id == document_id,
            Documents.document_status == DocumentStatusEnum.processing,
        )
        remaining = self.session.scalar(stmt)
        return None if remaining is None else max(float(remaining), 0.0)

    def _from_processing(self, workspace_id: UUID, document_id: UUID, claim_token: UUID, **values) -> bool:
        stmt = (
            update(Documents)
            .where(
                Documents.workspace_id == workspace_id,
                Documents.document_id == document_id,
                Documents.document_status == DocumentStatusEnum.processing,
                Documents.claim_token == claim_token,
            )
            .values(**values, updated_at=func.now())
        )
        return self.session.execute(stmt).rowcount == 1

    def release(self, workspace_id: UUID, document_id: UUID, claim_token: UUID) -> bool:
        return self._from_processing(
            workspace_id, document_id, document_status=DocumentStatusEnum.pending, claim_token=claim_token
        )

    def fail(self, workspace_id: UUID, document_id: UUID, reason: str, claim_token: UUID) -> bool:
        return self._from_processing(
            workspace_id, document_id, document_status=DocumentStatusEnum.failed, claim_token=claim_token, error=reason
        )

    def mark_ready(self, workspace_id: UUID, document_id: UUID, claim_token: UUID) -> bool:
        return self._from_processing(
            workspace_id, document_id, document_status=DocumentStatusEnum.ready, claim_token=claim_token, error=None
        )

    def pending_backlog_all_workspaces(self) -> tuple[int, float | None]:
        count, oldest = self.session.execute(
            select(func.count(), func.extract("epoch", func.now() - func.min(Documents.created_at)))
            .where(Documents.document_status == DocumentStatusEnum.pending)
        ).one()
        return count, float(oldest) if oldest is not None else None

    def touch_stale_pending_all_workspaces(
        self, older_than: timedelta, limit: int
    ) -> list[tuple[UUID, UUID]]:
        stale = (
            select(Documents.document_id)
            .where(
                Documents.document_status == DocumentStatusEnum.pending,
                Documents.updated_at < func.now() - older_than,
            )
            .order_by(Documents.updated_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        stmt = (
            update(Documents)
            .where(
                Documents.document_id.in_(stale.scalar_subquery()),
                Documents.document_status == DocumentStatusEnum.pending,
            )
            .values(updated_at=func.now())
            .returning(Documents.workspace_id, Documents.document_id)
        )
        return [(ws, doc) for ws, doc in self.session.execute(stmt)]
