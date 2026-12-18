from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from sqlalchemy.orm import Session

from corpusly.config import settings

REDIS_TIMEOUT_SECONDS = 0.25

redis_client = Redis.from_url(
    settings.redis_url,
    decode_responses=True,
    socket_timeout=REDIS_TIMEOUT_SECONDS,
    socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
    retry=Retry(NoBackoff(), retries=0),
)

def invalidate_on_commit(session: Session, *keys: str) -> None:
    """Record cache keys to delete once this session's transaction commits.

    Only records: get_session deletes them after its commit. Not a Redis call, so a
    repository can use it without ever reading the cache.
    """
    session.info.setdefault("redis_keys_to_delete", set()).update(keys)
