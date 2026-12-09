"""validate_records: coercion, rejection, error collection."""

from __future__ import annotations

import json
import math
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from chai.schema.types import ColumnType, parse_clickhouse_type
from chai.schema.validation import validate_records

UTC = timezone.utc
NOT_OK = object()


def t(type_str: str) -> ColumnType:
    parsed = parse_clickhouse_type(type_str)
    assert parsed is not None, type_str
    return parsed


def one(type_str: str, value: Any) -> Any:
    """Validate a single value; return the coerced value or NOT_OK."""
    rows, errors = validate_records([{"c": value}], {"c": t(type_str)})
    if errors:
        assert rows == []
        return NOT_OK
    return rows[0][0]


def err(type_str: str, value: Any) -> str:
    rows, errors = validate_records([{"c": value}], {"c": t(type_str)})
    assert rows == [] and len(errors) == 1, (rows, errors)
    return errors[0].message


# ---------------------------------------------------------------- ints


@pytest.mark.parametrize(
    ("type_str", "lo", "hi"),
    [
        ("Int8", -(2**7), 2**7 - 1),
        ("Int16", -(2**15), 2**15 - 1),
        ("Int32", -(2**31), 2**31 - 1),
        ("Int64", -(2**63), 2**63 - 1),
        ("UInt8", 0, 2**8 - 1),
        ("UInt16", 0, 2**16 - 1),
        ("UInt32", 0, 2**32 - 1),
        ("UInt64", 0, 2**64 - 1),
    ],
)
def test_int_exact_ranges(type_str: str, lo: int, hi: int) -> None:
    assert one(type_str, lo) == lo
    assert one(type_str, hi) == hi
    assert one(type_str, lo - 1) is NOT_OK
    assert one(type_str, hi + 1) is NOT_OK
    assert "out of range" in err(type_str, hi + 1)


@pytest.mark.parametrize("type_str", ["Int8", "Int64", "UInt8", "UInt64"])
@pytest.mark.parametrize("bad", ["1", "abc", 1.0, 1.5, Decimal("1"), [1], b"1"])
def test_int_rejects_non_int(type_str: str, bad: Any) -> None:
    assert one(type_str, bad) is NOT_OK


def test_int_accepts_bool_as_01() -> None:
    assert one("Int64", True) == 1 and type(one("Int64", True)) is int
    assert one("UInt8", False) == 0


def test_uint_rejects_negative() -> None:
    assert "out of range" in err("UInt32", -1)


def test_int_accepts_index_objects() -> None:
    class Idx:
        def __index__(self) -> int:
            return 7

    assert one("Int64", Idx()) == 7


def test_string_for_int_hint() -> None:
    assert "never parsed" in err("Int64", "1")


# ---------------------------------------------------------------- floats


@pytest.mark.parametrize("type_str", ["Float32", "Float64"])
def test_float_accepts_int_and_float(type_str: str) -> None:
    assert one(type_str, 3) == 3.0 and type(one(type_str, 3)) is float
    assert one(type_str, 1.5) == 1.5


@pytest.mark.parametrize("type_str", ["Float32", "Float64"])
@pytest.mark.parametrize("value", [math.inf, -math.inf])
def test_float_allows_inf(type_str: str, value: float) -> None:
    assert one(type_str, value) == value


@pytest.mark.parametrize("type_str", ["Float32", "Float64"])
def test_float_allows_nan(type_str: str) -> None:
    assert math.isnan(one(type_str, math.nan))


@pytest.mark.parametrize("type_str", ["Float32", "Float64"])
@pytest.mark.parametrize("bad", [True, "1.5", Decimal("1.5"), [1.0]])
def test_float_rejects(type_str: str, bad: Any) -> None:
    assert one(type_str, bad) is NOT_OK


def test_float32_range() -> None:
    assert one("Float32", 3.4e38) == 3.4e38
    assert one("Float32", 1e39) is NOT_OK
    assert one("Float64", 1e300) == 1e300


def test_float_huge_int_rejected() -> None:
    assert one("Float64", 10**400) is NOT_OK


# ---------------------------------------------------------------- bool


def test_bool_only_bool() -> None:
    assert one("Bool", True) is True
    assert one("Bool", False) is False
    for bad in (1, 0, "true", 1.0):
        assert one("Bool", bad) is NOT_OK


# ---------------------------------------------------------------- decimal


def test_decimal_accepts_decimal_and_int() -> None:
    assert one("Decimal(10, 2)", Decimal("1.25")) == Decimal("1.25")
    assert one("Decimal(10, 2)", 5) == Decimal(5)
    assert one("Decimal(10, 2)", 0) == Decimal(0)
    assert one("Decimal(10, 2)", Decimal("1.5")) == Decimal("1.5")


def test_decimal_trailing_zeros_do_not_count_as_scale() -> None:
    assert one("Decimal(10, 1)", Decimal("1.500")) == Decimal("1.500")


def test_decimal_rejects_float_and_bool_and_str() -> None:
    assert "floats are not accepted" in err("Decimal(10, 2)", 1.5)
    for bad in (True, "1.5"):
        assert one("Decimal(10, 2)", bad) is NOT_OK


def test_decimal_rejects_excess_scale() -> None:
    assert "fractional" in err("Decimal(10, 2)", Decimal("1.234"))


@pytest.mark.parametrize(
    ("type_str", "good", "bad"),
    [
        ("Decimal(5, 2)", Decimal("999.99"), Decimal("1000.00")),
        ("Decimal(5, 2)", Decimal("-999.99"), Decimal("-1000")),
        ("Decimal(5, 0)", 99999, 100000),
        ("Decimal(5, 5)", Decimal("0.12345"), 1),
        ("Decimal32(2)", Decimal("1234567.89"), Decimal("12345678.9")),
        ("Decimal(38, 4)", Decimal("1" * 34), Decimal("1" * 35)),
    ],
)
def test_decimal_precision_overflow(type_str: str, good: Any, bad: Any) -> None:
    assert one(type_str, good) is not NOT_OK
    assert one(type_str, bad) is NOT_OK


def test_decimal_rejects_nonfinite() -> None:
    assert one("Decimal(10, 2)", Decimal("NaN")) is NOT_OK
    assert one("Decimal(10, 2)", Decimal("Infinity")) is NOT_OK


def test_decimal_zero_with_scale_equal_precision() -> None:
    assert one("Decimal(3, 3)", Decimal("0")) == Decimal("0")


# ---------------------------------------------------------------- strings


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("abc", "abc"),
        (b"abc", b"abc"),
        (True, "true"),
        (False, "false"),
        (42, "42"),
        (1.5, "1.5"),
        (Decimal("1.50"), "1.50"),
        ({"a": 1, "b": [1, 2]}, '{"a": 1, "b": [1, 2]}'),
        ({"name": "José"}, '{"name": "José"}'),
        ([1, "a"], '[1, "a"]'),
        ((1, 2), "[1, 2]"),
        (date(2024, 1, 2), "2024-01-02"),
        (datetime(2024, 1, 2, 3, 4, 5), "2024-01-02T03:04:05"),
        (datetime(2024, 1, 2, tzinfo=UTC), "2024-01-02T00:00:00+00:00"),
        (uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001"),
    ],
)
def test_string_canonical_forms(value: Any, expected: Any) -> None:
    assert one("String", value) == expected


def test_string_non_json_values_use_str() -> None:
    out = one("String", {"d": date(2024, 1, 1), "u": uuid.UUID(int=0)})
    assert json.loads(out) == {"d": "2024-01-01", "u": "00000000-0000-0000-0000-000000000000"}


def test_string_unknown_object_uses_str() -> None:
    assert one("String", {1, 2}) == "{1, 2}"


def test_string_unserializable_dict_is_row_error() -> None:
    d: dict[Any, Any] = {}
    d["self"] = d
    assert one("String", d) is NOT_OK


def test_fixedstring() -> None:
    assert one("FixedString(3)", "abc") == "abc"
    assert one("FixedString(3)", b"ab") == b"ab"
    assert one("FixedString(3)", "abcd") is NOT_OK
    assert one("FixedString(3)", "é€") is NOT_OK  # 5 bytes
    assert one("FixedString(3)", 5) is NOT_OK


# ---------------------------------------------------------------- dates


def test_date_accepts_only_date() -> None:
    assert one("Date32", date(2024, 1, 1)) == date(2024, 1, 1)
    assert one("Date", date(2024, 1, 1)) == date(2024, 1, 1)
    for bad in (datetime(2024, 1, 1), "2024-01-01", 20240101, datetime(2024, 1, 1, tzinfo=UTC)):
        assert one("Date32", bad) is NOT_OK
    assert "lost" in err("Date", datetime(2024, 1, 1, 12))


@pytest.mark.parametrize(
    ("type_str", "good", "bad"),
    [
        ("Date", date(1970, 1, 1), date(1969, 12, 31)),
        ("Date", date(2149, 6, 6), date(2149, 6, 7)),
        ("Date32", date(1900, 1, 1), date(1899, 12, 31)),
        ("Date32", date(2299, 12, 31), date(2300, 1, 1)),
    ],
)
def test_date_ranges(type_str: str, good: date, bad: date) -> None:
    assert one(type_str, good) == good
    assert one(type_str, bad) is NOT_OK


@pytest.mark.parametrize("type_str", ["DateTime", "DateTime64(3)", "DateTime64(6, 'UTC')"])
def test_datetime_coercions(type_str: str) -> None:
    aware = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert one(type_str, aware) == aware
    assert one(type_str, datetime(2024, 1, 2, 3, 4, 5)) == aware
    assert one(type_str, datetime(2024, 1, 2, 3, 4, 5)).tzinfo is UTC
    assert one(type_str, date(2024, 1, 2)) == datetime(2024, 1, 2, tzinfo=UTC)
    madrid = timezone(timedelta(hours=2))
    kept = datetime(2024, 1, 2, tzinfo=madrid)
    assert one(type_str, kept) == kept
    for bad in ("2024-01-02T03:04:05", 1700000000, 1.5):
        assert one(type_str, bad) is NOT_OK


@pytest.mark.parametrize(
    ("type_str", "good", "bad"),
    [
        ("DateTime", datetime(1970, 1, 1), datetime(1969, 12, 31, 23, 59, 59)),
        ("DateTime", datetime(2106, 2, 7, 6, 28, 15), datetime(2106, 2, 7, 6, 28, 16)),
        ("DateTime64(3)", datetime(1900, 1, 1), datetime(1899, 12, 31)),
        ("DateTime64(3)", datetime(2299, 12, 31, 23, 59, 59), datetime(2300, 1, 1)),
    ],
)
def test_datetime_ranges(type_str: str, good: datetime, bad: datetime) -> None:
    assert one(type_str, good) is not NOT_OK
    assert one(type_str, bad) is NOT_OK


# ---------------------------------------------------------------- uuid


def test_uuid_only_uuid() -> None:
    u = uuid.uuid4()
    assert one("UUID", u) == u
    assert one("UUID", str(u)) is NOT_OK
    assert one("UUID", u.bytes) is NOT_OK
    assert one("UUID", u.int) is NOT_OK


# ---------------------------------------------------------------- arrays


def test_array_accepts_list_tuple_and_tolist() -> None:
    class Arr:
        def tolist(self) -> list[int]:
            return [1, 2]

    assert one("Array(Int64)", [1, 2]) == [1, 2]
    assert one("Array(Int64)", (1, 2)) == [1, 2]
    assert one("Array(Int64)", Arr()) == [1, 2]
    assert one("Array(Int64)", []) == []


@pytest.mark.parametrize("bad", ["abc", b"abc", {"a": 1}, 5, 1.5])
def test_array_rejects_non_sequences(bad: Any) -> None:
    assert one("Array(Int64)", bad) is NOT_OK


def test_array_error_points_at_element_index() -> None:
    msg = err("Array(Int64)", [1, 2, "x", 4])
    assert msg.startswith("element [2]:")
    _, errors = validate_records([{"c": [1, "x"]}], {"c": t("Array(Int64)")})
    assert errors[0].value_repr == "'x'"


def test_array_nested_error_path() -> None:
    msg = err("Array(Array(Int8))", [[1], [2, 999]])
    assert msg.startswith("element [1]: element [1]:")


def test_array_float32_from_ints() -> None:
    out = one("Array(Float32)", [1, 2.5, 3])
    assert out == [1.0, 2.5, 3.0] and all(type(x) is float for x in out)


def test_array_float_fast_path_and_float32_range() -> None:
    vec = [0.1] * 1536
    assert one("Array(Float32)", vec) == vec
    assert "element [1]" in err("Array(Float32)", [0.1, 1e39])
    assert one("Array(Float32)", [math.nan, math.inf]) is not NOT_OK
    assert one("Array(Float64)", (0.5, 0.25)) == [0.5, 0.25]


def test_array_float_rejects_bool_element() -> None:
    assert "element [1]" in err("Array(Float32)", [0.1, True])


def test_array_nullable_elements() -> None:
    assert one("Array(Nullable(Int64))", [1, None]) == [1, None]
    assert "element [1]" in err("Array(Int64)", [1, None])


def test_array_of_arrays_none_becomes_empty() -> None:
    assert one("Array(Array(Int64))", [[1], None]) == [[1], []]


def test_array_of_strings_serializes_elements() -> None:
    assert one("Array(String)", [1, True, {"a": 1}]) == ["1", "true", '{"a": 1}']


def test_array_of_dates_and_uuids() -> None:
    u = uuid.uuid4()
    assert one("Array(UUID)", [u]) == [u]
    assert one("Array(UUID)", [str(u)]) is NOT_OK
    assert one("Array(Date32)", [date(2024, 1, 1)]) == [date(2024, 1, 1)]


# ---------------------------------------------------------------- missing / None


def test_missing_and_none_handling() -> None:
    schema = {
        "n": t("Nullable(Int64)"),
        "a": t("Array(Int64)"),
        "r": t("Int64"),
        "s": t("String"),
    }
    rows, errors = validate_records([{"r": 1, "s": "x"}], schema)
    assert errors == [] and rows == [(None, [], 1, "x")]
    rows, errors = validate_records([{"n": None, "a": None, "r": 1, "s": "x"}], schema)
    assert errors == [] and rows == [(None, [], 1, "x")]


def test_missing_required_and_null_required_are_errors() -> None:
    schema = {"r": t("Int64"), "s": t("String")}
    rows, errors = validate_records([{"s": "x"}, {"r": None, "s": "x"}], schema)
    assert rows == []
    assert [(e.index, e.column) for e in errors] == [(0, "r"), (1, "r")]
    assert "missing" in errors[0].message
    assert "null" in errors[1].message


def test_nullable_accepts_valid_values_still_validated() -> None:
    assert one("Nullable(Int8)", 5) == 5
    assert one("Nullable(Int8)", 500) is NOT_OK
    assert one("Nullable(Int8)", None) is None


# ---------------------------------------------------------------- schema handling


def test_rows_follow_schema_order_and_extra_keys_are_ignored() -> None:
    schema = {"b": t("Int64"), "a": t("String")}
    rows, errors = validate_records([{"a": "x", "b": 1, "zzz": object()}], schema)
    assert errors == [] and rows == [(1, "x")]


def test_none_schema_entry_passes_through_unvalidated() -> None:
    sentinel = object()
    schema: dict[str, ColumnType | None] = {"m": None, "i": t("Int64")}
    rows, errors = validate_records(
        [{"m": sentinel, "i": 1}, {"m": {"a": 1}, "i": 2}, {"i": 3}], schema
    )
    assert errors == []
    assert rows == [(sentinel, 1), ({"a": 1}, 2), (None, 3)]


def test_non_mapping_record_is_an_error() -> None:
    rows, errors = validate_records([{"c": 1}, "oops", [1]], {"c": t("Int64")})  # type: ignore[list-item]
    assert rows == [(1,)]
    assert [(e.index, e.column) for e in errors] == [(1, None), (2, None)]


def test_empty_inputs() -> None:
    assert validate_records([], {"c": t("Int64")}) == ([], [])
    assert validate_records([{}], {}) == ([()], [])


# ---------------------------------------------------------------- error collection


def test_collects_every_error_across_rows_and_columns() -> None:
    schema = {"i": t("Int8"), "s": t("Int64"), "d": t("Date32"), "ok": t("String")}
    records = [
        {"i": 1, "s": 1, "d": date(2024, 1, 1), "ok": "a"},  # valid
        {"i": 999, "s": "x", "d": "2024-01-01", "ok": "a"},  # 3 errors
        {"i": 1, "s": 1, "d": date(2024, 1, 1), "ok": "b"},  # valid
        {"i": None, "s": 2.5, "d": date(2024, 1, 1), "ok": "c"},  # 2 errors
    ]
    rows, errors = validate_records(records, schema)
    assert rows == [(1, 1, date(2024, 1, 1), "a"), (1, 1, date(2024, 1, 1), "b")]
    assert [(e.index, e.column) for e in errors] == [
        (1, "i"),
        (1, "s"),
        (1, "d"),
        (3, "i"),
        (3, "s"),
    ]


def test_row_error_value_repr_is_truncated() -> None:
    _, errors = validate_records([{"c": "x" * 1000}], {"c": t("Int64")})
    (e,) = errors
    assert e.value_repr is not None and len(e.value_repr) <= 80 and e.value_repr.endswith("...")
    short = validate_records([{"c": "x"}], {"c": t("Int64")})[1][0]
    assert short.value_repr == "'x'"


def test_value_repr_survives_broken_repr() -> None:
    class Bad:
        def __repr__(self) -> str:
            raise RuntimeError("boom")

    _, errors = validate_records([{"c": Bad()}], {"c": t("Int64")})
    assert errors[0].value_repr is not None


def test_converter_exceptions_are_collected_not_raised() -> None:
    class Weird:
        def tolist(self) -> list[int]:
            raise RuntimeError("nope")

    rows, errors = validate_records([{"c": Weird()}], {"c": t("Array(Int64)")})
    assert rows == [] and len(errors) == 1 and "nope" in errors[0].message


# ---------------------------------------------------------------- inferred-type round trip


def test_works_with_inferred_schema() -> None:
    from chai.schema.inference import infer_schema

    records: list[dict[str, Any]] = [
        {"id": 1, "v": 1.5, "mixed": 1, "when": date(2024, 1, 1), "emb": [0.1, 0.2], "m": {"a": 1}},
        {
            "id": 2,
            "v": 2,
            "mixed": "x",
            "when": datetime(2024, 1, 1, 1),
            "emb": [0.3, 0.4],
            "m": {},
        },
        {"id": 3, "mixed": True, "emb": None},
    ]
    inferred = infer_schema(records)
    rows, errors = validate_records(records, inferred.columns)
    assert errors == []
    assert len(rows) == 3
    pos = {name: i for i, name in enumerate(inferred.columns)}
    assert [r[pos["mixed"]] for r in rows] == ["1", "x", "true"]
    assert rows[2][pos["emb"]] == []
    assert rows[2][pos["v"]] is None


def test_inferred_decimal_round_trip() -> None:
    from chai.schema.inference import infer_schema

    records = [{"p": Decimal("1.25")}, {"p": Decimal("100.5")}, {"p": 3}]
    inferred = infer_schema(records)
    rows, errors = validate_records(records, inferred.columns)
    assert errors == []
    assert rows == [(Decimal("1.25"),), (Decimal("100.5"),), (Decimal(3),)]


# ---------------------------------------------------------------- performance


def test_performance_100k_rows() -> None:
    schema = {
        "id": t("Int64"),
        "name": t("String"),
        "score": t("Float64"),
        "ts": t("DateTime64(6, 'UTC')"),
        "tag": t("Nullable(String)"),
    }
    now = datetime(2024, 1, 1, tzinfo=UTC)
    records = [
        {"id": i, "name": f"n{i}", "score": i * 0.5, "ts": now, "tag": None if i % 2 else "t"}
        for i in range(100_000)
    ]
    start = time.perf_counter()
    rows, errors = validate_records(records, schema)
    elapsed = time.perf_counter() - start
    assert len(rows) == 100_000 and errors == []
    assert elapsed < 3.0, f"validation took {elapsed:.2f}s"


# ---------------------------------------------------------------- 003: v1 review fixes


class NpScalar:
    """Duck-typed numpy scalar (``np.float32``, ``np.int64``, ``np.bool_``): only ``.tolist()``."""

    def __init__(self, value: Any) -> None:
        self._value = value

    def tolist(self) -> Any:
        return self._value

    def __repr__(self) -> str:
        return f"NpScalar({self._value!r})"


def test_numpy_like_scalars_are_converted() -> None:  # R3
    assert one("Float32", NpScalar(0.5)) == 0.5
    assert one("Float64", NpScalar(1.5)) == 1.5
    assert one("Bool", NpScalar(True)) is True
    assert one("Int64", NpScalar(7)) == 7
    assert one("Nullable(Float64)", NpScalar(2.5)) == 2.5
    # list(ndarray): the elements are numpy scalars, not floats
    assert one("Array(Float32)", [NpScalar(0.5), NpScalar(0.25)]) == [0.5, 0.25]
    assert one("Array(Nullable(Int64))", [NpScalar(1), None]) == [1, None]
    # still strict once converted: strings are never parsed
    assert one("Int64", NpScalar("1")) is NOT_OK


@pytest.mark.parametrize(
    ("type_str", "value"),
    [
        ("String", "a\ud800b"),
        ("Nullable(String)", "\udfff"),
        ("Array(String)", ["ok", "a\ud800b"]),
        ("String", {"k": "\ud800"}),  # JSON text keeps the surrogate (ensure_ascii=False)
        ("FixedString(8)", "a\ud800"),
    ],
)
def test_lone_surrogate_is_row_error(type_str: str, value: Any) -> None:  # R5
    msg = err(type_str, value)
    assert "surrogate" in msg and "UTF-8" in msg


def test_valid_non_ascii_strings_still_pass() -> None:  # R5: no false positives
    assert one("String", "José 😀") == "José 😀"
    assert one("Array(String)", ["ü", "€"]) == ["ü", "€"]


def test_non_text_types_per_column() -> None:  # R1
    from chai.schema.validation import non_text_types

    schema: dict[str, ColumnType | None] = {
        "s": t("String"),
        "ns": t("Nullable(String)"),
        "a": t("Array(String)"),
        "aa": t("Array(Array(String))"),
        "i": t("Int64"),
        "p": None,
    }
    records = [
        {"s": "x", "ns": None, "a": ["x"], "aa": [["x"]], "i": 1, "p": 1},
        {"s": 1, "ns": True, "a": ["x", {"k": 1}], "aa": [[1.5]], "i": 2},
        {"s": b"raw", "ns": "y", "a": [], "aa": [], "extra": 5},
    ]
    assert non_text_types(records, schema) == {
        "s": ("int",),
        "ns": ("bool",),
        "a": ("dict",),
        "aa": ("float",),
    }


def test_passthrough_entry_follows_nullability() -> None:  # R2
    from chai.schema.validation import PassThrough

    schema = {
        "ip": PassThrough("required"),
        "nip": PassThrough("nullable"),
        "aip": PassThrough("array"),
        "m": PassThrough("map"),
    }
    rows, errors = validate_records(
        [{"ip": "1.2.3.4", "nip": None, "aip": None}, {"nip": "x"}, {"ip": None}], schema
    )
    assert rows == [("1.2.3.4", None, [], {})]
    assert [(e.index, e.column) for e in errors] == [(1, "ip"), (2, "ip")]
    assert "missing required value" in errors[0].message
    assert "not Nullable" in errors[1].message


def test_passthrough_omit_only_rejects_explicit_and_partial_none() -> None:  # 003 review
    from chai.schema.validation import PassThrough

    rows, errors = validate_records([{"d": "x"}, {"d": None}, {}], {"d": PassThrough("omit_only")})
    assert rows == [("x",)]
    assert [(e.index, e.column) for e in errors] == [(1, "d"), (2, "d")]
    assert all("'NULL'" in e.message for e in errors)
