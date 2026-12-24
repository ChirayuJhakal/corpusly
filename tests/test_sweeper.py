import uuid
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from kombu.exceptions import OperationalError as BrokerError
from sqlalchemy import text

from corpusly.config import settings
from corpusly.database import SessionMaker
from corpusly.repositories.documents import DocumentRepository
from corpusly.worker import LEASE, celery_app, ingest_document, sweep_pending

STALE = settings.sweep_pending_after_seconds + 1


def _workspace(client: TestClient) -> UUID:
    body = client.post("/workspaces/", json={"workspace_name": f"sweep-{uuid.uuid4().hex[:6]}"})
    return UUID(body.json()["workspace"]["workspace_id"])


def _document(client: TestClient, ws: UUID) -> UUID:
    response = client.post(f"/workspaces/{ws}/documents/", json={"document_name": "doc", "content": "x"})
    assert response.status_code == 202
    return UUID(response.json()["document"]["document_id"])


def _age(doc: UUID, seconds: int = STALE) -> None:
    with SessionMaker.begin() as session:
        session.execute(
            text("UPDATE documents SET updated_at = now() - make_interval(secs => :s) WHERE document_id = :d"),
            {"s": seconds, "d": doc},
        )


def _seconds_since_update(doc: UUID) -> float:
    with SessionMaker.begin() as session:
        return session.execute(
            text("SELECT extract(epoch FROM now() - updated_at) FROM documents WHERE document_id = :d"),
            {"d": doc},
        ).scalar_one()


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(ingest_document, "apply_async", lambda args, **kw: sent.append(tuple(args)))
    return sent


def _broker_down(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args, **kwargs):
        raise BrokerError("Error 61 connecting to localhost:6390. Connection refused.")

    monkeypatch.setattr(ingest_document, "apply_async", refuse)


def test_upload_succeeds_when_the_broker_is_down(alice: TestClient, monkeypatch: pytest.MonkeyPatch):
    ws = _workspace(alice)
    _broker_down(monkeypatch)
    response = alice.post(f"/workspaces/{ws}/documents/", json={"document_name": "doc", "content": "x"})
    assert response.status_code == 202
    assert response.json()["document"]["status"] == "pending"
    documents = alice.get(f"/workspaces/{ws}/documents/").json()["documents"]
    assert [d["status"] for d in documents] == ["pending"]


def test_sweep_reenqueues_a_stale_pending_document_once(alice: TestClient, published):
    ws = _workspace(alice)
    doc = _document(alice, ws)
    published.clear()
    _age(doc)

    assert sweep_pending() == 1
    assert published == [(str(ws), str(doc))]
    assert _seconds_since_update(doc) < 5

    assert sweep_pending() == 0
    assert len(published) == 1


def test_sweep_ignores_fresh_processing_ready_and_failed(alice: TestClient, published):
    ws = _workspace(alice)
    fresh = _document(alice, ws)
    others = {status: _document(alice, ws) for status in ("processing", "ready", "failed")}
    with SessionMaker.begin() as session:
        documents = DocumentRepository(session)
        token = documents.claim(ws, others["processing"], LEASE)
        assert token is not None
        for status in ("ready", "failed"):
            documents.update(ws, others[status], status=status)
    for doc in others.values():
        _age(doc)
    published.clear()

    assert sweep_pending() == 0
    assert published == []
    assert _seconds_since_update(fresh) < 5


def test_sweep_covers_every_workspace(alice: TestClient, bob: TestClient, published):
    docs = []
    for client in (alice, bob):
        ws = _workspace(client)
        docs.append((str(ws), str(_document(client, ws))))
    for _, doc in docs:
        _age(UUID(doc))
    published.clear()

    assert sweep_pending() == 2
    assert sorted(published) == sorted(docs)


def test_sweep_takes_the_oldest_first_in_batches(alice: TestClient, published, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "sweep_batch_size", 2)
    ws = _workspace(alice)
    docs = [_document(alice, ws) for _ in range(3)]
    for extra, doc in enumerate(docs):
        _age(doc, STALE + 100 * (3 - extra))
    published.clear()

    assert sweep_pending() == 2
    assert published == [(str(ws), str(docs[0])), (str(ws), str(docs[1]))]
    assert sweep_pending() == 1
    assert published[-1] == (str(ws), str(docs[2]))


def test_sweep_survives_the_broker_being_down(alice: TestClient, monkeypatch: pytest.MonkeyPatch):
    ws = _workspace(alice)
    doc = _document(alice, ws)
    _age(doc)
    _broker_down(monkeypatch)

    assert sweep_pending() == 0
    assert _seconds_since_update(doc) < 5


def test_sweep_is_scheduled_and_stale_sweeps_expire():
    entry = celery_app.conf.beat_schedule["sweep-pending"]
    assert entry["task"] == "sweep_pending"
    assert entry["schedule"] == settings.sweep_interval_seconds
    assert entry["options"]["expires"] == settings.sweep_interval_seconds


def test_older_finished_documents_do_not_use_up_the_batch(alice: TestClient, published, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "sweep_batch_size", 1)
    ws = _workspace(alice)
    finished = _document(alice, ws)
    stuck = _document(alice, ws)
    with SessionMaker.begin() as session:
        DocumentRepository(session).update(ws, finished, status="ready")
    _age(finished, STALE + 1000)
    _age(stuck)
    published.clear()

    assert sweep_pending() == 1
    assert published == [(str(ws), str(stuck))]
