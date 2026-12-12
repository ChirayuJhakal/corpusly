from collections.abc import Iterator
from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from corpusly.database import SessionMaker
from corpusly.errors import InvalidToken
from corpusly.repositories.auth import AuthRepository
from corpusly.repositories.documents import DocumentRepository
from corpusly.repositories.ledger import LedgerRepository
from corpusly.repositories.workspaces import WorkspaceRepository
from corpusly.schemas.auth import UserRecord
from corpusly.security.tokens import decode_access_token

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")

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


def _credentials_error() -> HTTPException:
    return HTTPException(
        status_code=401, detail="Invalid credentials", headers={"WWW-Authenticate": "Bearer"}
    )


def get_current_user(token: Annotated[str, Depends(oauth2_scheme)], auth: AuthRepo) -> UserRecord:
    try:
        payload = decode_access_token(token)
        sub = payload.get("sub")
        if not isinstance(sub, str):
            raise InvalidToken("sub is not a string")
        user_id = UUID(sub)
    except (InvalidToken, ValueError) as exc:
        raise _credentials_error() from exc
    user = auth.fetch_user_from_userid(user_id)
    if user is None:
        raise _credentials_error()
    return user


CurrentUser = Annotated[UserRecord, Depends(get_current_user)]
