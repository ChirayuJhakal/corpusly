from sqlalchemy import text
from sqlalchemy.orm import Session


class HealthRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def schema_revision(self) -> str | None:
        return self.session.execute(text("SELECT version_num FROM alembic_version")).scalar_one_or_none()
