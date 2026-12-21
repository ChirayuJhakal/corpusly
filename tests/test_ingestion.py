import threading
import uuid
from datetime import timedelta
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from corpusly import ingestion, worker
from corpusly.database import SessionMaker, engine
from corpusly.ingestion import (
    SIMULATE_PERMANENT,
    SIMULATE_TRANSIENT,
    TransientIngestError,
)
from corpusly.models import Chunks
from corpusly.repositories.documents import DocumentRepository
from corpusly.worker import (
    LEASE,
    MAX_BACKOFF_SECONDS,
    MAX_RETRIES,
    ingest_document,
    retry_delay,
)

CONTENT = "a" * ingestion.CHUNK_SIZE + "b" * ingestion.CHUNK_SIZE + "c" * 200


@pytest.fixture(autouse=True)
def no_embedding_delay(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ingestion, "EMBED_SECONDS_PER_CHUNK", 0)


def _create(alice: TestClient, content: str) -> tuple[UUID, UUID]:
    ws = alice.post("/workspaces/", json={"workspace_name": f"ingest-{uuid.uuid4().hex[:6]}"}).json()["workspace"]["workspace_id"]
    response = alice.post(f"/workspaces/{ws}/documents/", json={"document_name": "doc", "content": content})
    assert response.status_code == 202
    assert response.json()["document"]["status"] == "pending"
    return UUID(ws), UUID(response.json()["document"]["document_id"])


@pytest.fixture
def document(alice: TestClient) -> tuple[UUID, UUID]:
    return _create(alice, CONTENT)


def _token(ws: UUID, doc: UUID) -> UUID | None:
    with SessionMaker.begin() as session:
        return DocumentRepository(session).claim(ws, doc, LEASE)


def _claim(ws: UUID, doc: UUID) -> bool:
    return _token(ws, doc) is not None


def _expire_lease(doc: UUID) -> None:
    with SessionMaker.begin() as session:
        session.execute(
            text("UPDATE documents SET claimed_at = now() - :age WHERE document_id = :d"),
            {"age": LEASE + timedelta(seconds=1), "d": doc},
        )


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


def _counting_ingest(monkeypatch: pytest.MonkeyPatch, fail_times: int = 0) -> list[int]:
    calls: list[int] = []
    real_ingest = worker.ingest

    def flaky_ingest(content: str) -> list[str]:
        calls.append(1)
        if len(calls) <= fail_times:
            raise TransientIngestError("embedding API unavailable (simulated 503)")
        return real_ingest(content)

    monkeypatch.setattr(worker, "ingest", flaky_ingest)
    return calls


def test_permanent_failure_is_final_with_a_reason(alice: TestClient, monkeypatch: pytest.MonkeyPatch):
    ws, doc = _create(alice, SIMULATE_PERMANENT + CONTENT)
    calls = _counting_ingest(monkeypatch)
    ingest_document.apply(args=(str(ws), str(doc)))

    body = alice.get(f"/workspaces/{ws}/documents/{doc}").json()["document"]
    assert body["status"] == "failed"
    assert "simulated 422" in body["error"]
    assert len(calls) == 1
    assert _chunks(doc) == []


def test_transient_failure_retries_then_fails(alice: TestClient, monkeypatch: pytest.MonkeyPatch):
    ws, doc = _create(alice, SIMULATE_TRANSIENT + CONTENT)
    calls = _counting_ingest(monkeypatch)
    ingest_document.apply(args=(str(ws), str(doc)))

    body = alice.get(f"/workspaces/{ws}/documents/{doc}").json()["document"]
    assert body["status"] == "failed"
    assert f"gave up after {MAX_RETRIES + 1} attempts" in body["error"]
    assert len(calls) == MAX_RETRIES + 1
    assert _chunks(doc) == []


def test_transient_failure_recovers(document, alice: TestClient, monkeypatch: pytest.MonkeyPatch):
    ws, doc = document
    calls = _counting_ingest(monkeypatch, fail_times=2)
    ingest_document.apply(args=(str(ws), str(doc)))

    body = alice.get(f"/workspaces/{ws}/documents/{doc}").json()["document"]
    assert body["status"] == "ready"
    assert body["error"] is None
    assert len(calls) == 3
    assert len(_chunks(doc)) == 3


def test_a_failed_attempt_hands_the_document_back(document, monkeypatch: pytest.MonkeyPatch):
    ws, doc = document
    _counting_ingest(monkeypatch, fail_times=1)
    with pytest.raises(TransientIngestError):
        ingest_document(str(ws), str(doc))
    assert _status(ws, doc) == "pending"
    assert _claim(ws, doc) is True


def test_document_deleted_during_ingest(document, monkeypatch: pytest.MonkeyPatch):
    ws, doc = document
    real_ingest = worker.ingest

    def ingest_then_delete(content: str) -> list[str]:
        with SessionMaker.begin() as session:
            session.execute(text("DELETE FROM documents WHERE document_id = :d"), {"d": doc})
        return real_ingest(content)

    monkeypatch.setattr(worker, "ingest", ingest_then_delete)
    result = ingest_document.apply(args=(str(ws), str(doc)))
    assert result.status == "SUCCESS"
    assert _chunks(doc) == []


@pytest.mark.parametrize("retries", range(10))
def test_retry_delay_is_exponential_with_jitter_and_capped(retries: int):
    base = min(2**retries, MAX_BACKOFF_SECONDS)
    delays = [retry_delay(retries) for _ in range(200)]
    assert all(0.5 * base <= d <= 1.5 * base for d in delays)
    assert len(set(delays)) > 1


def test_an_expired_lease_can_be_reclaimed(document):
    ws, doc = document
    first = _token(ws, doc)
    assert _token(ws, doc) is None
    _expire_lease(doc)
    second = _token(ws, doc)
    assert second is not None and second != first
    assert _status(ws, doc) == "processing"


def test_a_stale_worker_cannot_write(document):
    ws, doc = document
    stale = _token(ws, doc)
    _expire_lease(doc)
    current = _token(ws, doc)
    with SessionMaker.begin() as session:
        documents = DocumentRepository(session)
        assert documents.mark_ready(ws, doc, stale) is False
        assert documents.release(ws, doc, stale) is False
        assert documents.fail(ws, doc, "late", stale) is False
        assert documents.mark_ready(ws, doc, current) is True


def test_task_reclaims_a_document_from_a_dead_worker(document, alice: TestClient):
    ws, doc = document
    _token(ws, doc)
    _expire_lease(doc)
    ingest_document.apply(args=(str(ws), str(doc)))
    assert alice.get(f"/workspaces/{ws}/documents/{doc}").json()["document"]["status"] == "ready"
    assert len(_chunks(doc)) == 3


def test_task_that_lost_its_lease_writes_nothing(document, monkeypatch: pytest.MonkeyPatch):
    ws, doc = document
    real_ingest = worker.ingest
    thief: list[UUID | None] = []

    def ingest_then_lose_lease(content: str) -> list[str]:
        _expire_lease(doc)
        thief.append(_token(ws, doc))
        return real_ingest(content)

    monkeypatch.setattr(worker, "ingest", ingest_then_lose_lease)
    ingest_document.apply(args=(str(ws), str(doc)))
    assert thief[0] is not None
    assert _status(ws, doc) == "processing"
    assert _chunks(doc) == []


def test_a_live_lease_is_checked_again_after_it_expires(document, monkeypatch: pytest.MonkeyPatch):
    ws, doc = document
    _token(ws, doc)
    scheduled: list[dict] = []
    monkeypatch.setattr(ingest_document, "apply_async", lambda **kw: scheduled.append(kw))
    ingest_document.apply(args=(str(ws), str(doc)))
    assert len(scheduled) == 1
    assert scheduled[0]["args"] == (str(ws), str(doc))
    assert LEASE.total_seconds() - 5 < scheduled[0]["countdown"] <= LEASE.total_seconds() + 1


def test_a_finished_document_is_not_rescheduled(document, monkeypatch: pytest.MonkeyPatch):
    ws, doc = document
    ingest_document.apply(args=(str(ws), str(doc)))
    scheduled: list[dict] = []
    monkeypatch.setattr(ingest_document, "apply_async", lambda **kw: scheduled.append(kw))
    ingest_document.apply(args=(str(ws), str(doc)))
    assert scheduled == []
