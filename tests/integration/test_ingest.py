"""Ingest against a real ClickHouse: schema inference round trip, existing-table rules."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

import pytest

from chai import (
    Client,
    IngestError,
    RecordValidationError,
    SchemaInferenceError,
    SchemaMismatchError,
)

pytestmark = pytest.mark.integration


def ddl(client: Client, sql: str) -> None:
    client.query(sql, readonly=False)


UTC = dt.timezone.utc


def _server_types(client: Client, table: str) -> dict[str, str]:
    db, _, name = table.rpartition(".")
    where = "database = {db:String}" if db else "database = currentDatabase()"
    raw = client._transport.query(
        f"SELECT name, type FROM system.columns WHERE {where} AND table = {{t:String}} "
        "ORDER BY position",
        {"t": name, **({"db": db} if db else {})},
    )
    return {str(n): str(t) for n, t in raw.rows}


def _records() -> list[dict[str, object]]:
    return [
        {
            "flag": True,
            "n": 1,
            "x": 1.5,
            "price": Decimal("1.25"),
            "name": "alpha",
            "naive": dt.datetime(2024, 1, 2, 3, 4, 5),
            "aware": dt.datetime(2024, 1, 2, 3, 4, 5, 123456, tzinfo=UTC),
            "day": dt.date(2024, 1, 2),
            "uid": uuid.UUID(int=5),
            "meta": {"a": 1},
            "maybe": None,
            "embedding": [0.5] * 8,
            "ints": [1, 2],
            "nested": [[1, 2], [3]],
        },
        {
            "flag": False,
            "n": 2**40,
            "x": 2.5,
            "price": Decimal("3.5"),
            "name": "beta",
            "naive": dt.datetime(2024, 1, 2, 3, 4, 6),
            "aware": dt.datetime(2024, 1, 2, 3, 4, 5, tzinfo=dt.timezone(dt.timedelta(hours=2))),
            "day": dt.date(2025, 1, 2),
            "uid": uuid.UUID(int=6),
            "meta": {"b": [1]},
            "maybe": None,
            "embedding": [0.25] * 8,
            "ints": [],
            "nested": [[]],
            "late": 7,  # missing from the first record -> Nullable
        },
    ]


def test_mixed_batch_creates_table_and_round_trips(live_client: Client, tbl: str) -> None:
    report = live_client.ingest(tbl, _records(), order_by=["n"])

    assert report.created_table and report.rows_written == 2 and not report.rejected
    # What the report claims is exactly what the server created.
    assert _server_types(live_client, tbl) == report.schema
    assert report.schema == {
        "flag": "Bool",
        "n": "Int64",
        "x": "Float64",
        "price": "Decimal(38, 2)",
        "name": "String",
        "naive": "DateTime64(6, 'UTC')",
        "aware": "DateTime64(6, 'UTC')",
        "day": "Date32",
        "uid": "UUID",
        "meta": "String",
        "maybe": "Nullable(String)",
        "embedding": "Array(Float32)",
        "ints": "Array(Int64)",
        "nested": "Array(Array(Int64))",
        "late": "Nullable(Int64)",
    }
    warned = {d.column for d in report.warnings}
    assert {"naive", "meta", "maybe"} <= warned

    rows = live_client.query(f"SELECT * FROM {tbl} ORDER BY n").rows
    a, b = rows
    assert a["flag"] is True and b["flag"] is False
    assert (a["n"], b["n"]) == (1, 2**40)
    assert (a["x"], b["x"]) == (1.5, 2.5)
    assert (a["price"], b["price"]) == ("1.25", "3.50")  # Decimal -> str, scale preserved
    assert a["name"] == "alpha"
    assert a["naive"] == "2024-01-02T03:04:05+00:00"  # naive assumed UTC (and said so)
    assert a["aware"] == "2024-01-02T03:04:05.123456+00:00"
    assert b["aware"] == "2024-01-02T01:04:05+00:00"  # +02:00 converted to UTC
    assert (a["day"], b["day"]) == ("2024-01-02", "2025-01-02")
    assert a["uid"] == str(uuid.UUID(int=5))
    assert a["meta"] == '{"a": 1}' and b["meta"] == '{"b": [1]}'
    assert a["maybe"] is None and b["maybe"] is None
    assert a["embedding"] == [0.5] * 8 and b["embedding"] == [0.25] * 8
    assert (a["ints"], b["ints"]) == ([1, 2], [])
    assert (a["nested"], b["nested"]) == ([[1, 2], [3]], [[]])
    assert (a["late"], b["late"]) == (None, 7)


def test_order_by_becomes_the_sorting_key(live_client: Client, tbl: str) -> None:
    live_client.ingest(tbl, [{"id": 2, "v": "b"}, {"id": 1, "v": "a"}], order_by=["id"])
    raw = live_client._transport.query(
        "SELECT sorting_key FROM system.tables WHERE database = currentDatabase() "
        "AND name = {t:String}",
        {"t": tbl},
    )
    assert raw.rows[0][0] == "id"


def test_second_ingest_uses_existing_table(live_client: Client, tbl: str) -> None:
    live_client.ingest(tbl, [{"id": 1, "v": "a"}])
    report = live_client.ingest(tbl, [{"id": 2, "v": "b"}])
    assert not report.created_table and report.schema == {"id": "Int64", "v": "String"}
    assert live_client.query(f"SELECT count() AS c FROM {tbl}").rows == [{"c": 2}]


def _make_typed_table(client: Client, table: str) -> None:
    ddl(
        client,
        f"""CREATE TABLE {table} (
            id Int32,
            kind LowCardinality(String),
            n Nullable(Int32),
            d Int32 DEFAULT 7,
            m Int32 MATERIALIZED id * 2,
            ts DateTime,
            tags Array(String)
        ) ENGINE = MergeTree ORDER BY id""",
    )


def test_existing_table_uses_server_types_and_fills_omitted_columns(
    live_client: Client, tbl: str
) -> None:
    _make_typed_table(live_client, tbl)
    ts = dt.datetime(2024, 5, 6, 7, 8, 9)
    report = live_client.ingest(
        tbl,
        [
            {"id": 1, "kind": "a", "ts": ts, "tags": ["x"]},
            {"id": 2, "kind": "b", "ts": dt.datetime(2024, 5, 6, 9, 8, 9, tzinfo=UTC)},
        ],
    )
    assert not report.created_table and report.rows_written == 2
    assert report.schema == _server_types(live_client, tbl)
    assert report.schema["kind"] == "LowCardinality(String)"
    # `n` and `d` appear in no record: omitted from the INSERT, the table decides.
    assert any(
        "omitted" in d.reason and "n" in d.column and "d" in d.column for d in report.decisions
    )

    rows = live_client.query(f"SELECT id, kind, n, d, m, ts, tags FROM {tbl} ORDER BY id").rows
    assert rows[0] == {
        "id": 1,
        "kind": "a",
        "n": None,
        "d": 7,  # DEFAULT applied
        "m": 2,  # MATERIALIZED computed by the server
        "ts": "2024-05-06T07:08:09",
        "tags": ["x"],
    }
    assert rows[1]["tags"] == []  # missing Array -> []
    assert rows[1]["m"] == 4


def test_nullable_missing_in_some_records_is_null(live_client: Client, tbl: str) -> None:
    _make_typed_table(live_client, tbl)
    live_client.ingest(
        tbl,
        [
            {"id": 1, "kind": "a", "ts": dt.datetime(2024, 1, 1), "n": 5},
            {"id": 2, "kind": "a", "ts": dt.datetime(2024, 1, 1)},
        ],
    )
    rows = live_client.query(f"SELECT id, n, d FROM {tbl} ORDER BY id").rows
    assert rows == [{"id": 1, "n": 5, "d": 7}, {"id": 2, "n": None, "d": 7}]


def test_default_column_supplied_by_only_some_records_is_a_clear_row_error(
    live_client: Client, tbl: str
) -> None:
    """One INSERT has one column list, so a DEFAULT can't apply to just some rows."""
    _make_typed_table(live_client, tbl)
    base = {"kind": "a", "ts": dt.datetime(2024, 1, 1)}
    with pytest.raises(RecordValidationError) as info:
        live_client.ingest(tbl, [{"id": 1, "d": 9, **base}, {"id": 2, **base}])
    (err,) = info.value.errors
    assert (err.index, err.column) == (1, "d")
    assert "DEFAULT" in err.message  # says how to fix it instead of "has no default"

    report = live_client.ingest(
        tbl, [{"id": 1, "d": 9, **base}, {"id": 2, **base}], on_invalid="skip"
    )
    assert report.rows_written == 1
    assert live_client.query(f"SELECT id, d FROM {tbl}").rows == [{"id": 1, "d": 9}]


def test_materialized_column_supplied_is_a_row_error(live_client: Client, tbl: str) -> None:
    _make_typed_table(live_client, tbl)
    good = {"id": 1, "kind": "a", "ts": dt.datetime(2024, 1, 1)}
    bad = {"id": 2, "kind": "a", "ts": dt.datetime(2024, 1, 1), "m": 99}

    with pytest.raises(RecordValidationError) as info:
        live_client.ingest(tbl, [good, bad])
    assert [(e.index, e.column) for e in info.value.errors] == [(1, "m")]
    assert live_client.query(f"SELECT count() AS c FROM {tbl}").rows == [{"c": 0}]

    report = live_client.ingest(tbl, [good, bad], on_invalid="skip")
    assert report.rows_written == 1 and [e.index for e in report.rejected] == [1]
    assert live_client.query(f"SELECT id, m FROM {tbl}").rows == [{"id": 1, "m": 2}]


def test_extra_columns_error_or_ignore(live_client: Client, tbl: str) -> None:
    _make_typed_table(live_client, tbl)
    rec = {"id": 1, "kind": "a", "ts": dt.datetime(2024, 1, 1), "bogus": 1}
    with pytest.raises(SchemaMismatchError, match="bogus"):
        live_client.ingest(tbl, [rec])
    assert live_client.query(f"SELECT count() AS c FROM {tbl}").rows == [{"c": 0}]

    report = live_client.ingest(tbl, [rec], extra_columns="ignore")
    assert report.rows_written == 1
    assert any(d.column == "bogus" and d.severity.value == "warning" for d in report.decisions)
    assert live_client.query(f"SELECT count() AS c FROM {tbl}").rows == [{"c": 1}]


def test_out_of_range_int32_is_a_row_error_not_a_server_error(
    live_client: Client, tbl: str
) -> None:
    _make_typed_table(live_client, tbl)
    base = {"kind": "a", "ts": dt.datetime(2024, 1, 1)}
    recs = [{"id": 1, **base}, {"id": 2**31, **base}, {"id": -(2**31) - 1, **base}]
    with pytest.raises(RecordValidationError) as info:
        live_client.ingest(tbl, recs)
    assert [e.index for e in info.value.errors] == [1, 2]

    report = live_client.ingest(tbl, recs, on_invalid="skip")
    assert report.rows_written == 1 and len(report.rejected) == 2
    assert live_client.query(f"SELECT id FROM {tbl}").rows == [{"id": 1}]


def test_db_dot_table_targets_the_other_database(live_client: Client, second_db: str) -> None:
    target = f"{second_db}.events"
    report = live_client.ingest(target, [{"id": 1, "v": "a"}, {"id": 2, "v": None}])
    assert report.created_table and report.table == target
    assert report.schema == {"id": "Int64", "v": "Nullable(String)"}
    assert _server_types(live_client, target) == report.schema

    # Existing-table path through the qualified name.
    again = live_client.ingest(target, [{"id": 3, "v": "c"}])
    assert not again.created_table and again.rows_written == 1
    assert live_client.query(f"SELECT count() AS c FROM {target}").rows == [{"c": 3}]
    # ...and nothing leaked into the default database.
    assert live_client.query(
        "SELECT count() AS c FROM system.tables WHERE name = 'events' "
        "AND database = currentDatabase()"
    ).rows == [{"c": 0}]
    live_client.drop_table(target)
    assert live_client.query(
        f"SELECT count() AS c FROM system.tables WHERE name = 'events' AND database = '{second_db}'"
    ).rows == [{"c": 0}]


def test_on_invalid_skip_writes_only_valid_rows(live_client: Client, tbl: str) -> None:
    live_client.ingest(tbl, [{"id": 1, "v": 1.5}])  # table: id Int64, v Float64
    report = live_client.ingest(
        tbl,
        [{"id": 2, "v": 2.5}, {"id": "three", "v": 1.0}, {"id": 4, "v": "x"}, {"id": 5, "v": 5.5}],
        on_invalid="skip",
    )
    assert (report.rows_received, report.rows_written) == (4, 2)
    assert {e.index for e in report.rejected} == {1, 2}
    assert "Rejected 2 rows" in report.summary()
    ids = [r["id"] for r in live_client.query(f"SELECT id FROM {tbl} ORDER BY id").rows]
    assert ids == [1, 2, 5]


def test_rejected_new_table_batch_creates_nothing(live_client: Client, tbl: str) -> None:
    with pytest.raises(SchemaInferenceError, match="not a mapping"):
        live_client.ingest(tbl, [{"id": 1}, 5])  # type: ignore[list-item]
    assert live_client.query(
        "SELECT count() AS c FROM system.tables WHERE database = currentDatabase() "
        "AND name = {t:String}",
        {"t": tbl},
    ).rows == [{"c": 0}]


def test_chunking_writes_every_row_in_order(live_client: Client, tbl: str) -> None:
    n = 2503
    recs = [{"id": i, "v": f"row{i}"} for i in range(n)]
    report = live_client.ingest(tbl, recs, batch_size=100, order_by=["id"])
    assert report.rows_written == n
    got = live_client.query(
        f"SELECT count() AS c, sum(id) AS s, min(id) AS lo, max(id) AS hi FROM {tbl}"
    ).rows[0]
    assert got == {"c": n, "s": n * (n - 1) // 2, "lo": 0, "hi": n - 1}


def test_failing_chunk_raises_ingest_error_and_keeps_earlier_chunks(
    live_client: Client, tbl: str
) -> None:
    """A realistic mid-batch failure: a NOT NULL-ish server-side rejection.

    ``Enum`` is passed through unvalidated by chai ("validated by server"), so a bad enum value
    in the second chunk is only caught by ClickHouse.
    """
    ddl(live_client, f"CREATE TABLE {tbl} (id Int32, e Enum8('a' = 1, 'b' = 2)) ENGINE = Memory")
    recs = [{"id": i, "e": "a"} for i in range(4)] + [{"id": 4, "e": "nope"}, {"id": 5, "e": "b"}]
    with pytest.raises(IngestError) as info:
        live_client.ingest(tbl, recs, batch_size=2)
    err = info.value
    assert err.table == tbl and err.rows_written == 4
    assert err.__cause__ is not None
    assert "not atomic" in str(err)
    assert live_client.query(f"SELECT count() AS c FROM {tbl}").rows == [{"c": 4}]


def test_naive_datetime_into_an_existing_non_utc_column_is_utc_and_warns(
    live_client: Client, tbl: str
) -> None:
    ddl(
        live_client,
        f"CREATE TABLE {tbl} (id Int8, seen DateTime('Asia/Tokyo')) ENGINE = MergeTree ORDER BY id",
    )
    report = live_client.ingest(tbl, [{"id": 1, "seen": dt.datetime(2024, 1, 1, 12)}])
    (warning,) = report.warnings
    assert warning.column == "seen" and "UTC" in warning.reason
    # 12:00 UTC is 21:00 in Tokyo.
    assert live_client.query(f"SELECT seen FROM {tbl}").rows == [
        {"seen": "2024-01-01T21:00:00+09:00"}
    ]


# -- 003: v1 review fixes ------------------------------------------------------------------------


def _table_count(client: Client, table: str) -> int:
    rows = client.query(
        "SELECT count() AS c FROM system.tables WHERE database = currentDatabase() "
        "AND name = {t:String}",
        {"t": table},
    ).rows
    return int(rows[0]["c"])


def test_non_text_into_existing_string_column_is_stored_and_warned(
    live_client: Client, tbl: str
) -> None:  # R1
    ddl(
        live_client,
        f"CREATE TABLE {tbl} (id Int64, payload String, tags Array(String)) "
        "ENGINE = MergeTree ORDER BY id",
    )
    report = live_client.ingest(
        tbl,
        [{"id": 1, "payload": {"a": 1}, "tags": [True, "x"]}, {"id": 2, "payload": 1.5}],
    )
    assert {w.column for w in report.warnings} == {"payload", "tags"}
    assert live_client.query(f"SELECT payload, tags FROM {tbl} ORDER BY id").rows == [
        {"payload": '{"a": 1}', "tags": ["true", "x"]},
        {"payload": "1.5", "tags": []},
    ]


def test_missing_ipv4_is_a_row_error_not_zero_address(live_client: Client, tbl: str) -> None:  # R2
    ddl(
        live_client,
        f"CREATE TABLE {tbl} (id Int64, ip IPv4, big Int128, m Map(String, Int64)) "
        "ENGINE = MergeTree ORDER BY id",
    )
    records = [
        {"id": 1, "ip": "10.0.0.1", "big": 1},  # m missing: {} (like [] for arrays)
        {"id": 2, "big": 2},  # ip missing: the driver used to store 0.0.0.0
        {"id": 3, "ip": "10.0.0.3", "big": None},  # big None: the driver used to fail the chunk
    ]
    with pytest.raises(RecordValidationError) as ei:
        live_client.ingest(tbl, records)
    assert [(e.index, e.column) for e in ei.value.errors] == [(1, "ip"), (2, "big")]
    report = live_client.ingest(tbl, records, on_invalid="skip")
    assert report.rows_written == 1
    assert live_client.query(f"SELECT id, toString(ip) AS ip, m FROM {tbl}").rows == [
        {"id": 1, "ip": "10.0.0.1", "m": {}}
    ]


def test_embedding_beyond_float32_range_round_trips(live_client: Client, tbl: str) -> None:  # R4
    report = live_client.ingest(
        tbl, [{"id": 1, "embedding": [1e300, 1.0]}, {"id": 2, "embedding": [0.5, 0.25]}]
    )
    assert report.schema["embedding"] == "Array(Float64)"
    assert _server_types(live_client, tbl)["embedding"] == "Array(Float64)"
    rows = live_client.query(f"SELECT embedding FROM {tbl} ORDER BY id", vector_mode="full").rows
    assert rows == [{"embedding": [1e300, 1.0]}, {"embedding": [0.5, 0.25]}]


def test_lone_surrogate_is_row_error_and_creates_nothing(
    live_client: Client, tbl: str
) -> None:  # R5
    records = [{"id": 1, "title": "ok"}, {"id": 2, "title": "bad \ud800"}]
    with pytest.raises(RecordValidationError, match="surrogate"):
        live_client.ingest(tbl, records)
    assert _table_count(live_client, tbl) == 0
    report = live_client.ingest(tbl, records, on_invalid="skip")
    assert report.rows_written == 1 and [e.index for e in report.rejected] == [1]
    assert live_client.query(f"SELECT title FROM {tbl}").rows == [{"title": "ok"}]


def test_null_capable_passthrough_columns_on_the_server(live_client: Client, tbl: str) -> None:
    """003 review. JSON stores None as {} and Variant as NULL; the driver would store a None in
    Dynamic as the string 'NULL', so Dynamic must be omitted from every record to get NULL."""
    ddl(
        live_client,
        f"CREATE TABLE {tbl} (id Int64, j JSON, v Variant(String, UInt64), d Dynamic) "
        "ENGINE = MergeTree ORDER BY id",
    )
    report = live_client.ingest(
        tbl, [{"id": 1}, {"id": 2, "j": None, "v": None}, {"id": 3, "v": 5}]
    )
    assert report.rows_written == 3
    rows = live_client.query(
        f"SELECT id, toString(j) AS j, isNull(v) AS v_null, isNull(d) AS d_null "
        f"FROM {tbl} ORDER BY id"
    ).rows
    assert rows == [
        {"id": 1, "j": "{}", "v_null": 1, "d_null": 1},
        {"id": 2, "j": "{}", "v_null": 1, "d_null": 1},
        {"id": 3, "j": "{}", "v_null": 0, "d_null": 1},
    ]
    with pytest.raises(RecordValidationError, match="'NULL'"):
        live_client.ingest(tbl, [{"id": 4, "d": "x"}, {"id": 5, "d": None}])


def test_server_filled_passthrough_columns(live_client: Client, tbl: str) -> None:
    """003 re-review (RV5): geo aliases and SimpleAggregateFunction(f, Nullable(T)) worked at
    HEAD and must keep working, whether omitted everywhere or None in some records."""
    ddl(
        live_client,
        f"CREATE TABLE {tbl} (id UInt32, ring Ring, "
        "last SimpleAggregateFunction(anyLast, Nullable(String))) ENGINE = MergeTree ORDER BY id",
    )
    assert live_client.ingest(tbl, [{"id": 1}]).rows_written == 1
    report = live_client.ingest(
        tbl, [{"id": 2, "ring": [(0.0, 0.0), (1.0, 1.0)], "last": "x"}, {"id": 3, "last": None}]
    )
    assert report.rows_written == 2
    rows = live_client.query(
        f"SELECT id, length(ring) AS n, isNull(last) AS null_last FROM {tbl} ORDER BY id"
    ).rows
    assert rows == [
        {"id": 1, "n": 0, "null_last": 1},
        {"id": 2, "n": 2, "null_last": 0},
        {"id": 3, "n": 0, "null_last": 1},
    ]
