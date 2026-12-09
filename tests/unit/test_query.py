"""Query contract: coercion, truncation, token budget, renderers, settings, validation."""

from __future__ import annotations

import base64
import datetime as dt
import ipaddress
import json
import math
import uuid
from decimal import Decimal
from typing import Any

import pytest

from chai import Client
from chai.models import ColumnMeta, QueryResult
from chai.query import coerce_result, estimate_tokens, run_query
from chai.transport import RawResult


def raw1(ctype: str, values: list[Any], name: str = "v", summary: dict[str, Any] | None = None):
    """A one-column RawResult."""
    return RawResult(
        column_names=(name,),
        column_types=(ctype,),
        rows=[(v,) for v in values],
        summary=summary or {},
    )


def coerce1(ctype: str, values: list[Any], **kw: Any) -> QueryResult:
    kw.setdefault("max_rows", 1000)
    return coerce_result(raw1(ctype, values), **kw)


def cells(res: QueryResult) -> list[Any]:
    return [r["v"] for r in res.rows]


# -- scalar coercions ------------------------------------------------------------------

UTC = dt.timezone.utc


@pytest.mark.parametrize(
    ("ctype", "value", "expected", "json_type"),
    [
        ("Int8", -5, -5, "integer"),
        ("UInt32", 4_000_000_000, 4_000_000_000, "integer"),
        ("Int64", 2**53 - 1, 2**53 - 1, "integer"),
        ("UInt64", 12, 12, "integer"),
        ("Int128", 5, "5", "string"),
        ("UInt128", 2**100, str(2**100), "string"),
        ("Int256", -(2**200), str(-(2**200)), "string"),
        ("UInt256", 0, "0", "string"),
        ("Float64", 1.5, 1.5, "number"),
        ("Float32", 0.10000000149011612, 0.1, "number"),
        ("Float32", 3.4028234663852886e38, 3.402823e38, "number"),
        ("Decimal(10, 2)", Decimal("12.50"), "12.50", "string"),
        ("Decimal(38, 0)", Decimal("1E+3"), "1000", "string"),
        ("Decimal(38, 18)", Decimal("0.123456789012345678"), "0.123456789012345678", "string"),
        ("Bool", True, True, "boolean"),
        ("String", "héllo", "héllo", "string"),
        ("FixedString(3)", b"abc", "abc", "string"),
        ("Date", dt.date(2024, 1, 2), "2024-01-02", "string"),
        ("Date32", dt.date(1900, 1, 1), "1900-01-01", "string"),
        (
            "DateTime('UTC')",
            dt.datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC),
            "2024-01-02T03:04:05+00:00",
            "string",
        ),
        (
            "DateTime64(3, 'Europe/Madrid')",
            dt.datetime(2024, 1, 2, 3, 4, 5, 123000, tzinfo=dt.timezone(dt.timedelta(hours=1))),
            "2024-01-02T03:04:05.123000+01:00",
            "string",
        ),
        (
            "UUID",
            uuid.UUID("12345678-1234-5678-1234-567812345678"),
            "12345678-1234-5678-1234-567812345678",
            "string",
        ),
        ("IPv4", ipaddress.IPv4Address("10.0.0.1"), "10.0.0.1", "string"),
        ("IPv6", ipaddress.IPv6Address("::1"), "::1", "string"),
        ("Enum8('a' = 1, 'b' = 2)", "a", "a", "string"),
        ("LowCardinality(String)", "x", "x", "string"),
        ("LowCardinality(Nullable(String))", None, None, "string"),
        ("Nullable(Int64)", None, None, "integer"),
        ("Nullable(Float64)", 2.0, 2.0, "number"),
        ("Nothing", None, None, "null"),
    ],
)
def test_scalar_coercion(ctype: str, value: Any, expected: Any, json_type: str) -> None:
    res = coerce1(ctype, [value])
    assert cells(res) == [expected]
    assert type(cells(res)[0]) is type(expected)
    assert res.columns[0].json_type == json_type
    assert res.columns[0].clickhouse_type == ctype


def test_result_is_json_serialisable_with_real_python_types() -> None:
    raw = RawResult(
        column_names=("a", "b", "c", "d", "e"),
        column_types=("Decimal(10,2)", "UUID", "DateTime", "Map(String, Int64)", "IPv4"),
        rows=[
            (
                Decimal("1.10"),
                uuid.uuid4(),
                dt.datetime(2024, 1, 1),
                {"k": 1},
                ipaddress.IPv4Address("1.2.3.4"),
            )
        ],
    )
    res = coerce_result(raw, max_rows=10)
    assert json.loads(json.dumps(res.rows)) == res.rows
    json.loads(res.to_json())


# -- Int64 whole-column stringification ----------------------------------------------------


def test_big_int64_stringifies_whole_column_never_mixed() -> None:
    res = coerce1("Int64", [1, 2**53, -5, None])
    assert cells(res) == ["1", str(2**53), "-5", None]
    meta = res.columns[0]
    assert meta.json_type == "string"
    assert meta.note is not None
    assert "Int64" in meta.note
    assert any("outside" in n for n in res.notes)


def test_big_uint64_nullable_stringifies() -> None:
    res = coerce1("Nullable(UInt64)", [2**64 - 1, 7])
    assert cells(res) == [str(2**64 - 1), "7"]
    assert res.columns[0].json_type == "string"


def test_int64_boundary_is_safe_and_negative_boundary_stringifies() -> None:
    assert cells(coerce1("Int64", [-(2**53 - 1), 2**53 - 1])) == [-(2**53 - 1), 2**53 - 1]
    assert cells(coerce1("Int64", [-(2**53)])) == [str(-(2**53))]


def test_big_int_in_one_column_does_not_affect_another() -> None:
    raw = RawResult(
        column_names=("big", "small"),
        column_types=("Int64", "Int64"),
        rows=[(2**60, 1), (3, 2)],
    )
    res = coerce_result(raw, max_rows=10)
    assert [r["big"] for r in res.rows] == [str(2**60), "3"]
    assert [r["small"] for r in res.rows] == [1, 2]
    assert [c.json_type for c in res.columns] == ["string", "integer"]


def test_big_int_only_in_cut_rows_does_not_stringify() -> None:
    res = coerce1("Int64", [1, 2, 2**60], max_rows=2)
    assert cells(res) == [1, 2]
    assert res.columns[0].json_type == "integer"


def test_big_int_inside_array_stringifies_array_elements() -> None:
    res = coerce1("Array(Int64)", [[1, 2], [2**60]])
    assert cells(res) == [["1", "2"], [str(2**60)]]


# -- floats -----------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_non_finite_floats_become_null_with_note(bad: float) -> None:
    res = coerce1("Float64", [1.0, bad, 2.0])
    assert cells(res) == [1.0, None, 2.0]
    assert any("not valid JSON" in n for n in res.notes)
    assert res.columns[0].note is not None


def test_non_finite_note_names_the_value_and_is_deduplicated() -> None:
    res = coerce1("Float64", [math.nan, math.nan, math.nan])
    assert sum("NaN" in n for n in res.notes) == 1


def test_float32_rounding_removes_widening_noise_but_float64_is_untouched() -> None:
    noisy = 0.10000000149011612
    assert cells(coerce1("Float32", [noisy])) == [0.1]
    assert cells(coerce1("Float64", [noisy])) == [noisy]


# -- bytes -----------------------------------------------------------------------------------


def test_bytes_utf8_decodable_is_plain_string() -> None:
    res = coerce1("String", [b"ok"])
    assert cells(res) == ["ok"]
    assert res.notes == ()


def test_bytes_not_utf8_is_base64_with_note() -> None:
    payload = b"\xff\xfe\x00\x01"
    res = coerce1("String", [payload])
    assert cells(res) == [base64.b64encode(payload).decode()]
    assert any("base64" in n for n in res.notes)


# -- datetimes -------------------------------------------------------------------------------


def test_naive_datetime_has_no_offset_and_a_note() -> None:
    res = coerce1("DateTime", [dt.datetime(2024, 5, 6, 7, 8, 9)])
    assert cells(res) == ["2024-05-06T07:08:09"]
    assert any("timezone-naive" in n for n in res.notes)


@pytest.mark.parametrize(
    "ctype",
    [
        "DateTime('UTC')",
        "DateTime64(3, 'UTC')",
        "Nullable(DateTime64(6, 'UTC'))",
        "DateTime('Etc/UTC')",
    ],
)
def test_naive_datetime_in_a_declared_utc_column_gets_a_utc_offset(ctype: str) -> None:
    """clickhouse-connect returns naive values for UTC columns; the type says they are UTC."""
    res = coerce1(ctype, [dt.datetime(2024, 5, 6, 7, 8, 9)])
    assert cells(res) == ["2024-05-06T07:08:09+00:00"]
    assert res.notes == ()


def test_naive_datetime_in_an_array_of_utc_datetimes_gets_a_utc_offset() -> None:
    res = coerce1("Array(DateTime('UTC'))", [[dt.datetime(2024, 5, 6)]])
    assert cells(res) == [["2024-05-06T00:00:00+00:00"]]


def test_aware_datetime_has_no_naive_note() -> None:
    res = coerce1("DateTime('UTC')", [dt.datetime(2024, 5, 6, tzinfo=UTC)])
    assert res.notes == ()


# -- nested ---------------------------------------------------------------------------------


def test_nested_map_array_tuple() -> None:
    value = {
        "tags": [Decimal("1.5"), Decimal("2")],
        "when": (dt.date(2024, 1, 1), uuid.UUID(int=1)),
    }
    res = coerce1(
        "Map(String, Tuple(Array(Decimal(10, 1)), String))",
        [{"a": ([Decimal("1.5")], "x")}],
    )
    assert cells(res) == [{"a": [["1.5"], "x"]}]
    assert res.columns[0].json_type == "object"

    res2 = coerce1(
        "Tuple(a Array(Decimal(10,1)), b Tuple(Date, UUID))", [(value["tags"], value["when"])]
    )
    assert cells(res2) == [[["1.5", "2"], ["2024-01-01", str(uuid.UUID(int=1))]]]
    assert res2.columns[0].json_type == "array"


def test_map_keys_are_strings() -> None:
    res = coerce1("Map(Int64, Array(Nullable(Float64)))", [{1: [1.0, None], 2: []}])
    assert cells(res) == [{"1": [1.0, None], "2": []}]


def test_array_of_nan_inside_is_nulled() -> None:
    res = coerce1("Array(Float64)", [[1.0, math.nan]])
    assert cells(res) == [[1.0, None]]
    assert res.columns[0].json_type == "array"


def test_nested_floats_use_element_type_for_float32() -> None:
    res = coerce1("Array(Float32)", [[0.10000000149011612]])
    assert cells(res) == [[0.1]]


def test_unknown_type_falls_back_to_value_types_and_notes_unknown_objects() -> None:
    class Weird:
        def __str__(self) -> str:
            return "weird!"

    res = coerce1("Variant(Int8, String)", [dt.date(2024, 1, 1), Weird()])
    assert cells(res) == ["2024-01-01", "weird!"]
    assert any("Weird" in n and "str()" in n for n in res.notes)
    assert res.columns[0].json_type == "string"


def test_json_type_inferred_from_values_for_unparsed_types() -> None:
    assert coerce1("Dynamic", [1, 2]).columns[0].json_type == "integer"
    assert coerce1("Dynamic", [None]).columns[0].json_type == "null"
    assert coerce1("Dynamic", [1, "a"]).columns[0].json_type == "string"


# -- vectors --------------------------------------------------------------------------------


@pytest.mark.parametrize("elem", ["Float32", "Float64", "BFloat16", "Nullable(Float32)"])
def test_vectors_elided_by_column_type(elem: str) -> None:
    vec = [0.5] * 33
    res = coerce1(f"Array({elem})", [vec, vec])
    assert cells(res) == ["<vector dim=33>"] * 2
    assert res.columns[0].json_type == "string"
    assert any("<vector dim=N>" in n for n in res.notes)


def test_vector_of_exactly_32_is_kept_and_no_note() -> None:
    res = coerce1("Array(Float32)", [[0.5] * 32])
    assert cells(res) == [[0.5] * 32]
    assert res.notes == ()
    assert res.columns[0].json_type == "array"


def test_vector_full_mode_keeps_vectors_with_coerced_floats() -> None:
    vec = [0.5] * 40
    vec[3] = math.nan
    res = coerce1("Array(Float64)", [vec], vector_mode="full")
    out = cells(res)[0]
    assert len(out) == 40
    assert out[3] is None
    assert res.columns[0].json_type == "array"


def test_long_non_float_arrays_are_not_elided() -> None:
    res = coerce1("Array(Int32)", [list(range(100))])
    assert cells(res) == [list(range(100))]
    res2 = coerce1("Array(String)", [["a"] * 100])
    assert len(cells(res2)[0]) == 100


# -- cell truncation --------------------------------------------------------------------------


def test_long_string_is_cut_with_suffix_and_note() -> None:
    res = coerce1("String", ["x" * 25, "short"], max_cell_chars=10)
    assert cells(res) == ["x" * 10 + "…[+15 chars]", "short"]
    assert any("10 chars" in n for n in res.notes)


def test_default_max_cell_chars_is_2000() -> None:
    res = coerce1("String", ["y" * 2001])
    assert cells(res)[0] == "y" * 2000 + "…[+1 chars]"
    assert cells(coerce1("String", ["y" * 2000]))[0] == "y" * 2000


def test_max_cell_chars_none_disables() -> None:
    assert cells(coerce1("String", ["z" * 10_000], max_cell_chars=None)) == ["z" * 10_000]


def test_cell_truncation_note_only_if_truncated_row_is_returned() -> None:
    res = coerce1("String", ["ok", "x" * 50], max_cell_chars=10, max_rows=1)
    assert res.notes == ()


# -- row truncation -------------------------------------------------------------------------


def test_max_rows_truncation_via_n_plus_one() -> None:
    res = coerce1("Int32", [1, 2, 3, 4], max_rows=3)
    assert cells(res) == [1, 2, 3]
    assert (res.row_count, res.truncated, res.truncation_reason) == (3, True, "max_rows")


def test_exactly_max_rows_is_not_truncated() -> None:
    res = coerce1("Int32", [1, 2, 3], max_rows=3)
    assert (res.row_count, res.truncated, res.truncation_reason) == (3, False, None)


def test_block_over_delivery_is_sliced_client_side() -> None:
    # 'break' works per block: the server can send far more than max_rows+1 rows.
    res = coerce1("Int32", list(range(65_409)), max_rows=500)
    assert res.row_count == 500
    assert cells(res) == list(range(500))
    assert res.truncated
    assert res.truncation_reason == "max_rows"


def test_empty_result() -> None:
    res = coerce1("Int32", [])
    assert (res.rows, res.row_count, res.truncated) == ([], 0, False)
    assert [c.name for c in res.columns] == ["v"]


def test_result_without_columns() -> None:
    res = coerce_result(RawResult((), (), []), max_rows=5)
    assert res.columns == () and res.rows == [] and res.row_count == 0


def test_duplicate_column_names_are_renamed_with_note() -> None:
    raw = RawResult(("a", "a", "a_2"), ("Int8", "Int8", "Int8"), [(1, 2, 3)])
    res = coerce_result(raw, max_rows=5)
    assert [c.name for c in res.columns] == ["a", "a_3", "a_2"]
    assert res.rows == [{"a": 1, "a_3": 2, "a_2": 3}]
    assert any("duplicate column name 'a'" in n for n in res.notes)


# -- token budget ---------------------------------------------------------------------------


def row_cost(row: dict[str, Any]) -> int:
    return estimate_tokens(json.dumps(row, ensure_ascii=False, separators=(",", ":")))


def test_token_budget_truncates_rows() -> None:
    values = ["a" * 36] * 10  # each row is {"v":"aaaa..."} -> 45 chars -> 11 tokens
    cost = row_cost({"v": values[0]})
    res = coerce1("String", values, max_tokens=cost * 3 + 1)
    assert res.row_count == 3
    assert res.truncated and res.truncation_reason == "max_tokens"


def test_token_budget_exactly_fitting_is_not_truncated() -> None:
    values = ["a" * 36] * 4
    cost = row_cost({"v": values[0]})
    res = coerce1("String", values, max_tokens=cost * 4)
    assert res.row_count == 4
    assert not res.truncated


def test_token_budget_first_row_too_big_returns_zero_rows_with_note() -> None:
    res = coerce1("String", ["a" * 400], max_tokens=5)
    assert res.rows == [] and res.row_count == 0
    assert res.truncated and res.truncation_reason == "max_tokens"
    assert any("too small" in n and "one row" in n for n in res.notes)
    assert [c.name for c in res.columns] == ["v"]


def test_token_budget_overrides_max_rows_reason_and_uses_custom_counter() -> None:
    seen: list[str] = []

    def counter(text: str) -> int:
        seen.append(text)
        return 10

    res = coerce1("Int32", [1, 2, 3, 4, 5], max_rows=4, max_tokens=25, token_counter=counter)
    assert res.row_count == 2
    assert res.truncation_reason == "max_tokens"
    assert seen[0] == '{"v":1}'  # compact, deterministic serialisation of the row


def test_token_budget_none_means_unlimited() -> None:
    assert coerce1("String", ["a" * 5000] * 3, max_cell_chars=None).row_count == 3


def test_notes_from_rows_cut_by_token_budget_are_dropped() -> None:
    res = coerce1("Float64", [1.0, math.nan], max_tokens=estimate_tokens('{"v":1.0}'))
    assert res.row_count == 1
    assert res.notes == ()


# -- notes determinism -----------------------------------------------------------------------


def test_notes_are_deduplicated_and_deterministic() -> None:
    raw = RawResult(
        column_names=("f", "t", "v"),
        column_types=("Float64", "DateTime", "Array(Float32)"),
        rows=[
            (math.nan, dt.datetime(2024, 1, 1), [0.0] * 40),
            (math.inf, dt.datetime(2024, 1, 2), [0.0] * 41),
        ],
    )
    first = coerce_result(raw, max_rows=10)
    second = coerce_result(raw, max_rows=10)
    assert first.notes == second.notes
    assert len(first.notes) == len(set(first.notes))
    # column order, then first-occurrence order within a column
    assert [n.split(":")[0] for n in first.notes] == ["f", "f", "t", "v"]
    assert first.to_json() == second.to_json()


# -- stats ------------------------------------------------------------------------------------


def test_stats_from_summary() -> None:
    raw = raw1(
        "Int8",
        [1],
        summary={"read_rows": "100", "read_bytes": "2048", "elapsed_ns": "1500000", "x": "y"},
    )
    assert coerce_result(raw, max_rows=5).stats == {
        "read_rows": 100,
        "read_bytes": 2048,
        "elapsed_ms": 1.5,
    }


def test_stats_missing_or_garbage_summary() -> None:
    assert coerce_result(raw1("Int8", [1]), max_rows=5).stats == {}
    raw = raw1("Int8", [1], summary={"read_rows": "n/a", "read_bytes": 7})
    assert coerce_result(raw, max_rows=5).stats == {"read_bytes": 7}


# -- renderers --------------------------------------------------------------------------------


def make_result(**kw: Any) -> QueryResult:
    base: dict[str, Any] = {
        "columns": (
            ColumnMeta("id", "Int64", "integer"),
            ColumnMeta("title", "String", "string"),
        ),
        "rows": [{"id": 1, "title": "a"}, {"id": 2, "title": "b"}],
        "row_count": 2,
    }
    base.update(kw)
    return QueryResult(**base)


def test_to_records_returns_rows() -> None:
    res = make_result()
    assert res.to_records() == [{"id": 1, "title": "a"}, {"id": 2, "title": "b"}]


def test_to_json_is_deterministic_and_complete() -> None:
    res = make_result(
        truncated=True,
        truncation_reason="max_rows",
        notes=("n1",),
        rows=[{"id": 1, "title": "héllo ✓"}],
        row_count=1,
    )
    out = res.to_json()
    assert out == res.to_json()
    assert "héllo ✓" in out  # ensure_ascii=False
    data = json.loads(out)
    assert data == {
        "columns": [
            {"name": "id", "type": "Int64", "json_type": "integer"},
            {"name": "title", "type": "String", "json_type": "string"},
        ],
        "rows": [{"id": 1, "title": "héllo ✓"}],
        "row_count": 1,
        "truncated": True,
        "truncation_reason": "max_rows",
        "notes": ["n1"],
    }


def test_to_json_includes_column_note() -> None:
    res = make_result(columns=(ColumnMeta("id", "Int64", "string", "big"),), rows=[], row_count=0)
    assert json.loads(res.to_json())["columns"][0]["note"] == "big"


def test_to_markdown_basic() -> None:
    assert make_result().to_markdown() == "\n".join(
        ["| id | title |", "| --- | --- |", "| 1 | a |", "| 2 | b |"]
    )


def test_to_markdown_escapes_pipes_and_newlines_and_renders_json_cells() -> None:
    res = make_result(
        columns=(
            ColumnMeta("a|b", "String", "string"),
            ColumnMeta("c", "String", "string"),
            ColumnMeta("d", "Array(Int8)", "array"),
            ColumnMeta("e", "Map(String, String)", "object"),
            ColumnMeta("f", "Nullable(Bool)", "boolean"),
        ),
        rows=[
            {"a|b": "x|y\nz\r\nw", "c": None, "d": [1, 2], "e": {"k": "v|"}, "f": True},
            {"a|b": "", "c": "ü", "d": [], "e": {}, "f": None},
        ],
        row_count=2,
    )
    lines = res.to_markdown().split("\n")
    assert lines[0] == "| a\\|b | c | d | e | f |"
    assert lines[2] == '| x\\|y\\nz\\nw | null | [1,2] | {"k":"v\\|"} | true |'
    assert lines[3] == "|  | ü | [] | {} | null |"
    assert len(lines) == 4  # no cell broke the table into extra lines


def test_to_markdown_empty() -> None:
    md = make_result(rows=[], row_count=0).to_markdown()
    assert md == "| id | title |\n| --- | --- |\n\n_(no rows)_"
    assert make_result(columns=(), rows=[], row_count=0).to_markdown() == "_(no rows)_"


def test_to_llm_context_plain() -> None:
    ctx = make_result().to_llm_context()
    lines = ctx.split("\n")
    assert lines[0] == "2 rows · columns: id Int64, title String"
    assert lines[1] == ""
    assert lines[2:] == make_result().to_markdown().split("\n")


def test_to_llm_context_singular_row() -> None:
    res = make_result(rows=[{"id": 1, "title": "a"}], row_count=1)
    assert res.to_llm_context().startswith("1 row · columns:")


@pytest.mark.parametrize("reason", ["max_rows", "max_tokens"])
def test_to_llm_context_truncated_and_notes(reason: str) -> None:
    res = make_result(
        truncated=True, truncation_reason=reason, notes=("title: cut", "id: big ints are strings")
    )
    lines = res.to_llm_context().split("\n")
    assert lines[0] == (
        f"2 rows (truncated: {reason} — more rows exist) · columns: id Int64, title String"
    )
    assert lines[1:3] == ["- title: cut", "- id: big ints are strings"]
    assert lines[3] == ""
    assert lines[4] == "| id | title |"


def test_to_llm_context_zero_rows() -> None:
    ctx = make_result(rows=[], row_count=0).to_llm_context()
    assert ctx.startswith("0 rows · columns: id Int64, title String\n\n| id | title |")
    assert ctx.endswith("_(no rows)_")


def test_llm_context_end_to_end_from_coercion() -> None:
    raw = RawResult(
        ("id", "emb"),
        ("Int64", "Array(Float32)"),
        [(i, [0.1] * 64) for i in range(3)],
    )
    ctx = coerce_result(raw, max_rows=2).to_llm_context()
    assert "2 rows (truncated: max_rows" in ctx
    assert "<vector dim=64>" in ctx
    assert "- emb: vectors longer than 32" in ctx


# -- run_query: settings, params, validation ---------------------------------------------------


def test_run_query_sends_readonly_and_row_limit_settings(fake, client) -> None:  # type: ignore[no-untyped-def]
    fake.respond("SELECT", raw1("Int8", [1]))
    res = client.query("SELECT 1", max_rows=7)
    assert res.rows == [{"v": 1}]
    (call,) = fake.of("query")
    assert call.sql == "SELECT 1"
    assert call.settings == {
        "max_result_rows": 8,
        "result_overflow_mode": "break",
        "max_block_size": 8192,
        "readonly": 2,
    }


@pytest.mark.parametrize(
    ("max_rows", "block"), [(1, 8192), (500, 8192), (20_000, 20_001), (100_000, 65409)]
)
def test_run_query_caps_block_size_between_floor_and_default(  # type: ignore[no-untyped-def]
    fake, client, max_rows: int, block: int
) -> None:
    client.query("SELECT 1", max_rows=max_rows)
    assert fake.of("query")[0].settings["max_block_size"] == block


def test_run_query_default_max_rows_is_500(fake, client) -> None:  # type: ignore[no-untyped-def]
    client.query("SELECT 1")
    assert fake.of("query")[0].settings["max_result_rows"] == 501


def test_run_query_readonly_false_omits_readonly_setting(fake, client) -> None:  # type: ignore[no-untyped-def]
    client.query("SELECT 1", readonly=False)
    settings = fake.of("query")[0].settings
    assert "readonly" not in settings
    assert settings["max_result_rows"] == 501


def test_run_query_passes_params_through(fake, client) -> None:  # type: ignore[no-untyped-def]
    params = {"id": 5, "name": "o'brien; DROP TABLE x"}
    client.query("SELECT {id:Int64}, {name:String}", params)
    call = fake.of("query")[0]
    assert call.params == params
    assert call.sql == "SELECT {id:Int64}, {name:String}"  # values never interpolated


def test_run_query_none_params(fake, client) -> None:  # type: ignore[no-untyped-def]
    client.query("SELECT 1")
    assert not fake.of("query")[0].params


@pytest.mark.parametrize(
    ("sql", "sent"),
    [
        ("SELECT 1;", "SELECT 1"),
        ("  SELECT 1 ;  \n", "SELECT 1"),
        ("SELECT 1;;\n;", "SELECT 1"),
        ("SELECT ';'", "SELECT ';'"),
    ],
)
def test_run_query_strips_trailing_semicolons_and_whitespace(fake, sql: str, sent: str) -> None:  # type: ignore[no-untyped-def]
    run_query(fake, sql)
    assert fake.of("query")[0].sql == sent


def test_run_query_slices_over_delivered_rows(fake) -> None:  # type: ignore[no-untyped-def]
    fake.respond("numbers", raw1("UInt64", list(range(10_000))))
    res = run_query(fake, "SELECT number FROM numbers(100000)", max_rows=100)
    assert res.row_count == 100 and res.truncated and res.truncation_reason == "max_rows"


def test_run_query_applies_all_options(fake) -> None:  # type: ignore[no-untyped-def]
    fake.respond("SELECT", raw1("String", ["x" * 100, "y" * 100]))
    res = run_query(
        fake, "SELECT s", max_rows=10, max_cell_chars=5, max_tokens=10_000, token_counter=len
    )
    assert cells(res) == ["xxxxx…[+95 chars]", "yyyyy…[+95 chars]"]


def test_run_query_vector_mode_full(fake) -> None:  # type: ignore[no-untyped-def]
    fake.respond("SELECT", raw1("Array(Float32)", [[0.5] * 50]))
    assert len(cells(run_query(fake, "SELECT e", vector_mode="full"))[0]) == 50


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sql": ""},
        {"sql": "   \n\t"},
        {"sql": " ; ;"},
        {"sql": "SELECT 1", "max_rows": 0},
        {"sql": "SELECT 1", "max_rows": -3},
        {"sql": "SELECT 1", "max_tokens": 0},
        {"sql": "SELECT 1", "max_cell_chars": 0},
        {"sql": "SELECT 1", "vector_mode": "nope"},
        # 003 N5: wrong types are a ValueError too, never a bare TypeError or a silent pass
        {"sql": "SELECT 1", "max_rows": None},
        {"sql": "SELECT 1", "max_rows": "5"},
        {"sql": "SELECT 1", "max_rows": True},
        {"sql": "SELECT 1", "max_rows": 2.5},
        {"sql": "SELECT 1", "max_tokens": "5"},
        {"sql": "SELECT 1", "max_tokens": 1.5},
        {"sql": "SELECT 1", "max_tokens": True},
        {"sql": "SELECT 1", "max_cell_chars": "5"},
        {"sql": "SELECT 1", "max_cell_chars": True},
    ],
)
def test_run_query_argument_validation(fake, client, kwargs: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError):
        client.query(**kwargs)
    assert fake.calls == []  # rejected before any I/O


def test_numpy_like_int_limits_are_accepted(fake: Any, client: Client) -> None:  # 003 review
    class NpInt:  # np.int64: an integer via __index__, but not an int subclass
        def __init__(self, v: int) -> None:
            self.v = v

        def __index__(self) -> int:
            return self.v

    fake.respond("SELECT", raw1("Int8", [1, 2, 3]))
    res = client.query("SELECT v", max_rows=NpInt(2), max_tokens=NpInt(1000))  # type: ignore[arg-type]
    assert res.row_count == 2 and res.truncated
    assert fake.calls[0].settings["max_result_rows"] == 3


def test_client_query_is_a_thin_delegate(fake: Any, client: Client) -> None:
    fake.respond("SELECT", raw1("Int8", [1, 2, 3]))
    res = client.query("SELECT v", max_rows=2, max_tokens=1000)
    assert isinstance(res, QueryResult)
    assert res.row_count == 2 and res.truncated


# -- empty results: the driver returns no column names, so we DESCRIBE the statement ------------


def _describe(*cols: tuple[str, str]) -> RawResult:
    return RawResult(("name", "type"), ("String", "String"), list(cols))


def test_empty_result_gets_its_columns_from_describe(fake, client) -> None:  # type: ignore[no-untyped-def]
    fake.respond("DESCRIBE", _describe(("id", "UInt64"), ("name", "String")))
    res = client.query("SELECT id, name FROM t WHERE id > {x:Int64}", {"x": 5})
    assert res.rows == [] and res.row_count == 0 and not res.truncated
    assert [(c.name, c.clickhouse_type) for c in res.columns] == [
        ("id", "UInt64"),
        ("name", "String"),
    ]
    assert "0 rows · columns: id UInt64, name String" in res.to_llm_context()
    run, describe = fake.of("query")
    assert run.sql == "SELECT id, name FROM t WHERE id > {x:Int64}"
    assert describe.sql == "DESCRIBE TABLE (\nSELECT id, name FROM t WHERE id > {x:Int64}\n)"
    assert describe.params == {"x": 5}  # bound, never interpolated
    assert describe.settings == {"readonly": 2}  # still read-only


def test_describe_for_an_empty_result_respects_readonly_false(fake, client) -> None:  # type: ignore[no-untyped-def]
    fake.respond("DESCRIBE", _describe(("a", "Int8")))
    client.query("SELECT 1 AS a WHERE 0", readonly=False)
    assert fake.of("query")[1].settings is None


def test_non_empty_result_does_not_describe(fake, client) -> None:  # type: ignore[no-untyped-def]
    fake.respond("SELECT", raw1("Int8", [1]))
    client.query("SELECT 1")
    assert len(fake.of("query")) == 1


def test_describe_failure_keeps_the_empty_result() -> None:
    """DDL / SHOW can't be described; that must never turn into an error."""
    from chai import ClientConfig
    from chai.errors import QueryError
    from conftest import FakeTransport

    class Failing(FakeTransport):
        def query(self, sql, params=None, settings=None):  # type: ignore[no-untyped-def]
            if sql.startswith("DESCRIBE"):
                raise QueryError("Code: 62. Syntax error", sql=sql, code=62)
            return super().query(sql, params, settings)

    res = Client(ClientConfig(), transport=Failing()).query("SHOW TABLES", readonly=False)
    assert res.rows == [] and res.columns == ()
