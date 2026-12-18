import logging
from uuid import UUID

from redis import Redis
from redis.exceptions import RedisError

from corpusly.cache.keys import balance_key
from corpusly.repositories.ledger import LedgerRepository

# Upper bound on staleness when invalidation misses (the cache-aside race: a reader
# that computed the SUM before a write commits can store it after the delete).
# Acceptable only because the cache serves display reads; debit checks the funds
# with a fresh SUM under the workspace lock and never comes through here.
BALANCE_TTL_SECONDS = 60

logger = logging.getLogger(__name__)

class CachedBalance:
    def __init__(self, redis: Redis, ledger: LedgerRepository) -> None:
        self.redis = redis
        self.ledger = ledger

    def get(self, workspace_id: UUID) -> int:
        key = balance_key(workspace_id)
        try:
            cached = self.redis.get(key)
        except RedisError as exc:
            logger.warning("balance cache read failed, using SUM: %s", exc)
            cached = None
        if cached is not None:
            return int(cached)
        balance = self.ledger.get_balance(workspace_id)
        try:
            self.redis.set(key, balance, ex=BALANCE_TTL_SECONDS)
        except RedisError as exc:
            logger.warning("balance cache write failed: %s", exc)
        return balance
