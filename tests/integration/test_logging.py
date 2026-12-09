"""Logging contract against real ClickHouse 25.8 (plan 004, Proof 7 and 8)."""

from __future__ import annotations

import logging

import pytest

from chai import Client

pytestmark = pytest.mark.integration


def _statement_ids(caplog: pytest.LogCaptureFixture) -> dict[str, str]:
    """query_id -> op ("query" / "command" / "insert") from the chai.transport records."""
    return {
        r.chai_query_id: r.chai_op
        for r in caplog.records
        if r.name == "chai.transport" and hasattr(r, "chai_query_id")
    }


def test_logged_query_ids_are_in_system_query_log(
    live_client: Client, tbl: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger="chai"):
        res = live_client.query("SELECT 42 AS x")
        live_client.ingest(tbl, [{"id": 1}, {"id": 2}])
    ids = _statement_ids(caplog)
    assert ids[res.stats["query_id"]] == "query"
    create = [i for i, op in ids.items() if op == "command"]
    insert = [i for i, op in ids.items() if op == "insert"]
    assert len(create) == 1 and len(insert) == 1
    live_client.query("SYSTEM FLUSH LOGS", readonly=False)
    rows = live_client.query(
        "SELECT query_id, query_kind FROM system.query_log "
        "WHERE query_id IN {ids:Array(String)} AND type = 'QueryFinish'",
        {"ids": [res.stats["query_id"], create[0], insert[0]]},
    ).rows
    kinds = {r["query_id"]: r["query_kind"] for r in rows}
    assert kinds == {res.stats["query_id"]: "Select", create[0]: "Create", insert[0]: "Insert"}


def test_values_never_reach_the_logs_with_the_real_driver(
    live_client: Client, tbl: str, caplog: pytest.LogCaptureFixture
) -> None:
    sentinels = ["SENTINEL-PARAM", "SENTINEL-ROW", "SENTINEL-FILTER", "0.987654321"]
    records = [
        {
            "id": 1,
            "note": "SENTINEL-ROW",
            "category": "SENTINEL-FILTER",
            "embedding": [0.987654321, 0.5, 0.25],
        },
        {"id": 2, "note": "other", "category": "b", "embedding": [0.5, 0.25, 0.125]},
    ]
    with caplog.at_level(logging.DEBUG, logger="chai"):
        live_client.ingest(tbl, records)
        live_client.ingest(tbl, records[1:])  # existing-table path
        live_client.query(
            f"SELECT note FROM {tbl} WHERE note = {{v:String}}", {"v": "SENTINEL-PARAM"}
        )
        live_client.query(f"SELECT note FROM {tbl}")  # returns SENTINEL-ROW as a cell
        live_client.search(tbl, [0.987654321, 0.5, 0.25], filters={"category": "SENTINEL-FILTER"})
    recs = [r for r in caplog.records if r.name.startswith("chai")]
    assert len(recs) > 10
    for r in recs:
        extras = {k: v for k, v in vars(r).items() if k.startswith("chai_")}
        text = r.getMessage() + " " + repr(extras)
        for s in sentinels:
            assert s not in text, (s, r.name, text)
