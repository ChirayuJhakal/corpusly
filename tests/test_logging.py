import io
import json
import logging
import uuid

import pytest
from celery import signals
from conftest import PASSWORD
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider

from corpusly import ingestion
from corpusly.logs import JsonFormatter
from corpusly.worker import ingest_document


@pytest.fixture
def log_lines():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    yield lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    root.removeHandler(handler)
    root.setLevel(level)


def _access(lines: list[dict]) -> list[dict]:
    return [line for line in lines if line["logger"] == "corpusly.access"]


def _workspace(alice: TestClient) -> str:
    response = alice.post("/workspaces/", json={"workspace_name": f"logs-{uuid.uuid4().hex[:6]}"})
    return response.json()["workspace"]["workspace_id"]


def test_one_access_line_per_request(alice: TestClient, log_lines):
    ws = _workspace(alice)
    response = alice.get(f"/workspaces/{ws}/documents/", headers={"X-Request-ID": "req-list-1"})

    [line] = [a for a in _access(log_lines()) if a["request_id"] == "req-list-1"]
    assert response.headers["X-Request-ID"] == "req-list-1"
    assert line["method"] == "GET"
    assert line["route"] == "/workspaces/{workspace_id}/documents/"
    assert line["status"] == 200
    assert line["workspace_id"] == ws
    assert line["user_id"]
    assert line["duration_ms"] >= 0


def test_an_oversized_request_id_is_replaced(client: TestClient, log_lines):
    response = client.get("/", headers={"X-Request-ID": "x" * 500})
    request_id = response.headers["X-Request-ID"]
    assert uuid.UUID(request_id)
    assert [a["request_id"] for a in _access(log_lines())] == [request_id]


def test_upload_passes_its_request_id_to_the_task(alice: TestClient, log_lines):
    ws = _workspace(alice)
    published = []

    def capture(headers=None, **_):
        published.append(dict(headers))

    signals.before_task_publish.connect(capture)
    try:
        response = alice.post(
            f"/workspaces/{ws}/documents/",
            json={"document_name": "doc", "content": "abc"},
            headers={"X-Request-ID": "req-upload-1"},
        )
    finally:
        signals.before_task_publish.disconnect(capture)
    doc = response.json()["document"]["document_id"]

    assert [h["request_id"] for h in published if h["task"] == "ingest_document"] == ["req-upload-1"]
    [queued] = [line for line in log_lines() if line["msg"] == "ingest queued"]
    assert queued["request_id"] == "req-upload-1"
    assert queued["document_id"] == doc


def test_worker_lines_name_the_document(alice: TestClient, log_lines, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ingestion, "EMBED_SECONDS_PER_CHUNK", 0)
    ws = _workspace(alice)
    doc = alice.post(f"/workspaces/{ws}/documents/", json={"document_name": "d", "content": "abc"}).json()["document"]["document_id"]

    ingest_document.apply(args=(ws, doc))

    [ready] = [line for line in log_lines() if line["msg"] == "document ready"]
    assert ready["document_id"] == doc
    assert ready["workspace_id"] == ws
    assert ready["task"] == "ingest_document"
    assert ready["request_id"]


def test_logs_hold_no_password_or_token(make_user, log_lines):
    headers = make_user("logs@example.com")
    token = headers["Authorization"].removeprefix("Bearer ")
    output = json.dumps(log_lines())

    assert len(_access(log_lines())) == 2
    assert PASSWORD not in output
    assert token not in output
    assert "$argon2" not in output


def test_passing_health_checks_are_not_logged(client: TestClient, log_lines):
    client.get("/health")
    client.get("/health/ready")
    assert _access(log_lines()) == []


def test_lines_inside_a_span_carry_its_trace_id(log_lines):
    tracer = TracerProvider().get_tracer("test")
    with tracer.start_as_current_span("work") as span:
        logging.getLogger("corpusly.test").info("inside")
    logging.getLogger("corpusly.test").info("outside")

    inside, outside = [line for line in log_lines() if line["logger"] == "corpusly.test"]
    assert inside["trace_id"] == format(span.get_span_context().trace_id, "032x")
    assert inside["span_id"] == format(span.get_span_context().span_id, "016x")
    assert "trace_id" not in outside
