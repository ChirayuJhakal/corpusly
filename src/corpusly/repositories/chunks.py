from uuid import UUID

from sqlalchemy import insert
from sqlalchemy.orm import Session

from corpusly.models import Chunks


class ChunksRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add_all(self, workspace_id: UUID, document_id: UUID, chunks: list[str]) -> None:
        if not chunks:
            return
        self.session.execute(
            insert(Chunks),
            [
                {"workspace_id": workspace_id, "document_id": document_id, "chunk_index": i, "content": chunk}
                for i, chunk in enumerate(chunks)
            ],
        )
