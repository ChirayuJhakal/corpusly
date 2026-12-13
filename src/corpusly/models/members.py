import enum
from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, Enum, ForeignKey, PrimaryKeyConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from corpusly.database import Base


class MembersRoleEnum(str, enum.Enum):
    owner = 'owner'
    editor = 'editor'
    viewer = 'viewer'


ROLE_RANKS = {
    MembersRoleEnum.viewer: 1,
    MembersRoleEnum.editor: 2,
    MembersRoleEnum.owner: 3,
}


class Members(Base):
    __tablename__ = 'members'

    user_id: Mapped[UUID] = mapped_column(ForeignKey('users.user_id', ondelete='CASCADE'))
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey('workspaces.workspace_id', ondelete='CASCADE'))
    member_role: Mapped[MembersRoleEnum] = mapped_column(
        Enum(MembersRoleEnum, name="member_role_enum", values_callable=lambda e: [m.value for m in e]),
        server_default=MembersRoleEnum.viewer.value,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        PrimaryKeyConstraint('user_id', 'workspace_id', name='pk_members'),
    )
