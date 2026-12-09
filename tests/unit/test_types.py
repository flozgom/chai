"""ColumnType rendering and parse_clickhouse_type."""

from __future__ import annotations

import pytest

from chai.schema.types import ColumnType, Kind, parse_clickhouse_type


def ct(kind: Kind, **kw: object) -> ColumnType:
    return ColumnType(kind, **kw)  # type: ignore[arg-type]


def arr(elem: ColumnType) -> ColumnType:
    return ColumnType(Kind.ARRAY, element=elem)


@pytest.mark.parametrize(
    ("type_str", "expected"),
    [
        ("Int8", ct(Kind.INT8)),
        ("Int16", ct(Kind.INT16)),
        ("Int32", ct(Kind.INT32)),
        ("Int64", ct(Kind.INT64)),
        ("UInt8", ct(Kind.UINT8)),
        ("UInt16", ct(Kind.UINT16)),
        ("UInt32", ct(Kind.UINT32)),
        ("UInt64", ct(Kind.UINT64)),
        ("Float32", ct(Kind.FLOAT32)),
        ("Float64", ct(Kind.FLOAT64)),
        ("Bool", ct(Kind.BOOL)),
        ("String", ct(Kind.STRING)),
        ("FixedString(16)", ct(Kind.FIXEDSTRING, length=16)),
        ("Date", ct(Kind.DATE16)),
        ("Date32", ct(Kind.DATE)),
        ("DateTime", ct(Kind.DATETIME32)),
        ("DateTime('Europe/Madrid')", ct(Kind.DATETIME32, tz="Europe/Madrid")),
        ("DateTime64(3)", ct(Kind.DATETIME, precision=3)),
        ("DateTime64(6, 'UTC')", ct(Kind.DATETIME, precision=6, tz="UTC")),
        ("DateTime64(9,'Asia/Tokyo')", ct(Kind.DATETIME, precision=9, tz="Asia/Tokyo")),
        ("UUID", ct(Kind.UUID)),
        ("Decimal(10, 2)", ct(Kind.DECIMAL, precision=10, scale=2)),
        ("Decimal(38,0)", ct(Kind.DECIMAL, precision=38, scale=0)),
        ("Decimal32(4)", ct(Kind.DECIMAL, precision=9, scale=4)),
        ("Decimal64(4)", ct(Kind.DECIMAL, precision=18, scale=4)),
        ("Decimal128(10)", ct(Kind.DECIMAL, precision=38, scale=10)),
        ("Decimal256(10)", ct(Kind.DECIMAL, precision=76, scale=10)),
        ("Nullable(Int64)", ct(Kind.INT64, nullable=True)),
        ("Nullable(String)", ct(Kind.STRING, nullable=True)),
        ("LowCardinality(String)", ct(Kind.STRING)),
        ("LowCardinality(Nullable(String))", ct(Kind.STRING, nullable=True)),
        ("Nullable(DateTime64(3, 'UTC'))", ct(Kind.DATETIME, nullable=True, precision=3, tz="UTC")),
        ("Array(Float32)", arr(ct(Kind.FLOAT32))),
        ("Array(Nullable(Int8))", arr(ct(Kind.INT8, nullable=True))),
        ("Array(Array(String))", arr(arr(ct(Kind.STRING)))),
        ("Array(LowCardinality(String))", arr(ct(Kind.STRING))),
        ("Array(DateTime64(3, 'UTC'))", arr(ct(Kind.DATETIME, precision=3, tz="UTC"))),
        ("Array(Decimal(10, 2))", arr(ct(Kind.DECIMAL, precision=10, scale=2))),
        ("  Nullable( Int64 )  ", ct(Kind.INT64, nullable=True)),
    ],
)
def test_parse_supported(type_str: str, expected: ColumnType) -> None:
    assert parse_clickhouse_type(type_str) == expected


@pytest.mark.parametrize(
    "type_str",
    [
        "Map(String, Int64)",
        "Tuple(Int64, String)",
        "Enum8('a' = 1, 'b' = 2)",
        "Enum16('a' = 1)",
        "IPv4",
        "IPv6",
        "JSON",
        "Int128",
        "UInt256",
        "Nested(a Int64)",
        "Object('json')",
        "Array(Map(String, Int64))",
        "Array(Tuple(Int64))",
        "Nullable(Array(Int64))",
        "SimpleAggregateFunction(sum, UInt64)",
        "AggregateFunction(count)",
        "Point",
        "",
        "Nonsense",
        "Int64(3)",
        "Array(",
        "Array()",
        "Array(Int64))",
        "Nullable(Int64",
        "FixedString",
        "FixedString(0)",
        "FixedString(x)",
        "Decimal(10)",
        "Decimal(77, 2)",
        "Decimal(10, 11)",
        "Decimal32(10)",
        "DateTime64",
        "DateTime64(10)",
        "DateTime64(3, UTC)",
        "DateTime(UTC)",
        "Nullable(Int64, Int8)",
        "int64",
    ],
)
def test_parse_unsupported_returns_none(type_str: str) -> None:
    assert parse_clickhouse_type(type_str) is None


@pytest.mark.parametrize(
    ("column_type", "expected"),
    [
        (ct(Kind.INT8), "Int8"),
        (ct(Kind.UINT32), "UInt32"),
        (ct(Kind.FIXEDSTRING, length=8), "FixedString(8)"),
        (ct(Kind.DATE16), "Date"),
        (ct(Kind.DATE), "Date32"),
        (ct(Kind.DATETIME32), "DateTime"),
        (ct(Kind.DATETIME32, tz="UTC"), "DateTime('UTC')"),
        (ct(Kind.DATETIME), "DateTime64(6, 'UTC')"),
        (ct(Kind.DATETIME, precision=3), "DateTime64(3)"),
        (ct(Kind.DATETIME, precision=3, tz="Asia/Tokyo"), "DateTime64(3, 'Asia/Tokyo')"),
        (ct(Kind.DECIMAL, scale=4), "Decimal(38, 4)"),
        (ct(Kind.DECIMAL, precision=10, scale=2, nullable=True), "Nullable(Decimal(10, 2))"),
        (arr(arr(ct(Kind.INT64))), "Array(Array(Int64))"),
    ],
)
def test_rendering(column_type: ColumnType, expected: str) -> None:
    assert column_type.to_clickhouse() == expected


@pytest.mark.parametrize(
    "type_str",
    [
        "Int64",
        "Nullable(String)",
        "Array(Float32)",
        "Decimal(10, 2)",
        "FixedString(4)",
        "DateTime64(3, 'UTC')",
        "DateTime('UTC')",
        "Array(Array(Nullable(Int8)))",
    ],
)
def test_parse_then_render_roundtrip(type_str: str) -> None:
    parsed = parse_clickhouse_type(type_str)
    assert parsed is not None
    assert parsed.to_clickhouse() == type_str


def test_as_nullable_preserves_parameters() -> None:
    t = ct(Kind.DECIMAL, precision=10, scale=2).as_nullable()
    assert t.nullable and (t.precision, t.scale) == (10, 2)


def test_fixedstring_requires_length() -> None:
    with pytest.raises(ValueError):
        ColumnType(Kind.FIXEDSTRING)


@pytest.mark.parametrize(
    ("type_str", "shape"),
    [
        ("IPv4", "required"),
        ("Int128", "required"),
        ("Enum8('a' = 1, 'b' = 2)", "required"),
        ("Tuple(a Int64, b String)", "required"),
        ("Map(String, Int64)", "map"),
        ("Nullable(IPv4)", "nullable"),
        (" Nullable(Int128) ", "nullable"),
        ("LowCardinality(Nullable(FixedString(2)))", "nullable"),
        ("LowCardinality(IPv4)", "required"),
        ("Array(IPv4)", "array"),
        ("Array(Nullable(IPv4))", "array"),
        # Reviewer findings on 003 (RV1, RV5), all measured on 25.8:
        ("JSON", "map"),  # the driver stores None as {}
        ("JSON(a Int64)", "map"),
        ("Variant(String, UInt64)", "nullable"),
        ("Ring", "array"),  # geo aliases are arrays, but system.columns reports the alias
        ("LineString", "array"),
        ("Polygon", "array"),
        ("MultiLineString", "array"),
        ("MultiPolygon", "array"),
        ("Point", "required"),  # a Tuple(Float64, Float64)
        ("SimpleAggregateFunction(anyLast, Nullable(String))", "nullable"),
        ("SimpleAggregateFunction(sum, Int64)", "required"),
        ("SimpleAggregateFunction(groupArrayArray, Array(String))", "array"),
        ("AggregateFunction(uniq, UInt64)", "required"),
        # The driver stores a None in Dynamic as the *string* 'NULL'; omitting the column gives
        # a real NULL (measured on 25.8 with clickhouse-connect).
        ("Dynamic", "omit_only"),
        ("Dynamic(max_types=8)", "omit_only"),
    ],
)
def test_passthrough_shape(type_str: str, shape: str) -> None:  # 003 R2
    from chai.schema.types import passthrough_shape

    assert passthrough_shape(type_str) == shape
