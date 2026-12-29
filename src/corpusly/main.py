import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.utils import suppress_instrumentation
from redis.exceptions import RedisError

from corpusly.config import settings
from corpusly.database import engine
from corpusly.health import readiness
from corpusly.logs import new_context, setup_logging
from corpusly.redis_client import redis_client
from corpusly.routes import auth, documents, ledger_entries, workspace
from corpusly.tracing import setup_tracing

setup_logging(settings.log_level)
logger = logging.getLogger(__name__)
access_log = logging.getLogger("corpusly.access")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # startup: runs once, before the first request
    with engine.connect(): pass
    try:
        redis_client.ping()
    except RedisError as exc:
        logger.warning("redis unreachable at startup, running without cache and login rate limit: %s", exc)
    yield                        # the app serves requests while paused here
    redis_client.close()
    engine.dispose()             # shutdown: runs once, after the last request

app = FastAPI(lifespan=lifespan)
if setup_tracing("corpusly-api"):
    FastAPIInstrumentor.instrument_app(app, excluded_urls="/health", exclude_spans=["receive", "send"])

app.include_router(workspace.router)
app.include_router(documents.router)
app.include_router(ledger_entries.router)
app.include_router(auth.router)

def _request_fields(request: Request, status: int, start: float) -> dict:
    route = request.scope.get("route")
    return {
        "method": request.method,
        "route": getattr(route, "path", request.url.path),
        "status": status,
        "duration_ms": round((time.perf_counter() - start) * 1000, 1),
        "workspace_id": request.scope.get("path_params", {}).get("workspace_id"),
    }


@app.middleware("http")
async def request_context(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID", "")
    if not request_id or len(request_id) > 128:
        request_id = str(uuid.uuid4())
    new_context(request_id=request_id)
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        access_log.error("request", extra=_request_fields(request, 500, start))
        raise
    response.headers["X-Request-ID"] = request_id
    if not (request.url.path.startswith("/health") and response.status_code < 400):
        access_log.info("request", extra=_request_fields(request, response.status_code, start))
    return response

@app.get("/health")
def health():
    return {"message": "server running fine"}


@app.get("/health/ready")
def health_ready(response: Response):
    with suppress_instrumentation():
        ready, body = readiness()
    if not ready:
        response.status_code = 503
    return body

@app.get("/")
def root():
    return {"message": "server running"}
