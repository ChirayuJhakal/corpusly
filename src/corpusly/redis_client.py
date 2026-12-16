from redis import Redis
from sqlalchemy.orm import Session

from corpusly.config import settings

redis_client = Redis.from_url(settings.redis_url, decode_responses=True)

def invalidate_on_commit(session: Session, *keys: str) -> None:
    """Record cache keys to delete once this session's transaction commits.

    Only records: get_session deletes them after its commit. Not a Redis call, so a
    repository can use it without ever reading the cache.
    """
    session.info.setdefault("redis_keys_to_delete", set()).update(keys)
