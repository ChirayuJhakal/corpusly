import logging
import random
from datetime import timedelta
from uuid import UUID

from celery import Celery
from kombu.exceptions import OperationalError as BrokerError

from corpusly.config import settings
from corpusly.database import SessionMaker
from corpusly.ingestion import PermanentIngestError, TransientIngestError, ingest
from corpusly.repositories.chunks import ChunksRepository
from corpusly.repositories.documents import DocumentRepository

logger = logging.getLogger(__name__)

MAX_RETRIES = 5
MAX_BACKOFF_SECONDS = 60
LEASE = timedelta(seconds=settings.ingest_lease_seconds)

celery_app = Celery("corpusly", broker=settings.celery_broker_url)
celery_app.conf.broker_transport_options = {
    "visibility_timeout": settings.celery_visibility_timeout_seconds
}
celery_app.conf.beat_schedule = {
    "sweep-pending": {
        "task": "sweep_pending",
        "schedule": settings.sweep_interval_seconds,
        "options": {"expires": settings.sweep_interval_seconds},
    }
}

PUBLISH_FAST = {"retry": True, "retry_policy": {"max_retries": 0}}
SWEEP_AFTER = timedelta(seconds=settings.sweep_pending_after_seconds)


def enqueue_ingest(workspace_id: UUID, document_id: UUID) -> None:
    ingest_document.apply_async(args=(str(workspace_id), str(document_id)), **PUBLISH_FAST)


def retry_delay(retries: int) -> float:
    return min(2**retries, MAX_BACKOFF_SECONDS) * random.uniform(0.5, 1.5)


def _fail(ws: UUID, doc: UUID, token: UUID, reason: str) -> None:
    with SessionMaker.begin() as session:
        if DocumentRepository(session).fail(ws, doc, reason, token):
            logger.warning("document %s failed: %s", doc, reason)
        else:
            logger.info("document %s: lost the lease before recording failure", doc)


@celery_app.task(
    name="ingest_document",
    bind=True,
    max_retries=MAX_RETRIES,
    acks_late=True,
    reject_on_worker_lost=True,
)
def ingest_document(self, workspace_id: str, document_id: str) -> None:
    ws, doc = UUID(str(workspace_id)), UUID(str(document_id))

    with SessionMaker.begin() as session:
        documents = DocumentRepository(session)
        token = documents.claim(ws, doc, LEASE)
        if token is None:
            remaining = documents.lease_remaining(ws, doc, LEASE)
        else:
            content = documents.get_content(ws, doc)

    if token is None:
        if remaining is not None:
            logger.info("document %s leased by another worker, checking again in %.0f s", doc, remaining + 1)
            ingest_document.apply_async(args=(str(ws), str(doc)), countdown=remaining + 1)
        else:
            logger.info("document %s not claimable (done or gone), skipping", doc)
        return

    try:
        chunks = ingest(content)
    except PermanentIngestError as exc:
        _fail(ws, doc, token, str(exc))
        return
    except TransientIngestError as exc:
        attempt = self.request.retries + 1
        if self.request.retries >= self.max_retries:
            _fail(ws, doc, token, f"{exc}; gave up after {attempt} attempts")
            return
        with SessionMaker.begin() as session:
            released = DocumentRepository(session).release(ws, doc, token)
        if not released:
            logger.info("document %s: lost the lease, not retrying", doc)
            return
        delay = retry_delay(self.request.retries)
        logger.info("document %s attempt %d failed (%s), retrying in %.1f s", doc, attempt, exc, delay)
        raise self.retry(exc=exc, countdown=delay) from exc

    with SessionMaker.begin() as session:
        if not DocumentRepository(session).mark_ready(ws, doc, token):
            logger.info("document %s: lost the lease or deleted, dropping its chunks", doc)
            return
        ChunksRepository(session).add_all(ws, doc, chunks)


@celery_app.task(name="sweep_pending")
def sweep_pending() -> int:
    with SessionMaker.begin() as session:
        stale = DocumentRepository(session).touch_stale_pending_all_workspaces(
            SWEEP_AFTER, settings.sweep_batch_size
        )
    sent = 0
    for ws, doc in stale:
        try:
            enqueue_ingest(ws, doc)
        except BrokerError as exc:
            logger.warning("sweep: broker unavailable after %d of %d: %s", sent, len(stale), exc)
            break
        sent += 1
    if stale:
        logger.info("sweep: re-enqueued %d stale pending documents", sent)
    return sent
