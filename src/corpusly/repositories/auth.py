from uuid import UUID

from psycopg import errors
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from corpusly.errors import EmailTaken
from corpusly.models import Users
from corpusly.schemas.auth import UserRecord
from corpusly.security.passwords import hash_password


def _normalise_email(email: str) -> str:
    return email.strip().lower()


def _to_user(user: Users) -> UserRecord:
    return UserRecord(
        user_id=str(user.user_id),
        email=user.email,
        hashed_password=user.hashed_password,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


class AuthRepository:
    def __init__(self, session: Session):
        self.session = session

    def create_user(self, email: str, password: str) -> UserRecord:
        email = _normalise_email(email)
        new_user = Users(email=email, hashed_password=hash_password(password))
        try:
            self.session.add(new_user)
            self.session.flush()
        except IntegrityError as exc:
            if isinstance(exc.orig, errors.UniqueViolation):
                raise EmailTaken(email) from exc
            raise
        return _to_user(new_user)

    def fetch_user_from_email(self, email: str) -> UserRecord | None:
        user = self.session.scalar(select(Users).where(Users.email == _normalise_email(email)))
        return _to_user(user) if user is not None else None

    def fetch_user_from_userid(self, user_id: UUID) -> UserRecord | None:
        user = self.session.scalar(select(Users).where(Users.user_id == user_id))
        return _to_user(user) if user is not None else None
