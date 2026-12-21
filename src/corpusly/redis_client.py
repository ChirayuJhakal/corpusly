from collections.abc import Callable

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

def after_commit(session: Session, action: Callable[[], object]) -> None:
    session.info.setdefault("after_commit", []).append(action)
