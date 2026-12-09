"""Query against a real ClickHouse: truncation, readonly, type coercions, errors."""

from __future__ import annotations

import json
from typing import Any

import pytest

from chai import Client, QueryError

pytestmark = pytest.mark.integration


def one(client: Client, expr: str, **kw: Any) -> Any:
    """Value of ``SELECT <expr> AS v`` (and the whole result, for metadata checks)."""
    return client.query(f"SELECT {expr} AS v", **kw)


def value(client: Client, expr: str, **kw: Any) -> Any:
    return one(client, expr, **kw).rows[0]["v"]


# -- truncation ---------------------------------------------------------------------------


def test_max_rows_truncates_a_50k_result(live_client: Client) -> None:
    res = live_client.query("SELECT number FROM numbers(50000)", max_rows=100)
    assert res.truncated and res.truncation_reason == "max_rows"
    assert res.row_count == len(res.rows) == 100
    assert [r["number"] for r in res.rows] == list(range(100))
    assert res.to_llm_context().splitlines()[0].startswith("100 rows (truncated: max_rows")


def test_result_that_fits_is_not_truncated(live_client: Client) -> None:
    res = live_client.query("SELECT number FROM numbers(100)", max_rows=100)
    assert not res.truncated and res.truncation_reason is None and res.row_count == 100


def test_server_side_break_returns_whole_blocks_not_exactly_n_plus_1(
    live_client: Client,
) -> None:
    """Measured contract of ``result_overflow_mode='break'`` (README, "block granularity").

    ``max_result_rows`` is only checked between blocks, so the server may send far more than
    ``max_rows + 1`` rows. It still stops at a block boundary instead of streaming everything.
    """
    settings = {"max_result_rows": 101, "result_overflow_mode": "break", "readonly": 2}
    transport = live_client._transport
    small = len(transport.query("SELECT number FROM numbers(50000)", None, settings).rows)
    big = len(transport.query("SELECT number FROM numbers(1000000)", None, settings).rows)
    # numbers(50000) fits in one block (default max_block_size 65409): everything is sent.
    assert small == 50_000
    # A bigger source is cut after the first block: more than asked for, far fewer than exist.
    assert 101 < big < 1_000_000
    assert big == 65_409
    # ...which is why the SDK slices client-side and still reports exactly max_rows.
    res = live_client.query("SELECT number FROM numbers(1000000)", max_rows=100)
    assert res.row_count == 100 and res.truncated


def test_sdk_bounds_rows_on_the_wire_via_block_size(live_client: Client) -> None:
    """The SDK also caps ``max_block_size`` (floor 8192), so a 50k-row result is not shipped
    whole just because it fits in one default block."""
    from chai.query import run_query

    received: list[int] = []
    real = live_client._transport

    class Spy:
        def query(self, sql, params=None, settings=None):  # type: ignore[no-untyped-def]
            raw = real.query(sql, params, settings)
            received.append(len(raw.rows))
            return raw

    res = run_query(Spy(), "SELECT number FROM numbers(50000)", max_rows=100)  # type: ignore[arg-type]
    assert res.row_count == 100 and res.truncated
    assert received == [8192]  # one capped block, not 50,000 rows


def test_max_tokens_truncates(live_client: Client) -> None:
    res = live_client.query(
        "SELECT number, repeat('x', 100) AS pad FROM numbers(1000)", max_rows=1000, max_tokens=500
    )
    assert res.truncated and res.truncation_reason == "max_tokens"
    assert 0 < res.row_count < 1000


def test_max_tokens_smaller_than_one_row(live_client: Client) -> None:
    res = live_client.query("SELECT repeat('x', 400) AS pad", max_tokens=5)
    assert res.rows == [] and res.truncated and res.truncation_reason == "max_tokens"
    assert any("too small" in n for n in res.notes)


# -- readonly -----------------------------------------------------------------------------


def test_readonly_blocks_ddl_and_writes_and_readonly_false_permits_them(
    live_client: Client, tbl: str
) -> None:
    live_client.query(f"CREATE TABLE {tbl} (a Int32) ENGINE = Memory", readonly=False)
    try:
        for sql in (
            f"INSERT INTO {tbl} VALUES (1)",
            f"ALTER TABLE {tbl} ADD COLUMN b Int8",
            f"TRUNCATE TABLE {tbl}",
            f"DROP TABLE {tbl}",
            "CREATE TABLE should_not_exist (a Int8) ENGINE = Memory",
        ):
            with pytest.raises(QueryError) as info:
                live_client.query(sql)
            assert info.value.code == 164  # READONLY
            assert "readonly" in str(info.value).lower()
        assert live_client.query(f"SELECT count() AS c FROM {tbl}").rows == [{"c": 0}]
        live_client.query(f"INSERT INTO {tbl} VALUES (1)", readonly=False)
        assert live_client.query(f"SELECT count() AS c FROM {tbl}").rows == [{"c": 1}]
    finally:
        live_client.query(f"DROP TABLE IF EXISTS {tbl}", readonly=False)
    assert live_client.query(
        "SELECT count() AS c FROM system.tables WHERE name = 'should_not_exist'"
    ).rows == [{"c": 0}]


def test_readonly_cannot_be_overridden_from_sql(live_client: Client) -> None:
    with pytest.raises(QueryError) as info:
        live_client.query("SELECT 1 SETTINGS readonly = 0")
    assert info.value.code is not None


# -- type coercions on real values --------------------------------------------------------


def test_decimal_is_a_string_and_keeps_scale(live_client: Client) -> None:
    res = one(live_client, "toDecimal64(1.5, 2)")
    assert res.rows == [{"v": "1.50"}] and res.columns[0].json_type == "string"
    assert res.columns[0].clickhouse_type == "Decimal(18, 2)"


def test_uint64_max_is_stringified_per_column(live_client: Client) -> None:
    res = live_client.query("SELECT arrayJoin([toUInt64(1), toUInt64(18446744073709551615)]) AS v")
    assert [r["v"] for r in res.rows] == ["1", "18446744073709551615"]  # whole column, not mixed
    assert res.columns[0].json_type == "string"
    assert any("2^53" in n for n in res.notes)


def test_small_uint64_stays_an_int(live_client: Client) -> None:
    res = one(live_client, "toUInt64(42)")
    assert res.rows == [{"v": 42}] and res.columns[0].json_type == "integer"


@pytest.mark.parametrize("expr", ["toInt128(1)", "toUInt256(1)"])
def test_wide_ints_are_always_strings(live_client: Client, expr: str) -> None:
    assert value(live_client, expr) == "1"


@pytest.mark.parametrize("expr", ["nan", "inf", "-inf"])
def test_non_finite_floats_become_null_with_a_note(live_client: Client, expr: str) -> None:
    res = one(live_client, expr)
    assert res.rows == [{"v": None}]
    assert any("not valid JSON" in n for n in res.notes)
    json.dumps(res.rows, allow_nan=False)  # strict JSON must work


def test_float32_is_not_noisy(live_client: Client) -> None:
    assert value(live_client, "toFloat32(0.1)") == 0.1


def test_datetime64_utc_has_an_offset(live_client: Client) -> None:
    res = one(live_client, "toDateTime64('2024-01-02 03:04:05.123', 3, 'UTC')")
    assert res.rows == [{"v": "2024-01-02T03:04:05.123000+00:00"}]
    assert res.notes == ()


def test_now64_utc_is_iso_with_offset(live_client: Client) -> None:
    assert value(live_client, "now64(3, 'UTC')").endswith("+00:00")


def test_datetime_in_another_timezone_keeps_its_offset(live_client: Client) -> None:
    got = value(live_client, "toDateTime('2024-01-01 00:00:00', 'Europe/Madrid')")
    assert got == "2024-01-01T00:00:00+01:00"


def test_datetime_without_timezone_is_naive_with_a_note(live_client: Client) -> None:
    res = one(live_client, "toDateTime('2024-01-01 00:00:00')")
    assert res.rows == [{"v": "2024-01-01T00:00:00"}]
    assert any("timezone-naive" in n for n in res.notes)


def test_dates(live_client: Client) -> None:
    res = live_client.query("SELECT toDate('2024-02-03') AS d, toDate32('1950-01-02') AS d32")
    assert res.rows == [{"d": "2024-02-03", "d32": "1950-01-02"}]


def test_uuid_and_ips_are_strings(live_client: Client) -> None:
    res = live_client.query(
        "SELECT toUUID('61f0c404-5cb3-11e7-907b-a6006ad3dba0') AS u, toIPv4('1.2.3.4') AS a, "
        "toIPv6('::1') AS b"
    )
    assert res.rows == [{"u": "61f0c404-5cb3-11e7-907b-a6006ad3dba0", "a": "1.2.3.4", "b": "::1"}]


def test_map_tuple_array_enum_bool_nullable(live_client: Client) -> None:
    res = live_client.query(
        "SELECT map('a', 1) AS m, tuple(1, 'x') AS t, [1, 2] AS a, "
        "CAST('b' AS Enum8('a' = 1, 'b' = 2)) AS e, true AS b, "
        "CAST(NULL AS Nullable(Int8)) AS n, toLowCardinality('lc') AS lc"
    )
    assert res.rows == [
        {"m": {"a": 1}, "t": [1, "x"], "a": [1, 2], "e": "b", "b": True, "n": None, "lc": "lc"}
    ]
    json.dumps(res.rows, allow_nan=False)


def test_non_utf8_bytes_are_base64_with_a_note_not_silently_hex(live_client: Client) -> None:
    # clickhouse-connect alone would return the *string* 'ff00fe' here, indistinguishable from text.
    res = one(live_client, "unhex('ff00fe')")
    assert res.rows == [{"v": "/wD+"}]
    assert any("base64" in n for n in res.notes)
    # Valid text that merely looks like hex is untouched.
    assert value(live_client, "'ff00fe'") == "ff00fe"


def test_utf8_text_survives_the_bytes_round_trip_in_nested_types(live_client: Client) -> None:
    res = live_client.query(
        "SELECT 'h\u00e9llo \u4e16\u754c' AS s, ['a', 'b\u00e9'] AS arr, map('k\u00e9', 'v') AS m, "
        "tuple('t', 1) AS t, CAST(NULL AS Nullable(String)) AS n, toLowCardinality('lc') AS lc, "
        "[unhex('ff'), 'ok'] AS mixed"
    )
    row = res.rows[0]
    assert row["s"] == "h\u00e9llo \u4e16\u754c"
    assert row["arr"] == ["a", "b\u00e9"] and row["m"] == {"k\u00e9": "v"}
    assert row["t"] == ["t", 1] and row["n"] is None and row["lc"] == "lc"
    assert row["mixed"] == ["/w==", "ok"]


def test_long_float_vector_is_elided_unless_full(live_client: Client) -> None:
    expr = "arrayMap(x -> toFloat32(x) / 8, range(64))"
    res = one(live_client, expr)
    assert res.rows == [{"v": "<vector dim=64>"}] and res.columns[0].json_type == "string"
    assert any("vector" in n for n in res.notes)
    full = one(live_client, expr, vector_mode="full").rows[0]["v"]
    assert len(full) == 64 and full[1] == 0.125


def test_short_vector_and_long_int_array_are_left_alone(live_client: Client) -> None:
    res = live_client.query(
        "SELECT arrayMap(x -> toFloat32(x), range(32)) AS short, range(64) AS ints"
    )
    assert len(res.rows[0]["short"]) == 32 and len(res.rows[0]["ints"]) == 64


def test_long_string_is_cut(live_client: Client) -> None:
    res = live_client.query("SELECT repeat('x', 5000) AS s", max_cell_chars=100)
    cell = res.rows[0]["s"]
    assert cell == "x" * 100 + "…[+4900 chars]"
    assert any("cut" in n for n in res.notes)
    uncut = live_client.query("SELECT repeat('x', 5000) AS s", max_cell_chars=None)
    assert len(uncut.rows[0]["s"]) == 5000


def test_params_are_bound_server_side(live_client: Client) -> None:
    res = live_client.query(
        "SELECT {x:Int64} + 1 AS y, {s:String} AS s, {a:Array(Int32)} AS a",
        {"x": 41, "s": "it's; DROP TABLE x --", "a": [1, 2, 3]},
    )
    assert res.rows == [{"y": 42, "s": "it's; DROP TABLE x --", "a": [1, 2, 3]}]


def test_trailing_semicolon_is_accepted(live_client: Client) -> None:
    assert live_client.query("SELECT 1 AS one;  \n").rows == [{"one": 1}]


def test_duplicate_column_names_are_renamed(live_client: Client) -> None:
    res = live_client.query("SELECT 1, 1")
    assert res.rows == [{"1": 1, "1_2": 1}] and any("renamed" in n for n in res.notes)


def test_stats_are_populated(live_client: Client) -> None:
    res = live_client.query("SELECT number FROM numbers(1000)")
    assert res.stats["read_rows"] == 1000 and res.stats["elapsed_ms"] >= 0


def test_empty_result(live_client: Client) -> None:
    res = live_client.query("SELECT number FROM numbers(10) WHERE number > 100")
    assert res.rows == [] and res.row_count == 0 and not res.truncated
    # The driver returns no column names for an empty result; the SDK asks the server instead.
    assert [(c.name, c.clickhouse_type) for c in res.columns] == [("number", "UInt64")]
    assert "0 rows \u00b7 columns: number UInt64" in res.to_llm_context()
    assert "no rows" in res.to_markdown()


def test_empty_result_of_a_non_describable_statement_is_still_fine(live_client: Client) -> None:
    res = live_client.query("SHOW TABLES FROM system LIKE 'zzz_nope'")
    assert res.rows == [] and not res.truncated


def test_ddl_with_readonly_false_returns_an_empty_result(live_client: Client, tbl: str) -> None:
    res = live_client.query(f"CREATE TABLE {tbl} (a Int8) ENGINE = Memory", readonly=False)
    assert res.rows == [] and res.row_count == 0


# -- errors and renderers -----------------------------------------------------------------


def test_syntax_error_is_concise_and_keeps_the_code(live_client: Client) -> None:
    with pytest.raises(QueryError) as info:
        live_client.query("SELEC 1")
    err = info.value
    assert err.code == 62 and err.sql == "SELEC 1"
    msg = str(err)
    assert msg.startswith("Code: 62. DB::Exception: Syntax error")
    assert msg.endswith("(SYNTAX_ERROR)")
    assert len(msg) < 300
    for noise in ("Stack trace", "(version", "for url", "FORMAT Native", "Received ClickHouse"):
        assert noise not in msg
    assert err.__cause__ is not None


def test_unknown_table_and_unknown_param_errors(live_client: Client) -> None:
    with pytest.raises(QueryError) as t:
        live_client.query("SELECT * FROM definitely_missing_table")
    assert t.value.code == 60 and "definitely_missing_table" in str(t.value)
    with pytest.raises(QueryError) as p:
        live_client.query("SELECT {x:Int64}")
    assert p.value.code == 456


def test_bad_arguments_fail_before_any_io(live_client: Client) -> None:
    with pytest.raises(ValueError):
        live_client.query("SELECT 1", max_rows=0)
    with pytest.raises(ValueError):
        live_client.query("  ;  ")


def test_renderers_on_real_data(live_client: Client) -> None:
    res = live_client.query(
        "SELECT number AS n, toString(number) || '|x' AS s, nan AS f FROM numbers(3)",
        max_rows=2,
    )
    text = res.to_llm_context()
    lines = text.splitlines()
    assert lines[0] == (
        "2 rows (truncated: max_rows — more rows exist) · columns: n UInt64, s String, f Float64"
    )
    assert "- f: NaN is not valid JSON and was returned as null" in lines
    assert "| 0 | 0\\|x | null |" in text  # '|' escaped, null explicit
    payload = json.loads(res.to_json())
    assert payload["truncated"] is True and payload["row_count"] == 2
    assert res.to_records() == res.rows
