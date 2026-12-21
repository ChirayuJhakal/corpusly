from uuid import UUID

from sqlalchemy.orm import Session

from corpusly.models import Chunks


class ChunksRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add_all(self, workspace_id: UUID, document_id: UUID, chunks: list[str]) -> None:
        self.session.add_all(
            Chunks(workspace_id=workspace_id, document_id=document_id, chunk_index=i, content=chunk)
            for i, chunk in enumerate(chunks)
        )
        self.session.flush()
