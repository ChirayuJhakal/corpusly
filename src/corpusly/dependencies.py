import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer
from kombu.exceptions import OperationalError as BrokerError
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from corpusly.cache.balance import CachedBalance
from corpusly.database import SessionMaker
from corpusly.errors import InvalidToken
from corpusly.logs import bind
from corpusly.models.members import ROLE_RANKS, MembersRoleEnum
from corpusly.redis_client import redis_client
from corpusly.repositories.auth import AuthRepository
from corpusly.repositories.documents import DocumentRepository
from corpusly.repositories.ledger import LedgerRepository
from corpusly.repositories.members import MembersRepository
from corpusly.repositories.workspaces import WorkspaceRepository
from corpusly.schemas.auth import UserRecord
from corpusly.security.rate_limit import LoginRateLimiter
from corpusly.security.tokens import decode_access_token

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")
logger = logging.getLogger(__name__)

def cleanup_post_commit(session: Session) -> None:
    for action in session.info.get("after_commit", []):
        try:
            action()
        except (RedisError, BrokerError) as exc:
            logger.warning("after commit action failed: %s %s", action, exc)


# dependency with yield that borrows one connection. It takes one lazily, at the first query, and that's also when the transaction begins.
# You never write commit() or rollback() yourself. Because the with block surrounds the yield, the transaction always ends correctly, whichever way the request ends.
def get_session() -> Iterator[Session]:
    with SessionMaker.begin() as session:
        yield session
    cleanup_post_commit(session)

def get_redis_client() -> Redis:
    return redis_client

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

def get_members_repository(session: DbSession) -> MembersRepository:
    return MembersRepository(session)

WorkspaceRepo = Annotated[WorkspaceRepository, Depends(get_workspace_repository)]
DocumentRepo = Annotated[DocumentRepository, Depends(get_document_repository)]
LedgerRepo = Annotated[LedgerRepository, Depends(get_ledger_entry_repository)]
AuthRepo = Annotated[AuthRepository, Depends(get_auth_repository)]
MembersRepo = Annotated[MembersRepository, Depends(get_members_repository)]
RedisClient = Annotated[Redis, Depends(get_redis_client)]

def get_cached_balance(redis: RedisClient, ledger: LedgerRepo) -> CachedBalance:
    return CachedBalance(redis, ledger)

CachedBalanceDep = Annotated[CachedBalance, Depends(get_cached_balance)]


def get_login_rate_limiter(redis: RedisClient) -> LoginRateLimiter:
    return LoginRateLimiter(redis)


LoginLimiter = Annotated[LoginRateLimiter, Depends(get_login_rate_limiter)]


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
    bind(user_id=str(user_id))
    return user


CurrentUser = Annotated[UserRecord, Depends(get_current_user)]


@dataclass(frozen=True)
class Membership:
    """Who is calling, in which workspace, with which role. Routes get this instead of
    re-checking anything themselves."""

    user: UserRecord
    workspace_id: UUID
    role: MembersRoleEnum


def require_role(minimum: MembersRoleEnum) -> Callable[..., Membership]:
    """Build a dependency that admits members of the path's workspace with at least
    `minimum` role.

    One factory instead of one function per role: the check is written once, and a
    route states its requirement where it's declared. FastAPI calls the inner
    function; `minimum` is fixed when the route module is imported.
    """

    def check_membership(
        workspace_id: UUID, user: CurrentUser, members: MembersRepo
    ) -> Membership:
        role = members.get_role(UUID(user.user_id), workspace_id)
        if role is None:
            raise HTTPException(status_code=404, detail="workspace not found")
        if ROLE_RANKS[role] < ROLE_RANKS[minimum]:
            raise HTTPException(status_code=403, detail=f"requires the {minimum.value} role")
        return Membership(user=user, workspace_id=workspace_id, role=role)

    return check_membership


WorkspaceViewer = Annotated[Membership, Depends(require_role(MembersRoleEnum.viewer))]
WorkspaceEditor = Annotated[Membership, Depends(require_role(MembersRoleEnum.editor))]
WorkspaceOwner = Annotated[Membership, Depends(require_role(MembersRoleEnum.owner))]
