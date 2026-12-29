from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from corpusly.config import settings

engine = create_engine(settings.database_url, echo=settings.debug, hide_parameters=True, pool_size=4, max_overflow=6)
SessionMaker = sessionmaker(engine)


class Base(DeclarativeBase):
    pass
