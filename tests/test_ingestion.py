import threading
import uuid
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from corpusly import ingestion, worker
from corpusly.database import SessionMaker, engine
from corpusly.models import Chunks
from corpusly.repositories.documents import DocumentRepository
from corpusly.worker import ingest_document

CONTENT = "a" * ingestion.CHUNK_SIZE + "b" * ingestion.CHUNK_SIZE + "c" * 200


@pytest.fixture(autouse=True)
def no_embedding_delay(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ingestion, "EMBED_SECONDS_PER_CHUNK", 0)


@pytest.fixture
def document(alice: TestClient) -> tuple[UUID, UUID]:
    ws = alice.post("/workspaces/", json={"workspace_name": "ingest-ws"}).json()["workspace"]["workspace_id"]
    response = alice.post(f"/workspaces/{ws}/documents/", json={"document_name": "doc", "content": CONTENT})
    assert response.status_code == 202
    assert response.json()["document"]["status"] == "pending"
    return UUID(ws), UUID(response.json()["document"]["document_id"])


def _claim(ws: UUID, doc: UUID) -> bool:
    with SessionMaker.begin() as session:
        return DocumentRepository(session).claim(ws, doc)


def _status(ws: UUID, doc: UUID) -> str:
    with SessionMaker.begin() as session:
        return DocumentRepository(session).get(ws, doc).status


def _chunks(doc: UUID) -> list[tuple[int, str]]:
    with SessionMaker.begin() as session:
        rows = session.execute(
            select(Chunks.chunk_index, Chunks.content)
            .where(Chunks.document_id == doc)
            .order_by(Chunks.chunk_index)
        )
        return [tuple(row) for row in rows]


def test_only_the_first_claim_wins(document):
    ws, doc = document
    assert _claim(ws, doc) is True
    assert _status(ws, doc) == "processing"
    assert _claim(ws, doc) is False


def test_concurrent_claims_have_one_winner(document):
    ws, doc = document
    barrier = threading.Barrier(2)
    results: list[bool] = []

    def claim():
        barrier.wait()
        results.append(_claim(ws, doc))

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False, True]


def test_a_ready_document_cannot_be_claimed(document):
    ws, doc = document
    with SessionMaker.begin() as session:
        DocumentRepository(session).update(ws, doc, status="ready")
    assert _claim(ws, doc) is False


def test_claim_is_scoped_by_workspace(document):
    ws, doc = document
    assert _claim(uuid.uuid4(), doc) is False
    assert _status(ws, doc) == "pending"


def test_task_ingests_the_document(document, alice: TestClient):
    ws, doc = document
    ingest_document(str(ws), str(doc))

    response = alice.get(f"/workspaces/{ws}/documents/{doc}")
    assert response.json()["document"]["status"] == "ready"
    chunks = _chunks(doc)
    assert [i for i, _ in chunks] == [0, 1, 2]
    assert "".join(text for _, text in chunks) == CONTENT


def test_a_second_delivery_does_nothing(document):
    ws, doc = document
    ingest_document(str(ws), str(doc))
    ingest_document(str(ws), str(doc))
    assert len(_chunks(doc)) == 3


def test_a_deleted_document_is_skipped():
    ingest_document(str(uuid.uuid4()), str(uuid.uuid4()))


def test_no_db_connection_is_held_during_ingest(document, monkeypatch: pytest.MonkeyPatch):
    ws, doc = document
    checked_out: list[int] = []
    real_ingest = worker.ingest

    def watching_ingest(content: str) -> list[str]:
        checked_out.append(engine.pool.checkedout())
        return real_ingest(content)

    monkeypatch.setattr(worker, "ingest", watching_ingest)
    ingest_document(str(ws), str(doc))
    assert checked_out == [0]
    assert _status(ws, doc) == "ready"
