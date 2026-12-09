"""Sample batch shared by the examples: ``records`` (a list of dicts) and ``query_vec``.

The records are deliberately a little messy, the way real application data is, so ingest has
something to infer and report:

- ``rating`` mixes ints, floats and a string -> widened to String, with a WARNING.
- ``author`` is missing from some records     -> Nullable(String), with an INFO.
- ``published`` holds timezone-aware datetimes -> DateTime64(6, 'UTC').
- ``embedding`` holds equal-length float lists -> detected as an embedding, Array(Float32).

The embeddings stand in for a real embedding model. Each is a unit vector pointing mostly along
its topic's axis plus small deterministic noise, so documents on the same topic really are
close and search results are meaningful. No numpy is needed.
"""

from __future__ import annotations

import math
import random
from datetime import datetime, timezone
from typing import Any

DIM = 64  # > 32, so query results show it as "<vector dim=64>" instead of 64 floats
_TOPIC_AXIS = {"storage": 0, "search": 1, "streaming": 2, "ai": 3}


def embed(topic: str, seed: int) -> list[float]:
    """Deterministic fake embedding: mostly ``topic``'s axis, plus a little noise."""
    rng = random.Random(seed)
    v = [rng.gauss(0, 0.05) for _ in range(DIM)]
    v[_TOPIC_AXIS[topic]] += 1.0
    norm = math.sqrt(sum(x * x for x in v))
    return [round(x / norm, 6) for x in v]


def _at(day: int) -> datetime:
    return datetime(2026, 11, day, 9, 30, tzinfo=timezone.utc)


_DOCS: list[tuple[str, str, Any, str | None, list[str]]] = [
    # title, topic, rating, author (None = key omitted), tags
    ("Intro to MergeTree", "storage", 4, "ana", ["engines"]),
    ("Primary keys and sparse indexes", "storage", 4.5, "ben", ["indexes"]),
    ("Partitioning and TTL", "storage", "n/a", None, ["lifecycle"]),
    ("Vector search in ClickHouse", "search", 5, "carla", ["vectors", "ann"]),
    ("Cosine similarity, explained", "search", 3.5, None, ["vectors", "math"]),
    ("Full-text search with tokenbf_v1", "search", 4, "ana", ["text", "indexes"]),
    ("Materialized views for streaming ETL", "streaming", 4, "dev", ["mv", "etl"]),
    ("Kafka engine in production", "streaming", 3, "ben", ["kafka"]),
    ("RAG pipelines on ClickHouse", "ai", 5, "carla", ["rag", "llm"]),
    ("Feature stores for ML inference", "ai", 4.5, None, ["features", "ml"]),
    ("LLM agents over structured data", "ai", "great", "dev", ["agents", "llm"]),
]

records: list[dict[str, Any]] = []
for i, (title, topic, rating, author, tags) in enumerate(_DOCS, start=1):
    record: dict[str, Any] = {
        "id": i,
        "title": title,
        "topic": topic,
        "rating": rating,
        "published": _at(i),
        "tags": tags,
        "embedding": embed(topic, seed=i),
    }
    if author is not None:
        record["author"] = author
    records.append(record)

# Stand-in for embed("how do I find similar documents?"): close to the "search" topic.
query_vec: list[float] = embed("search", seed=1_000)
