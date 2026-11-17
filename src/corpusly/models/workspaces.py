import uuid
from datetime import datetime

from sqlalchemy import DateTime, Uuid, func, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from corpusly.database import Base


class Workspaces(Base):
    __tablename__ = 'workspaces'

    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=func.gen_random_uuid())
    workspace_name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    documents: Mapped[list["Documents"]] = relationship(back_populates='workspace', passive_deletes=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
