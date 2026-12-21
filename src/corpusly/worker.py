import logging
from uuid import UUID

from celery import Celery

from corpusly.config import settings
from corpusly.database import SessionMaker
from corpusly.ingestion import ingest
from corpusly.repositories.chunks import ChunksRepository
from corpusly.repositories.documents import DocumentRepository

logger = logging.getLogger(__name__)

celery_app = Celery("corpusly", broker=settings.celery_broker_url)


@celery_app.task(name="ingest_document")
def ingest_document(workspace_id: str, document_id: str) -> None:
    ws, doc = UUID(str(workspace_id)), UUID(str(document_id))

    with SessionMaker.begin() as session:
        documents = DocumentRepository(session)
        if not documents.claim(ws, doc):
            logger.info("document %s not claimable (taken, done or gone), skipping", doc)
            return
        content = documents.get_content(ws, doc)

    chunks = ingest(content)

    with SessionMaker.begin() as session:
        ChunksRepository(session).add_all(ws, doc, chunks)
        DocumentRepository(session).update(ws, doc, status="ready")
