"""Ingest orchestration against FakeTransport: assert on the recorded SQL and inserts."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

import pytest

from chai import (
    Client,
    ClientConfig,
    IngestError,
    InvalidIdentifierError,
    QueryError,
    RecordValidationError,
    SchemaInferenceError,
    SchemaMismatchError,
    Severity,
)
from chai.models import IngestReport, RowError
from chai.transport import RawResult
from conftest import FakeTransport

DOCS = [
    {"id": 1, "title": "a", "score": 0.5},
    {"id": 2, "title": "b", "score": 1.5},
]


def _columns(*cols: tuple[str, str, str]) -> RawResult:
    return RawResult(("name", "type", "default_kind"), ("String", "String", "String"), list(cols))


def existing(fake: FakeTransport, *cols: tuple[str, str] | tuple[str, str, str]) -> None:
    rows = [c if len(c) == 3 else (c[0], c[1], "") for c in cols]
    fake.respond("system.columns", _columns(*rows))  # type: ignore[arg-type]


def decisions_for(report: IngestReport, column: str) -> list[Any]:
    return [d for d in report.decisions if d.column == column]


# ---------------------------------------------------------------- new table


def test_new_table_ddl_and_insert(client: Client, fake: FakeTransport) -> None:
    report = client.ingest("docs", DOCS)

    (ddl,) = fake.of("command")
    assert ddl.sql == (
        "CREATE TABLE IF NOT EXISTS `docs` "
        "(`id` Int64, `title` String, `score` Float64) "
        "ENGINE = MergeTree ORDER BY tuple()"
    )
    (ins,) = fake.of("insert")
    assert ins.table == "docs"
    assert ins.column_names == ("id", "title", "score")
    assert ins.column_types == ("Int64", "String", "Float64")  # inferred types
    assert ins.rows == [(1, "a", 0.5), (2, "b", 1.5)]
    assert report.created_table and report.rows_received == 2 and report.rows_written == 2
    assert report.schema == {"id": "Int64", "title": "String", "score": "Float64"}
    assert report.rejected == ()


def test_ddl_runs_before_insert_and_after_describe(client: Client, fake: FakeTransport) -> None:
    client.ingest("docs", DOCS)
    assert [c.method for c in fake.calls] == ["query", "command", "insert"]
    assert "system.columns" in (fake.calls[0].sql or "")


def test_new_table_order_by_columns(client: Client, fake: FakeTransport) -> None:
    report = client.ingest("docs", DOCS, order_by=["id", "title"])
    assert fake.of("command")[0].sql == (
        "CREATE TABLE IF NOT EXISTS `docs` (`id` Int64, `title` String, `score` Float64) "
        "ENGINE = MergeTree ORDER BY (`id`, `title`)"
    )
    assert decisions_for(report, "order_by") == []


def test_order_by_string_is_one_column(client: Client, fake: FakeTransport) -> None:
    client.ingest("docs", DOCS, order_by="id")  # type: ignore[arg-type]
    assert fake.of("command")[0].sql.endswith("ORDER BY (`id`)")  # type: ignore[union-attr]


def test_no_order_by_is_reported_as_info(client: Client) -> None:
    report = client.ingest("docs", DOCS)
    (d,) = decisions_for(report, "order_by")
    assert d.severity is Severity.INFO and "tuple()" in d.reason


def test_database_qualified_table_is_quoted_and_targeted(
    client: Client, fake: FakeTransport
) -> None:
    client.ingest("analytics.docs", DOCS)
    assert fake.of("command")[0].sql.startswith(  # type: ignore[union-attr]
        "CREATE TABLE IF NOT EXISTS `analytics`.`docs` ("
    )
    assert fake.of("insert")[0].table == "analytics.docs"
    params = fake.of("query")[0].params
    assert params == {"table": "docs", "database": "analytics"}


@pytest.mark.parametrize(
    ("records", "order_by", "match"),
    [
        (DOCS, ["nope"], "not in the inferred schema"),
        ([{"id": 1, "n": None}, {"id": 2, "n": "x"}], ["n"], "Nullable"),
        ([{"id": 1}, {"id": 2, "n": "x"}], ["n"], "Nullable"),
        ([{"id": 1, "v": [0.1, 0.2]}], ["v"], "array"),
        (DOCS, ["id", "id"], "more than once"),
    ],
)
def test_bad_order_by_rejected_before_any_ddl(
    client: Client,
    fake: FakeTransport,
    records: list[dict[str, Any]],
    order_by: list[str],
    match: str,
) -> None:
    with pytest.raises(SchemaInferenceError, match=match):
        client.ingest("docs", records, order_by=order_by)
    assert fake.of("command") == [] and fake.of("insert") == []


def test_order_by_identifier_is_validated(client: Client, fake: FakeTransport) -> None:
    with pytest.raises(InvalidIdentifierError):
        client.ingest("docs", DOCS, order_by=["id; DROP TABLE x"])
    assert fake.of("command") == []


def test_inferred_types_are_used_for_insert(client: Client, fake: FakeTransport) -> None:
    ts = datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    records = [
        {"id": 1, "ts": ts, "emb": [0.1, 0.2, 0.3], "maybe": None},
        {"id": 2, "ts": ts, "emb": [0.3, 0.2, 0.1], "maybe": "x"},
    ]
    report = client.ingest("t", records)
    (ins,) = fake.of("insert")
    assert ins.column_types == (
        "Int64",
        "DateTime64(6, 'UTC')",
        "Array(Float32)",
        "Nullable(String)",
    )
    assert ins.column_types == tuple(report.schema.values())


def test_quoted_identifiers_in_ddl(client: Client, fake: FakeTransport) -> None:
    client.ingest("t", [{"_a1": 1, "Select": 2}])
    assert "(`_a1` Int64, `Select` Int64)" in (fake.of("command")[0].sql or "")


def test_unsafe_column_name_rejected_before_ddl(client: Client, fake: FakeTransport) -> None:
    with pytest.raises(InvalidIdentifierError):
        client.ingest("t", [{"a b": 1}])
    assert fake.of("command") == []


def test_on_conflict_error_propagates_without_ddl(client: Client, fake: FakeTransport) -> None:
    with pytest.raises(SchemaInferenceError):
        client.ingest("t", [{"a": 1}, {"a": "x"}], on_conflict="error")
    assert fake.of("command") == [] and fake.of("insert") == []


def test_on_conflict_widen_reports_warning(client: Client, fake: FakeTransport) -> None:
    report = client.ingest("t", [{"a": 1}, {"a": "x"}])
    assert fake.of("insert")[0].rows == [("1",), ("x",)]
    (w,) = report.warnings
    assert w.column == "a" and w.chosen_type == "String"


def test_empty_batch_new_table(client: Client, fake: FakeTransport) -> None:
    with pytest.raises(SchemaInferenceError, match="empty"):
        client.ingest("t", [])
    assert fake.of("command") == []


def test_accepts_any_iterable(client: Client, fake: FakeTransport) -> None:
    report = client.ingest("t", (r for r in DOCS))
    assert report.rows_written == 2 and fake.of("insert")[0].rows[0][0] == 1


# ---------------------------------------------------------------- validation policy


def test_on_invalid_raise_lists_all_errors_and_writes_nothing(
    client: Client, fake: FakeTransport
) -> None:
    # Existing table so the types are fixed by the server.
    existing(fake, ("id", "Int64"), ("name", "String"))
    records = [
        {"id": 1, "name": "ok"},
        {"id": "bad", "name": "x"},
        {"id": 3, "name": "y"},
        {"id": 4.5, "name": "z"},
        {"id": 5, "name": None},
    ]
    with pytest.raises(RecordValidationError) as ei:
        client.ingest("t", records)
    err = ei.value
    assert [(e.index, e.column) for e in err.errors] == [(1, "id"), (3, "id"), (4, "name")]
    msg = str(err)
    assert "3 of 5 record(s)" in msg and "row 1, column id" in msg and "nothing was written" in msg
    assert "... and" not in msg  # exactly 3 errors: all shown
    assert fake.of("command") == [] and fake.of("insert") == []


def test_on_invalid_raise_message_shows_first_three_only(
    client: Client, fake: FakeTransport
) -> None:
    existing(fake, ("id", "Int64"))
    with pytest.raises(RecordValidationError) as ei:
        client.ingest("t", [{"id": "x"}] * 5)
    assert len(ei.value.errors) == 5
    assert "row 2, column id" in str(ei.value)
    assert "row 3" not in str(ei.value) and "... and 2 more" in str(ei.value)


OLD = datetime(1800, 1, 1, tzinfo=timezone.utc)  # inferred as DateTime64, outside its range
NEW = datetime(2024, 1, 1, tzinfo=timezone.utc)


def test_new_table_invalid_rows_raise_before_ddl(client: Client, fake: FakeTransport) -> None:
    records = [{"id": 1, "ts": NEW}, {"id": 2, "ts": OLD}, {"id": 3, "ts": OLD}]
    with pytest.raises(RecordValidationError) as ei:
        client.ingest("t", records)
    assert [e.index for e in ei.value.errors] == [1, 2]
    assert fake.of("command") == [] and fake.of("insert") == []  # nothing left behind


def test_on_invalid_skip_writes_valid_rows_and_reports_rejects(
    client: Client, fake: FakeTransport
) -> None:
    existing(fake, ("id", "Int64"), ("name", "String"))
    records = [
        {"id": 1, "name": "a"},
        {"id": "bad", "name": "b"},
        {"id": 3, "name": "c"},
        "not a mapping",
    ]
    report = client.ingest("t", records, on_invalid="skip")  # type: ignore[arg-type]
    (ins,) = fake.of("insert")
    assert ins.rows == [(1, "a"), (3, "c")]
    assert report.rows_received == 4 and report.rows_written == 2
    assert [e.index for e in report.rejected] == [1, 3]
    assert isinstance(report.rejected[0], RowError)


def test_skip_with_zero_valid_rows_existing_table_issues_no_insert(
    client: Client, fake: FakeTransport
) -> None:
    existing(fake, ("id", "Int64"))
    report = client.ingest("t", [{"id": "a"}, {"id": "b"}], on_invalid="skip")
    assert fake.of("insert") == [] and fake.of("command") == []
    assert report.rows_written == 0 and len(report.rejected) == 2


def test_new_table_skip_writes_valid_rows(client: Client, fake: FakeTransport) -> None:
    records = [{"id": 1, "ts": NEW}, {"id": 2, "ts": OLD}, {"id": 3, "ts": NEW}]
    report = client.ingest("t", records, on_invalid="skip")
    assert len(fake.of("command")) == 1
    assert fake.of("insert")[0].rows == [(1, NEW), (3, NEW)]
    assert report.created_table and report.rows_written == 2
    assert [e.index for e in report.rejected] == [1]


def test_skip_with_zero_valid_rows_new_table_still_creates(
    client: Client, fake: FakeTransport
) -> None:
    report = client.ingest("t", [{"id": 1, "ts": OLD}], on_invalid="skip")
    assert len(fake.of("command")) == 1 and fake.of("insert") == []
    assert report.created_table and report.rows_written == 0 and len(report.rejected) == 1


# ---------------------------------------------------------------- existing table


def test_existing_table_uses_server_types_and_never_ddl(
    client: Client, fake: FakeTransport
) -> None:
    existing(
        fake,
        ("id", "UInt32"),
        ("title", "LowCardinality(String)"),
        ("ts", "DateTime64(3, 'UTC')"),
    )
    ts = datetime(2024, 1, 1, tzinfo=timezone.utc)
    report = client.ingest("t", [{"id": 1, "title": "a", "ts": ts}])
    assert fake.of("command") == []
    (ins,) = fake.of("insert")
    assert ins.column_names == ("id", "title", "ts")
    assert ins.column_types == ("UInt32", "LowCardinality(String)", "DateTime64(3, 'UTC')")
    assert not report.created_table and report.rows_written == 1
    assert report.schema == {
        "id": "UInt32",
        "title": "LowCardinality(String)",
        "ts": "DateTime64(3, 'UTC')",
    }


def test_existing_table_validates_against_server_ranges(
    client: Client, fake: FakeTransport
) -> None:
    existing(fake, ("n", "UInt8"))
    with pytest.raises(RecordValidationError, match="out of range for UInt8"):
        client.ingest("t", [{"n": 300}])


def test_extra_columns_error_lists_extras_sorted_and_table_columns(
    client: Client, fake: FakeTransport
) -> None:
    existing(fake, ("id", "Int64"), ("title", "String"))
    with pytest.raises(SchemaMismatchError) as ei:
        client.ingest("t", [{"id": 1, "zeta": 1}, {"id": 2, "alpha": "x"}])
    msg = str(ei.value)
    assert "alpha, zeta" in msg and "id, title" in msg
    assert fake.of("insert") == []


def test_extra_columns_error_even_with_skip(client: Client, fake: FakeTransport) -> None:
    existing(fake, ("id", "Int64"))
    with pytest.raises(SchemaMismatchError):
        client.ingest("t", [{"id": 1, "x": 1}], on_invalid="skip")


def test_extra_columns_ignore_drops_with_warning(
    client: Client, fake: FakeTransport, caplog: pytest.LogCaptureFixture
) -> None:
    existing(fake, ("id", "Int64"), ("title", "String"))
    with caplog.at_level(logging.WARNING, logger="chai.ingest"):
        report = client.ingest(
            "t",
            [{"id": 1, "title": "a", "junk": 1}, {"id": 2, "title": "b", "junk": "x"}],
            extra_columns="ignore",
        )
    (ins,) = fake.of("insert")
    assert ins.column_names == ("id", "title") and ins.rows == [(1, "a"), (2, "b")]
    (w,) = report.warnings
    assert w.column == "junk" and w.severity is Severity.WARNING
    assert w.observed == ("int", "str")
    assert any("junk" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


def test_materialized_column_supplied_is_row_error(client: Client, fake: FakeTransport) -> None:
    existing(fake, ("id", "Int64"), ("h", "UInt64", "MATERIALIZED"), ("a", "Int64", "ALIAS"))
    with pytest.raises(RecordValidationError) as ei:
        client.ingest("t", [{"id": 1}, {"id": 2, "h": 5}, {"id": 3, "a": 1}])
    assert [(e.index, e.column) for e in ei.value.errors] == [(1, "h"), (2, "a")]
    assert "MATERIALIZED" in ei.value.errors[0].message
    assert fake.of("insert") == []


def test_materialized_column_supplied_skip_drops_only_those_rows(
    client: Client, fake: FakeTransport
) -> None:
    existing(fake, ("id", "Int64"), ("h", "UInt64", "MATERIALIZED"))
    report = client.ingest("t", [{"id": 1}, {"id": 2, "h": 5}, {"id": 3}], on_invalid="skip")
    (ins,) = fake.of("insert")
    assert ins.column_names == ("id",) and ins.rows == [(1,), (3,)]
    assert [e.index for e in report.rejected] == [1]


def test_columns_absent_from_all_records_are_omitted(client: Client, fake: FakeTransport) -> None:
    existing(
        fake,
        ("id", "Int64"),
        ("created", "DateTime", "DEFAULT"),
        ("note", "Nullable(String)"),
        ("tags", "Array(String)"),
        ("m", "Map(String, String)"),
    )
    report = client.ingest("t", [{"id": 1}, {"id": 2}])
    (ins,) = fake.of("insert")
    assert ins.column_names == ("id",) and ins.column_types == ("Int64",)
    (d,) = [d for d in report.decisions if "omitted" in d.reason]
    assert d.severity is Severity.INFO
    assert d.column == "created, note, tags, m"


def test_required_column_absent_from_all_records_is_row_error(
    client: Client, fake: FakeTransport
) -> None:
    existing(fake, ("id", "Int64"), ("name", "String"))
    with pytest.raises(RecordValidationError) as ei:
        client.ingest("t", [{"id": 1}, {"id": 2}])
    assert [(e.index, e.column) for e in ei.value.errors] == [(0, "name"), (1, "name")]
    assert "missing required value" in ei.value.errors[0].message


def test_column_present_in_some_records_nullable_gets_none(
    client: Client, fake: FakeTransport
) -> None:
    existing(fake, ("id", "Int64"), ("note", "Nullable(String)"))
    client.ingest("t", [{"id": 1, "note": "x"}, {"id": 2}])
    assert fake.of("insert")[0].rows == [(1, "x"), (2, None)]


def test_unsupported_type_passes_through_with_info(client: Client, fake: FakeTransport) -> None:
    existing(fake, ("id", "Int64"), ("m", "Map(String, Int64)"))
    value = {"a": 1}
    report = client.ingest("t", [{"id": 1, "m": value}])
    (ins,) = fake.of("insert")
    assert ins.rows == [(1, value)]
    assert ins.column_types == ("Int64", "Map(String, Int64)")
    (d,) = decisions_for(report, "m")
    assert d.severity is Severity.INFO and "server validates" in d.reason
    assert report.warnings == ()


def test_order_by_ignored_for_existing_table(client: Client, fake: FakeTransport) -> None:
    existing(fake, ("id", "Int64"))
    report = client.ingest("t", [{"id": 1}], order_by=["id"])
    (d,) = decisions_for(report, "order_by")
    assert d.severity is Severity.INFO and "ignored" in d.reason
    assert fake.of("command") == []


def test_empty_batch_existing_table_is_zero_row_report(client: Client, fake: FakeTransport) -> None:
    existing(fake, ("id", "Int64"), ("name", "String"))
    report = client.ingest("t", [])
    assert fake.of("insert") == [] and fake.of("command") == []
    assert report.rows_received == 0 and report.rows_written == 0 and not report.created_table
    assert report.schema == {"id": "Int64", "name": "String"}


def test_records_with_no_table_columns_raise(client: Client, fake: FakeTransport) -> None:
    existing(fake, ("id", "Int64", "DEFAULT"))
    with pytest.raises(SchemaMismatchError, match="no record has any column"):
        client.ingest("t", [{}, {}])


# ---------------------------------------------------------------- chunking / failure


def test_chunking_preserves_order(client: Client, fake: FakeTransport) -> None:
    records = [{"i": i} for i in range(5)]
    report = client.ingest("t", records, batch_size=2)
    inserts = fake.of("insert")
    assert [len(c.rows or []) for c in inserts] == [2, 2, 1]
    assert [r[0] for c in inserts for r in c.rows or []] == [0, 1, 2, 3, 4]
    assert len(fake.of("command")) == 1  # DDL once, not per chunk
    assert report.rows_written == 5


class FailingOnSecondInsert(FakeTransport):
    def insert(
        self,
        table: str,
        rows: Sequence[Sequence[Any]],
        column_names: Sequence[str],
        column_types: Sequence[str],
        settings: Mapping[str, Any] | None = None,
    ) -> None:
        if len(self.of("insert")) == 1:
            raise QueryError("Code: 241. DB::Exception: Memory limit exceeded", code=241)
        super().insert(table, rows, column_names, column_types, settings)


def test_partial_failure_raises_ingest_error_with_rows_written() -> None:
    fake = FailingOnSecondInsert()
    client = Client(ClientConfig(), transport=fake)
    with pytest.raises(IngestError) as ei:
        client.ingest("t", [{"i": i} for i in range(5)], batch_size=2)
    err = ei.value
    assert err.rows_written == 2 and err.table == "t"
    assert "2 of 5" in str(err) and "not atomic" in str(err) and "created by this call" in str(err)
    assert isinstance(err.__cause__, QueryError) and err.__cause__.code == 241


def test_unexpected_driver_exception_is_wrapped() -> None:
    class Boom(FakeTransport):
        def insert(self, *a: Any, **k: Any) -> None:
            raise RuntimeError("socket closed")

    client = Client(ClientConfig(), transport=Boom())
    with pytest.raises(IngestError) as ei:
        client.ingest("t", [{"i": 1}])
    assert ei.value.rows_written == 0 and isinstance(ei.value.__cause__, RuntimeError)


# ---------------------------------------------------------------- arguments


@pytest.mark.parametrize(
    "kwargs",
    [
        {"batch_size": 0},
        {"batch_size": -1},
        {"batch_size": True},
        {"batch_size": 1.5},
        {"on_invalid": "ignore"},
        {"extra_columns": "drop"},
        {"on_conflict": "nope"},
    ],
)
def test_bad_arguments_raise_value_error_before_io(
    client: Client, fake: FakeTransport, kwargs: Mapping[str, Any]
) -> None:
    with pytest.raises(ValueError):
        client.ingest("t", DOCS, **kwargs)
    assert fake.calls == []


@pytest.mark.parametrize("table", ["", "a b", "a.b.c", "t; DROP TABLE x", "`t`"])
def test_bad_table_name(client: Client, fake: FakeTransport, table: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        client.ingest(table, DOCS)
    assert fake.calls == []


def test_single_mapping_is_rejected_with_a_hint(client: Client) -> None:
    with pytest.raises(TypeError, match="wrap one record in a list"):
        client.ingest("t", {"a": 1})  # type: ignore[arg-type]


# ---------------------------------------------------------------- drop_table


@pytest.mark.parametrize(
    ("kwargs", "sql"),
    [
        ({}, "DROP TABLE IF EXISTS `t`"),
        ({"if_exists": True}, "DROP TABLE IF EXISTS `t`"),
        ({"if_exists": False}, "DROP TABLE `t`"),
    ],
)
def test_drop_table_sql(
    client: Client, fake: FakeTransport, kwargs: dict[str, bool], sql: str
) -> None:
    client.drop_table("t", **kwargs)
    (cmd,) = fake.of("command")
    assert cmd.sql == sql


def test_drop_table_qualified(client: Client, fake: FakeTransport) -> None:
    client.drop_table("db.t")
    assert fake.of("command")[0].sql == "DROP TABLE IF EXISTS `db`.`t`"


@pytest.mark.parametrize("name", ["", "t; DROP TABLE x", "a.b.c", "a-b"])
def test_drop_table_rejects_bad_names(client: Client, fake: FakeTransport, name: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        client.drop_table(name)
    assert fake.calls == []


# ---------------------------------------------------------------- report / logging


def test_summary_text_for_new_table_with_warnings(client: Client) -> None:
    report = client.ingest("docs", [{"a": 1, "b": 1}, {"a": 2, "b": "x"}])
    assert report.summary() == (
        "Wrote 2 of 2 rows to `docs` (table created).\n"
        "Schema: a Int64, b String\n"
        "Warnings:\n"
        f"- b: {report.warnings[0].reason}"
    )


def test_warnings_are_logged(client: Client, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="chai.ingest"):
        client.ingest("docs", [{"a": 1}, {"a": "x"}])
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and warnings[0].name == "chai.ingest"
    assert "docs" in warnings[0].getMessage() and "a" in warnings[0].getMessage()


def test_summary_rejected_rows_truncated_and_deterministic() -> None:
    errors = tuple(RowError(i, "x", f"bad {i}") for i in range(8))
    report = IngestReport("t", False, 10, 2, {"x": "Int64"}, rejected=errors)
    text = report.summary()
    assert text == (
        "Wrote 2 of 10 rows to `t`.\n"
        "Schema: x Int64\n"
        "Rejected 8 rows:\n"
        "- row 0, col x: bad 0\n"
        "- row 1, col x: bad 1\n"
        "- row 2, col x: bad 2\n"
        "- row 3, col x: bad 3\n"
        "- row 4, col x: bad 4\n"
        "... and 3 more"
    )
    assert report.summary() == text


def test_summary_row_error_without_column_and_singulars() -> None:
    report = IngestReport(
        "t", False, 1, 0, {}, rejected=(RowError(0, None, "record is not a mapping"),)
    )
    assert report.summary() == (
        "Wrote 0 of 1 row to `t`.\nRejected 1 row:\n- row 0: record is not a mapping"
    )


def test_existing_table_naive_datetime_is_a_warning_decision(
    client: Client, fake: FakeTransport
) -> None:
    """Naive values are sent as UTC (validation attaches it); that must not be silent."""
    existing(fake, ("id", "Int64"), ("seen", "DateTime('Asia/Tokyo')"), ("aware", "DateTime"))
    report = client.ingest(
        "t",
        [
            {
                "id": 1,
                "seen": datetime(2024, 1, 1, 12),
                "aware": datetime(2024, 1, 1, tzinfo=timezone.utc),
            }
        ],
    )
    (d,) = [d for d in report.warnings if d.column == "seen"]
    assert d.chosen_type == "DateTime('Asia/Tokyo')" and "UTC" in d.reason
    assert not [d for d in report.decisions if d.column == "aware"]
    (ins,) = fake.of("insert")
    assert ins.rows is not None and ins.rows[0][1].tzinfo is timezone.utc


# ---------------------------------------------------------------- 003: v1 review fixes


def test_non_text_values_into_existing_string_columns_warn(
    client: Client, fake: FakeTransport
) -> None:  # R1
    existing(
        fake,
        ("id", "Int64"),
        ("title", "String"),
        ("tags", "Array(String)"),
        ("note", "Nullable(String)"),
    )
    report = client.ingest(
        "t",
        [
            {"id": 1, "title": {"a": 1}, "tags": ["x", 2], "note": "ok"},
            {"id": 2, "title": True, "tags": [], "note": None},
        ],
    )
    (ins,) = fake.of("insert")
    assert ins.rows == [(1, '{"a": 1}', ["x", "2"], "ok"), (2, "true", [], None)]
    (title,) = decisions_for(report, "title")
    assert title.severity is Severity.WARNING and title.observed == ("bool", "dict")
    assert title.chosen_type == "String" and "stored as text" in title.reason
    (tags,) = decisions_for(report, "tags")
    assert tags.severity is Severity.WARNING and tags.observed == ("int",)
    assert decisions_for(report, "note") == []


def test_text_values_into_existing_string_columns_are_quiet(
    client: Client, fake: FakeTransport
) -> None:  # R1: no false positives
    existing(fake, ("id", "Int64"), ("title", "String"), ("raw", "String"))
    report = client.ingest("t", [{"id": 1, "title": "a", "raw": b"\x00\x01"}])
    assert report.warnings == ()


def test_missing_value_in_required_passthrough_column_is_row_error(
    client: Client, fake: FakeTransport
) -> None:  # R2
    existing(
        fake,
        ("id", "Int64"),
        ("ip", "IPv4"),
        ("big", "Nullable(Int128)"),
        ("ips", "Array(IPv4)"),
        ("m", "Map(String, Int64)"),
    )
    records = [
        {"id": 1, "ip": "1.2.3.4", "big": None, "ips": None, "m": {"a": 1}},
        {"id": 2, "big": 5},
        {"id": 3, "ip": None},
    ]
    with pytest.raises(RecordValidationError) as ei:
        client.ingest("t", records)
    assert [(e.index, e.column) for e in ei.value.errors] == [(1, "ip"), (2, "ip")]
    assert fake.of("insert") == []
    existing(  # the fake answers each system.columns query once
        fake,
        ("id", "Int64"),
        ("ip", "IPv4"),
        ("big", "Nullable(Int128)"),
        ("ips", "Array(IPv4)"),
        ("m", "Map(String, Int64)"),
    )
    report = client.ingest("t", records, on_invalid="skip")
    assert fake.of("insert")[0].rows == [(1, "1.2.3.4", None, [], {"a": 1})]
    assert report.rows_written == 1


def test_passthrough_columns_absent_from_every_record_are_omitted(
    client: Client, fake: FakeTransport
) -> None:  # R2 scope (RV5): only *some* records missing a value is an error
    existing(
        fake,
        ("id", "Int64"),
        ("ip", "IPv4"),
        ("ring", "Ring"),
        ("agg", "AggregateFunction(uniq, UInt64)"),
        ("last", "SimpleAggregateFunction(anyLast, Nullable(String))"),
    )
    report = client.ingest("t", [{"id": 1}, {"id": 2}])
    assert fake.of("insert")[0].column_names == ("id",)
    (d,) = [d for d in report.decisions if "omitted" in d.reason]
    assert d.column == "ip, ring, agg, last" and d.severity is Severity.INFO


def test_numpy_like_embedding_round_trips_through_inference_and_validation(
    client: Client, fake: FakeTransport
) -> None:  # R3
    class F32:
        def __init__(self, v: float) -> None:
            self.v = v

        def tolist(self) -> float:
            return self.v

    records = [{"id": i, "embedding": [F32(0.5), F32(0.25), F32(1.0)]} for i in range(2)]
    report = client.ingest("t", records)
    assert report.schema["embedding"] == "Array(Float32)"
    (ins,) = fake.of("insert")
    assert ins.rows == [(0, [0.5, 0.25, 1.0]), (1, [0.5, 0.25, 1.0])]


def test_null_capable_passthrough_types(client: Client, fake: FakeTransport) -> None:
    """003 review: JSON/Variant take None; Dynamic only when omitted from every record."""
    cols = (
        ("id", "Int64"),
        ("j", "JSON"),
        ("v", "Variant(String, UInt64)"),
        ("d", "Dynamic"),
    )
    existing(fake, *cols)
    report = client.ingest("t", [{"id": 1}, {"id": 2, "j": None, "v": None}, {"id": 3, "v": 5}])
    (ins,) = fake.of("insert")
    assert ins.column_names == ("id", "j", "v")  # d omitted: the server stores NULL
    # JSON: chai sends {} itself, which is what the server stores for None anyway (RV5)
    assert ins.rows == [(1, {}, None), (2, {}, None), (3, {}, 5)]
    assert report.rows_written == 3
    existing(fake, *cols)
    with pytest.raises(RecordValidationError) as ei:
        client.ingest("t", [{"id": 1, "d": "x"}, {"id": 2, "d": None}])
    assert [(e.index, e.column) for e in ei.value.errors] == [(1, "d")]
