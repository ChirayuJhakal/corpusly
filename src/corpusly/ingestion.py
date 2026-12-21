import time

CHUNK_SIZE = 500
# Stand-in for an embedding API call per chunk (step 1 of the queues stage: measure
# what slow work inside a request does to the rest of the API).
EMBED_SECONDS_PER_CHUNK = 0.2


def chunk_text(content: str) -> list[str]:
    return [content[i : i + CHUNK_SIZE] for i in range(0, len(content), CHUNK_SIZE)]


def ingest(content: str) -> list[str]:
    chunks = chunk_text(content)
    for _ in chunks:
        time.sleep(EMBED_SECONDS_PER_CHUNK)
    return chunks
