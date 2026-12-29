import time

from opentelemetry import trace

tracer = trace.get_tracer(__name__)

CHUNK_SIZE = 500

EMBED_SECONDS_PER_CHUNK = 0.2

SIMULATE_TRANSIENT = "FAIL_TRANSIENT"
SIMULATE_PERMANENT = "FAIL_PERMANENT"


class TransientIngestError(Exception):
    pass


class PermanentIngestError(Exception):
    pass


def chunk_text(content: str) -> list[str]:
    return [content[i : i + CHUNK_SIZE] for i in range(0, len(content), CHUNK_SIZE)]


def embed(chunk: str) -> None:
    if chunk.startswith(SIMULATE_TRANSIENT):
        raise TransientIngestError("embedding API unavailable (simulated 503)")
    if chunk.startswith(SIMULATE_PERMANENT):
        raise PermanentIngestError("content can't be embedded (simulated 422)")
    time.sleep(EMBED_SECONDS_PER_CHUNK)


def ingest(content: str) -> list[str]:
    chunks = chunk_text(content)
    for i, chunk in enumerate(chunks):
        with tracer.start_as_current_span("embed", attributes={"chunk.index": i}):
            embed(chunk)
    return chunks
