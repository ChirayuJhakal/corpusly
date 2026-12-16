import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from corpusly.database import engine
from corpusly.redis_client import redis_client
from corpusly.routes import auth, documents, ledger_entries, workspace


@asynccontextmanager
async def lifespan(app: FastAPI):
    # startup: runs once, before the first request
    with engine.connect(): pass
    redis_client.ping()
    yield                        # the app serves requests while paused here
    redis_client.close()
    engine.dispose()             # shutdown: runs once, after the last request

app = FastAPI(lifespan=lifespan)

app.include_router(workspace.router)
app.include_router(documents.router)
app.include_router(ledger_entries.router)
app.include_router(auth.router)

@app.middleware("http")
async def add_request_id_header(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID")
    if request_id is None:
        request_id = str(uuid.uuid4())
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response

@app.get("/health")
def health():
    return {"message": "server running fine"}

@app.get("/")
def root():
    return {"message": "server running"}
