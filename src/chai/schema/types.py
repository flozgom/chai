"""Internal model of the subset of ClickHouse types the SDK infers and validates.

``ColumnType`` is used in two roles:

* **Inferred** types (``infer_schema``): rendered with ``to_clickhouse()`` into DDL.
* **Existing-table** types (``parse_clickhouse_type``): used only to validate and
  coerce values. Ingest sends the server's own type string on insert, so a parsed
  type does not have to render back byte-for-byte.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Literal


class Kind(Enum):
    BOOL = "Bool"
    INT8 = "Int8"
    INT16 = "Int16"
    INT32 = "Int32"
    INT64 = "Int64"
    UINT8 = "UInt8"
    UINT16 = "UInt16"
    UINT32 = "UInt32"
    UINT64 = "UInt64"
    FLOAT32 = "Float32"
    FLOAT64 = "Float64"
    DECIMAL = "Decimal"
    STRING = "String"
    FIXEDSTRING = "FixedString"
    DATE16 = "Date"  # 16-bit Date (1970..2149)
    DATE = "Date32"  # what inference produces for ``datetime.date``
    DATETIME32 = "DateTime"  # second precision, 32-bit
    DATETIME = "DateTime64"  # what inference produces for ``datetime.datetime``
    UUID = "UUID"
    ARRAY = "Array"


INT_BOUNDS: dict[Kind, tuple[int, int]] = {
    Kind.INT8: (-(2**7), 2**7 - 1),
    Kind.INT16: (-(2**15), 2**15 - 1),
    Kind.INT32: (-(2**31), 2**31 - 1),
    Kind.INT64: (-(2**63), 2**63 - 1),
    Kind.UINT8: (0, 2**8 - 1),
    Kind.UINT16: (0, 2**16 - 1),
    Kind.UINT32: (0, 2**32 - 1),
    Kind.UINT64: (0, 2**64 - 1),
}


@dataclass(frozen=True)
class ColumnType:
    """A ClickHouse column type.

    ``scale`` / ``precision`` / ``tz`` / ``length`` are only meaningful for some kinds:

    * ``DECIMAL``: ``precision`` (default 38) and ``scale`` (default 0).
    * ``DATETIME`` (``DateTime64``): ``precision`` = fractional digits and ``tz``.
      ``precision=None`` means the inferred default ``DateTime64(6, 'UTC')``;
      an explicit precision renders exactly what is given (``tz=None`` -> no timezone).
    * ``DATETIME32`` (``DateTime``): ``tz``.
    * ``FIXEDSTRING``: ``length`` in bytes.
    """

    kind: Kind
    nullable: bool = False
    element: ColumnType | None = None  # only for ARRAY
    scale: int | None = None  # only for DECIMAL
    precision: int | None = None
    tz: str | None = None
    length: int | None = None

    def __post_init__(self) -> None:
        if (self.kind is Kind.ARRAY) != (self.element is not None):
            raise ValueError("element is required for ARRAY and forbidden otherwise")
        if self.kind is Kind.ARRAY and self.nullable:
            # ClickHouse rejects Nullable(Array(...)); missing arrays become [].
            raise ValueError("Array columns cannot be Nullable in ClickHouse")
        if self.kind is Kind.FIXEDSTRING and not self.length:
            raise ValueError("length is required for FIXEDSTRING")

    def to_clickhouse(self) -> str:
        kind = self.kind
        if kind is Kind.ARRAY:
            assert self.element is not None
            inner = f"Array({self.element.to_clickhouse()})"
        elif kind is Kind.DATETIME:
            if self.precision is None:
                inner = "DateTime64(6, 'UTC')"
            elif self.tz:
                inner = f"DateTime64({self.precision}, '{self.tz}')"
            else:
                inner = f"DateTime64({self.precision})"
        elif kind is Kind.DATETIME32:
            inner = f"DateTime('{self.tz}')" if self.tz else "DateTime"
        elif kind is Kind.DECIMAL:
            inner = f"Decimal({self.precision or 38}, {self.scale or 0})"
        elif kind is Kind.FIXEDSTRING:
            inner = f"FixedString({self.length})"
        else:
            inner = kind.value
        return f"Nullable({inner})" if self.nullable else inner

    def as_nullable(self) -> ColumnType:
        if self.kind is Kind.ARRAY:
            return self
        return replace(self, nullable=True)


# --------------------------------------------------------------------------- parsing


class _Unsupported(Exception):
    """Raised internally when a type string is outside the supported subset."""


_SIMPLE: dict[str, Kind] = {
    "Bool": Kind.BOOL,
    "Boolean": Kind.BOOL,
    "Int8": Kind.INT8,
    "Int16": Kind.INT16,
    "Int32": Kind.INT32,
    "Int64": Kind.INT64,
    "UInt8": Kind.UINT8,
    "UInt16": Kind.UINT16,
    "UInt32": Kind.UINT32,
    "UInt64": Kind.UINT64,
    "Float32": Kind.FLOAT32,
    "Float64": Kind.FLOAT64,
    "String": Kind.STRING,
    "Date": Kind.DATE16,
    "Date32": Kind.DATE,
    "UUID": Kind.UUID,
}

# DecimalN(S) -> precision of the underlying storage
_DECIMAL_PRECISION = {"Decimal32": 9, "Decimal64": 18, "Decimal128": 38, "Decimal256": 76}


def _split_args(s: str) -> list[str]:
    """Split ``a, b('x,y'), c`` on top-level commas, respecting quotes and parentheses."""
    args: list[str] = []
    depth = 0
    in_quote = False
    start = 0
    i = 0
    while i < len(s):
        c = s[i]
        if in_quote:
            if c == "\\":
                i += 1
            elif c == "'":
                in_quote = False
        elif c == "'":
            in_quote = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                raise _Unsupported
        elif c == "," and depth == 0:
            args.append(s[start:i].strip())
            start = i + 1
        i += 1
    if in_quote or depth != 0:
        raise _Unsupported
    args.append(s[start:].strip())
    return args


def _int_arg(arg: str, lo: int, hi: int) -> int:
    try:
        n = int(arg)
    except ValueError:
        raise _Unsupported from None
    if not lo <= n <= hi:
        raise _Unsupported
    return n


def _tz_arg(arg: str) -> str:
    if len(arg) >= 2 and arg[0] == "'" and arg[-1] == "'":
        return arg[1:-1]
    raise _Unsupported


def _parse(s: str) -> ColumnType:
    s = s.strip()
    paren = s.find("(")
    args: list[str] | None
    if paren == -1:
        name, args = s, None
    else:
        if not s.endswith(")"):
            raise _Unsupported
        name = s[:paren].strip()
        args = _split_args(s[paren + 1 : -1])

    if args is None:
        if name in _SIMPLE:
            return ColumnType(_SIMPLE[name])
        if name == "DateTime":
            return ColumnType(Kind.DATETIME32)
        raise _Unsupported

    if name in ("Nullable", "LowCardinality"):
        if len(args) != 1:
            raise _Unsupported
        inner = _parse(args[0])
        if name == "LowCardinality":
            return inner
        if inner.kind is Kind.ARRAY:
            raise _Unsupported  # Nullable(Array(..)) is not valid ClickHouse
        return inner.as_nullable()
    if name == "Array":
        if len(args) != 1:
            raise _Unsupported
        return ColumnType(Kind.ARRAY, element=_parse(args[0]))
    if name == "FixedString":
        if len(args) != 1:
            raise _Unsupported
        return ColumnType(Kind.FIXEDSTRING, length=_int_arg(args[0], 1, 2**31))
    if name == "DateTime":
        if len(args) != 1:
            raise _Unsupported
        return ColumnType(Kind.DATETIME32, tz=_tz_arg(args[0]))
    if name == "DateTime64":
        if not 1 <= len(args) <= 2:
            raise _Unsupported
        tz = _tz_arg(args[1]) if len(args) == 2 else None
        return ColumnType(Kind.DATETIME, precision=_int_arg(args[0], 0, 9), tz=tz)
    if name == "Decimal":
        if len(args) != 2:
            raise _Unsupported
        precision = _int_arg(args[0], 1, 76)
        return ColumnType(Kind.DECIMAL, precision=precision, scale=_int_arg(args[1], 0, precision))
    if name in _DECIMAL_PRECISION:
        if len(args) != 1:
            raise _Unsupported
        precision = _DECIMAL_PRECISION[name]
        return ColumnType(Kind.DECIMAL, precision=precision, scale=_int_arg(args[0], 0, precision))
    raise _Unsupported


def parse_clickhouse_type(type_str: str) -> ColumnType | None:
    """Parse a ClickHouse type string as reported by ``system.columns``.

    ``Nullable`` is tracked on the result and ``LowCardinality`` is unwrapped.
    Returns ``None`` for anything outside the supported subset (``Map``, ``Tuple``,
    ``Enum8``, ``IPv4``, ``JSON``, ``Int128``, ...): callers treat that as
    "unvalidated pass-through" and let the server validate.
    """
    try:
        return _parse(type_str)
    except _Unsupported:
        return None


PassThroughShape = Literal["required", "nullable", "array", "map", "omit_only"]

# Geo types are arrays, but system.columns reports the alias name. Measured on 25.8.
_GEO_ARRAYS = frozenset({"Ring", "LineString", "Polygon", "MultiLineString", "MultiPolygon"})


def passthrough_shape(type_str: str) -> PassThroughShape:
    """What a missing value means for a type chai does not validate (``parse_clickhouse_type``
    returned ``None``):

    * ``"nullable"`` -> ``None`` (``Nullable(...)``, ``Variant``, which stores NULL);
    * ``"array"`` -> ``[]`` (``Array(...)`` and the geo aliases ``Ring``, ``Polygon``, ...);
    * ``"map"`` -> ``{}`` (``Map(...)``, and ``JSON``, whose driver stores ``None`` as ``{}``);
    * ``"omit_only"`` (``Dynamic``) -> a ``RowError``, but the column may be left out of every
      record: clickhouse-connect stores a ``None`` in ``Dynamic`` as the *string* ``'NULL'``,
      while an omitted column gets a real NULL from the server;
    * ``"required"`` -> a ``RowError`` (the driver would fail the chunk or store a zero value
      such as ``0.0.0.0``).

    Only the outermost type is read; ``LowCardinality`` is unwrapped and
    ``SimpleAggregateFunction(f, T)`` follows ``T``. Only consulted for a value missing from
    *some* records: a pass-through column absent from every record is left to its table
    default (``ingest._fills_itself``).
    """
    t = type_str.strip()
    if t.startswith("LowCardinality(") and t.endswith(")"):
        t = t[len("LowCardinality(") : -1].strip()
    name = t.split("(", 1)[0].strip()
    if name == "SimpleAggregateFunction" and t.endswith(")"):
        try:
            args = _split_args(t[len(name) + 1 : -1])
        except _Unsupported:
            return "required"
        return passthrough_shape(args[1]) if len(args) == 2 else "required"
    if name in ("Nullable", "Variant"):
        return "nullable"
    if name == "Array" or name in _GEO_ARRAYS:
        return "array"
    if name in ("Map", "JSON"):
        return "map"
    if name == "Dynamic":
        return "omit_only"
    return "required"
