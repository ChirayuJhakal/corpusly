from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from corpusly.models.members import Members, MembersRoleEnum


class MembersRepository:
    def __init__(self, session: Session):
        self.session = session

    def get_role(self, user_id: UUID, workspace_id: UUID) -> MembersRoleEnum | None:
        member_role = self.session.scalar(select(Members.member_role).where(Members.user_id == user_id, Members.workspace_id == workspace_id))
        return member_role

