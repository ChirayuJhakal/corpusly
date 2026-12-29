from functools import cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry
from sqlalchemy.exc import SQLAlchemyError

from corpusly.config import settings
from corpusly.database import SessionMaker
from corpusly.redis_client import REDIS_TIMEOUT_SECONDS, redis_client
from corpusly.repositories.documents import DocumentRepository
from corpusly.repositories.health import HealthRepository
from corpusly.worker import celery_app

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
WORKER_PING_SECONDS = 0.5


@cache
def expected_revision() -> str | None:
    return ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_current_head()


@cache
def broker_client() -> Redis | None:
    if not settings.celery_broker_url.startswith("redis"):
        return None
    return Redis.from_url(
        settings.celery_broker_url,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), retries=0),
    )


def _error_name(exc: SQLAlchemyError) -> str:
    return type(getattr(exc, "orig", None) or exc).__name__


def readiness() -> tuple[bool, dict]:
    checks: dict[str, object] = {}
    problems: list[str] = []

    try:
        with SessionMaker() as session:
            revision = HealthRepository(session).schema_revision()
            if revision != expected_revision():
                problems.append(f"schema at {revision}, expected {expected_revision()}")
                checks["database"] = "schema behind"
            else:
                checks["database"] = "ok"
                pending, oldest = DocumentRepository(session).pending_backlog_all_workspaces()
                checks["pending_documents"] = pending
                checks["oldest_pending_seconds"] = round(oldest) if oldest is not None else None
                if oldest is not None and oldest > settings.pending_stuck_after_seconds:
                    problems.append(f"a document has been pending for {round(oldest)} s")
    except SQLAlchemyError as exc:
        checks["database"] = f"unavailable: {_error_name(exc)}"
        problems.append("database unavailable")
    ready = checks["database"] == "ok"

    try:
        redis_client.ping()
        checks["cache"] = "ok"
    except RedisError:
        checks["cache"] = "unavailable"
        problems.append("cache unavailable: balances read from SUM, no login rate limit")

    broker = broker_client()
    if broker is None:
        checks["broker"] = "not checked"
    else:
        try:
            checks["queue_waiting"] = broker.llen("celery")
            checks["broker"] = "ok"
        except RedisError:
            checks["broker"] = "unavailable"
            problems.append("broker unavailable: uploads wait for the sweeper")
        else:
            workers = len(celery_app.control.ping(timeout=WORKER_PING_SECONDS, limit=1))
            checks["workers"] = workers
            if workers == 0:
                problems.append("no worker answered on the broker")

    status = "unavailable" if not ready else "degraded" if problems else "ok"
    return ready, {"status": status, "checks": checks, "problems": problems}
