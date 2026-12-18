import logging

from redis import Redis
from redis.exceptions import RedisError

from corpusly.cache.keys import get_rate_limit_email_key, get_rate_limit_ip_key
from corpusly.security.emails import normalise_email

EMAIL_TRY_LIMIT = 10
IP_TRY_LIMIT = 50
WINDOW_SECONDS = 15 * 60

logger = logging.getLogger(__name__)


class LoginRateLimiter:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    def _blocked_for(self, key: str, limit: int) -> int | None:
        if int(self.redis.get(key) or 0) < limit:
            return None
        ttl = self.redis.ttl(key)
        return ttl if ttl > 0 else None

    def retry_after(self, ip: str, email: str) -> int | None:
        email = normalise_email(email)
        try:
            waits = [
                wait
                for wait in (
                    self._blocked_for(get_rate_limit_email_key(email), EMAIL_TRY_LIMIT),
                    self._blocked_for(get_rate_limit_ip_key(ip), IP_TRY_LIMIT),
                )
                if wait is not None
            ]
        except RedisError as exc:
            logger.warning("login rate limit unavailable, allowing attempt: %s", exc)
            return None
        return max(waits) if waits else None

    def record_failure(self, ip: str, email: str) -> None:
        email = normalise_email(email)
        pipe = self.redis.pipeline()
        for key in (get_rate_limit_email_key(email), get_rate_limit_ip_key(ip)):
            pipe.incr(key)
            pipe.expire(key, WINDOW_SECONDS, nx=True)
        try:
            pipe.execute()
        except RedisError as exc:
            logger.warning("login rate limit: failure not recorded: %s", exc)

    def reset_email(self, email: str) -> None:
        try:
            self.redis.delete(get_rate_limit_email_key(normalise_email(email)))
        except RedisError as exc:
            logger.warning("login rate limit: email counter not reset: %s", exc)
