"""The README quickstart, runnable as is. ``records`` / ``query_vec`` come from sample_data.py.

    docker compose up -d --wait
    uv run python examples/quickstart.py

The ``docs`` table is left in place afterwards so you can keep exploring it, e.g.
``ch.query("SELECT topic, count() FROM docs GROUP BY topic")``.
"""

from __future__ import annotations

from sample_data import query_vec, records

from chai import Client

with Client.from_env() as ch:
    ch.drop_table("docs")  # makes the script re-runnable (ingest into an existing table appends)

    report = ch.ingest("docs", records)  # IngestReport
    result = ch.query("SELECT * FROM docs")  # QueryResult
    hits = ch.search("docs", query_vec, k=5)  # SearchResult

    print(report.summary(), end="\n\n")
    print(result.to_llm_context(), end="\n\n")
    for hit in hits.hits:
        print(f"{hit.score:+.3f}  [{hit.record['topic']}] {hit.record['title']}")
