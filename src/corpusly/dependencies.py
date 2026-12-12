from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from corpusly.database import SessionMaker
from corpusly.repositories.auth import AuthRepository
from corpusly.repositories.documents import DocumentRepository
from corpusly.repositories.ledger import LedgerRepository
from corpusly.repositories.workspaces import WorkspaceRepository


# dependency with yield that borrows one connection. It takes one lazily, at the first query, and that's also when the transaction begins.
# You never write commit() or rollback() yourself. Because the with block surrounds the yield, the transaction always ends correctly, whichever way the request ends.
def get_session() -> Iterator[Session]:
    with SessionMaker.begin() as session:
        yield session

# scope="function" goes here, on the dependency that commits. It makes the code after yield run before the response is sent, so a 200 means the data is saved.
DbSession = Annotated[Session, Depends(get_session, scope='function')]

def get_workspace_repository(session: DbSession) -> WorkspaceRepository:
    return WorkspaceRepository(session)

def get_document_repository(session: DbSession) -> DocumentRepository:
    return DocumentRepository(session)

def get_ledger_entry_repository(session: DbSession) -> LedgerRepository:
    return LedgerRepository(session)

def get_auth_repository(session: DbSession) -> AuthRepository:
    return AuthRepository(session)

WorkspaceRepo = Annotated[WorkspaceRepository, Depends(get_workspace_repository)]
DocumentRepo = Annotated[DocumentRepository, Depends(get_document_repository)]
LedgerRepo = Annotated[LedgerRepository, Depends(get_ledger_entry_repository)]
AuthRepo = Annotated[AuthRepository, Depends(get_auth_repository)]
