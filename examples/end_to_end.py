"""End-to-end demo: ingest -> query -> search, on the batch in sample_data.py.

docker compose up -d --wait
uv run python examples/end_to_end.py
"""

from __future__ import annotations

from sample_data import query_vec, records

from chai import Client


def main() -> None:
    with Client.from_env() as ch:
        ch.drop_table("demo_docs")  # start from a clean slate; also dropped again at the end
        try:
            print("== ingest ==")
            report = ch.ingest("demo_docs", records, order_by=["id"])
            print(report.summary())  # the schema it inferred and every warning

            print("\n== query ==")
            result = ch.query("SELECT id, title, topic, rating FROM demo_docs ORDER BY id")
            print(result.to_llm_context())

            print("\n== query, truncated ==")
            big = ch.query(
                "SELECT number, number * number AS square FROM numbers(1000)", max_rows=5
            )
            print(big.to_llm_context())

            print("\n== search (nearest to query_vec, topics: search or ai) ==")
            hits = ch.search(
                "demo_docs",
                query_vec,
                k=3,
                columns=["id", "title", "topic"],
                filters={"topic": ["search", "ai"]},
            )
            for hit in hits.hits:
                print(f"{hit.score:+.3f}  {hit.record}")
        finally:
            ch.drop_table("demo_docs")


if __name__ == "__main__":
    main()
