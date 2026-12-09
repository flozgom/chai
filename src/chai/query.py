"""Query execution with an LLM/pipeline-safe output contract (docs/specs/query.md).

``coerce_result`` is pure (``RawResult`` -> ``QueryResult``) and holds every coercion and
truncation rule; ``run_query`` only validates arguments, sets the server-side limits and calls
the transport. Type decisions are driven by the ClickHouse type string of each column, with the
Python type of the value as the fallback for types we do not parse (Variant, Dynamic, JSON, ...).
"""

from __future__ import annotations

import base64
import datetime as dt
import enum
import functools
import ipaddress
import json
import logging
import math
import operator
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from chai.errors import QueryError
from chai.models import ColumnMeta, JSONValue, QueryResult
from chai.transport import RawResult, Transport

logger = logging.getLogger("chai.query")

VectorMode = Literal["elide", "full"]
TokenCounter = Callable[[str], int]

DEFAULT_MAX_ROWS = 500
DEFAULT_MAX_CELL_CHARS = 2000
VECTOR_ELIDE_MIN_LEN = 32  # arrays strictly longer than this are vectors
MIN_BLOCK_SIZE = 8192  # floor for max_block_size (see run_query)
DEFAULT_BLOCK_SIZE = 65409  # ClickHouse's default max_block_size
JS_SAFE_INT = (
    2**53 - 1
)  # largest magnitude every IEEE-754 double (hence every JS client) keeps exact

_ALWAYS_STRING_INTS = frozenset({"Int128", "UInt128", "Int256", "UInt256"})
_BIG_INT_CANDIDATES = frozenset({"Int64", "UInt64"})
_VECTOR_ELEMENTS = frozenset({"Float32", "Float64", "BFloat16"})
_FLOAT_TYPES = frozenset({"Float32", "Float64", "BFloat16"})
_WRAPPERS = frozenset({"Nullable", "LowCardinality"})
_CONTAINERS = frozenset({"Nullable", "LowCardinality", "Array", "Tuple", "Map", "Nested"})


def estimate_tokens(text: str) -> int:
    """Cheap, model-agnostic heuristic (~4 chars/token). Pluggable via ``token_counter``."""
    return max(1, len(text) // 4)


# -- type parsing ------------------------------------------------------------------------


@dataclass(frozen=True)
class _Type:
    """Just enough of a ClickHouse type string: a name and the parsed inner types of the
    container types (Array/Tuple/Map/Nullable/LowCardinality). Others keep no args."""

    name: str
    args: tuple[_Type, ...] = ()
    utc: bool = False  # DateTime/DateTime64 declared with an explicit UTC timezone


def _split_top_level(s: str) -> list[str]:
    """Split on commas that are outside parentheses and quotes."""
    parts: list[str] = []
    depth = 0
    quote: str | None = None
    start = 0
    i = 0
    while i < len(s):
        ch = s[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "'`\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(s[start:i].strip())
            start = i + 1
        i += 1
    tail = s[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _strip_tuple_field_name(arg: str) -> str:
    # `Tuple(a Int64, b String)`: drop the optional "name " prefix of each element.
    if arg.startswith("`"):
        end = arg.find("`", 1)
        return arg[end + 1 :].strip() if end != -1 else arg
    head, sep, rest = arg.partition(" ")
    if sep and head.isidentifier() and "(" not in head:
        return rest.strip()
    return arg


@functools.lru_cache(maxsize=512)
def _parse_type(type_str: str) -> _Type:
    t = type_str.strip()
    name, paren, rest = t.partition("(")
    name = name.strip()
    if not paren or name not in _CONTAINERS or not rest.endswith(")"):
        utc = name in ("DateTime", "DateTime64") and any(
            f"'{z}'" in rest for z in ("UTC", "Etc/UTC")
        )
        return _Type(name, utc=utc)
    args = _split_top_level(rest[:-1])
    if name == "Tuple":
        args = [_strip_tuple_field_name(a) for a in args]
    return _Type(name, tuple(_parse_type(a) for a in args))


def _unwrap(t: _Type) -> _Type:
    while t.name in _WRAPPERS and t.args:
        t = t.args[0]
    return t


# -- per-column coercion state -----------------------------------------------------------


class _Col:
    """Mutable state while coercing one column: the column-level decisions and the notes.

    Notes are tagged with the row that caused them so that notes caused only by rows we end up
    cutting (max_rows / max_tokens) are not reported. ``row=-1`` means the column as a whole.
    """

    def __init__(self, vector_mode: VectorMode, max_cell_chars: int | None) -> None:
        self.vector_mode = vector_mode
        self.max_cell_chars = max_cell_chars
        self.stringify_int64 = False
        self.elided_vectors = False
        self.notes: list[tuple[int, str]] = []

    def note(self, row: int, text: str) -> None:
        self.notes.append((row, text))


def _has_big_int(v: Any) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return abs(v) > JS_SAFE_INT
    if isinstance(v, (list, tuple)):
        return any(_has_big_int(x) for x in v)
    if isinstance(v, dict):
        return any(_has_big_int(x) for x in v.values())
    return False


def _convert(v: Any, t: _Type, col: _Col, row: int) -> JSONValue:
    if v is None:
        return None
    n = t.name
    if n in _WRAPPERS and t.args:
        return _convert(v, t.args[0], col, row)
    if n == "Array" and isinstance(v, (list, tuple)):
        elem = t.args[0] if t.args else _Type("")
        return [_convert(x, elem, col, row) for x in v]
    if n == "Tuple" and isinstance(v, (list, tuple)):
        if len(t.args) == len(v):
            return [_convert(x, a, col, row) for x, a in zip(v, t.args, strict=True)]
        return [_convert(x, _Type(""), col, row) for x in v]
    if n == "Map" and isinstance(v, dict):
        ktype, vtype = (*t.args, _Type(""), _Type(""))[:2]
        return {_key(k, ktype, col, row): _convert(x, vtype, col, row) for k, x in v.items()}
    return _scalar(v, t, col, row)


def _key(k: Any, t: _Type, col: _Col, row: int) -> str:
    c = _convert(k, t, col, row)
    return c if isinstance(c, str) else json.dumps(c, ensure_ascii=False, default=str)


def _scalar(v: Any, t: _Type, col: _Col, row: int) -> JSONValue:
    n = t.name
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        if n in _ALWAYS_STRING_INTS:
            return str(v)
        if n in _BIG_INT_CANDIDATES and col.stringify_int64:
            return str(v)
        return v
    if isinstance(v, float):
        if not math.isfinite(v):
            col.note(row, f"{_float_name(v)} is not valid JSON and was returned as null")
            return None
        if n in _FLOAT_TYPES and n != "Float64":
            return float(f"{v:.7g}")  # strip float32->float64 widening noise (0.1 -> 0.10000000149)
        return v
    if isinstance(v, Decimal):
        return format(v, "f") if v.is_finite() else str(v)
    if isinstance(v, str):
        return v
    if isinstance(v, (bytes, bytearray, memoryview)):
        raw = bytes(v)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            col.note(row, "non-UTF-8 binary values were returned base64-encoded")
            return base64.b64encode(raw).decode("ascii")
    if isinstance(v, dt.datetime):
        stamp: dt.datetime = v
        if stamp.tzinfo is None:
            if t.utc:
                # The driver hands back naive values for UTC columns; the type says they are UTC.
                stamp = stamp.replace(tzinfo=dt.timezone.utc)
            else:
                col.note(row, "datetimes are timezone-naive (no UTC offset)")
        return stamp.isoformat()
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, enum.Enum):
        return str(v.value) if isinstance(v.value, str) else v.name
    if isinstance(v, (uuid.UUID, ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return str(v)
    if isinstance(v, dict):
        return {
            _key(k, _Type(""), col, row): _convert(x, _Type(""), col, row) for k, x in v.items()
        }
    if isinstance(v, (list, tuple)):
        return [_convert(x, _Type(""), col, row) for x in v]
    col.note(row, f"values of type {type(v).__name__} were converted with str()")
    return str(v)


def _float_name(v: float) -> str:
    return "NaN" if math.isnan(v) else ("Infinity" if v > 0 else "-Infinity")


def _is_vector_type(t: _Type) -> bool:
    if t.name != "Array" or not t.args:
        return False
    return _unwrap(t.args[0]).name in _VECTOR_ELEMENTS


def _coerce_cell(v: Any, t: _Type, vector: bool, col: _Col, row: int) -> JSONValue:
    is_long_vector = vector and isinstance(v, (list, tuple)) and len(v) > VECTOR_ELIDE_MIN_LEN
    if is_long_vector and col.vector_mode == "elide":
        col.elided_vectors = True
        col.note(
            -1,
            f"vectors longer than {VECTOR_ELIDE_MIN_LEN} elements are shown as "
            '"<vector dim=N>" (vector_mode="full" returns them)',
        )
        return f"<vector dim={len(v)}>"
    out = _convert(v, t, col, row)
    limit = col.max_cell_chars
    if limit is not None and isinstance(out, str) and len(out) > limit:
        col.note(row, f'strings longer than {limit} chars were cut and end with "…[+N chars]"')
        return f"{out[:limit]}…[+{len(out) - limit} chars]"
    return out


def _json_type_of_type(t: _Type) -> str | None:
    n = t.name
    if n == "Bool":
        return "boolean"
    if n == "Nothing":
        return "null"
    if n in _ALWAYS_STRING_INTS or n.startswith(("Decimal", "Enum")):
        return "string"
    if n.startswith(("Int", "UInt")):
        return "integer"
    if n in _FLOAT_TYPES:
        return "number"
    if n in ("Array", "Tuple", "Nested"):
        return "array"
    if n in ("Map", "JSON", "Object"):
        return "object"
    if n in (
        "String",
        "FixedString",
        "UUID",
        "IPv4",
        "IPv6",
        "Date",
        "Date32",
        "Time",
        "Time64",
    ) or n.startswith("DateTime"):
        return "string"
    return None


def _json_type_of_value(v: JSONValue) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    return "array" if isinstance(v, list) else "object"


def _column_json_type(t: _Type, col: _Col, values: list[JSONValue]) -> str:
    base = _unwrap(t)
    if base.name in _BIG_INT_CANDIDATES and col.stringify_int64:
        return "string"
    if col.elided_vectors:
        return "string"
    declared = _json_type_of_type(base)
    if declared is not None:
        return declared
    kinds = {_json_type_of_value(v) for v in values if v is not None}
    return kinds.pop() if len(kinds) == 1 else ("null" if not kinds else "string")


def _unique_names(names: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """Rows are dicts, so duplicate column names would silently overwrite each other."""
    seen: set[str] = set(names)
    used: set[str] = set()
    out: list[str] = []
    notes: list[str] = []
    for name in names:
        new = name
        if name in used:
            i = 2
            while f"{name}_{i}" in seen or f"{name}_{i}" in used:
                i += 1
            new = f"{name}_{i}"
            notes.append(f"duplicate column name {name!r} was renamed to {new!r}")
        used.add(new)
        out.append(new)
    return out, notes


def _dedupe(items: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(items))


def _stats(summary: Mapping[str, Any]) -> dict[str, Any]:
    def as_int(key: str) -> int | None:
        try:
            return int(summary[key])
        except (KeyError, TypeError, ValueError):
            return None

    stats: dict[str, Any] = {}
    for key in ("read_rows", "read_bytes"):
        value = as_int(key)
        if value is not None:
            stats[key] = value
    elapsed_ns = as_int("elapsed_ns")
    if elapsed_ns is not None:
        stats["elapsed_ms"] = round(elapsed_ns / 1_000_000, 3)
    query_id = summary.get("query_id")
    if isinstance(query_id, str) and query_id:
        stats["query_id"] = query_id  # matches system.query_log (spec: Logging, correlation)
    return stats


def coerce_result(
    raw: RawResult,
    *,
    max_rows: int,
    max_tokens: int | None = None,
    token_counter: TokenCounter = estimate_tokens,
    vector_mode: VectorMode = "elide",
    max_cell_chars: int | None = DEFAULT_MAX_CELL_CHARS,
) -> QueryResult:
    """Pure function: ``RawResult`` -> ``QueryResult``. Holds all coercion/truncation logic.

    ``raw`` may hold more than ``max_rows`` rows (the server stops at block granularity, and
    callers pass N+1 rows to detect truncation): we always slice client-side. Search reuses
    this to get JSON-safe hits: ``coerce_result(raw, max_rows=k).rows``.
    """
    ncols = len(raw.column_names)
    truncated = len(raw.rows) > max_rows
    reason: str | None = "max_rows" if truncated else None
    rows = raw.rows[:max_rows]

    names, name_notes = _unique_names(tuple(raw.column_names))
    type_strs = [*raw.column_types, *[""] * ncols][:ncols]
    types = [_parse_type(ct) for ct in type_strs]

    cols: list[_Col] = []
    converted: list[list[JSONValue]] = []
    for ci in range(ncols):
        col = _Col(vector_mode, max_cell_chars)
        t = types[ci]
        values = [r[ci] for r in rows]
        base = _unwrap(t)
        if "Int64" in type_strs[ci] and _has_big_int(values):
            col.stringify_int64 = True
            col.note(-1, "Int64/UInt64 values outside ±(2^53-1) are returned as strings")
        vector = _is_vector_type(base)
        converted.append([_coerce_cell(v, t, vector, col, i) for i, v in enumerate(values)])
        cols.append(col)

    out_rows: list[dict[str, JSONValue]] = [
        {names[ci]: converted[ci][ri] for ci in range(ncols)} for ri in range(len(rows))
    ]
    global_notes: list[str] = list(name_notes)

    if max_tokens is not None:
        used = 0
        kept = 0
        for row in out_rows:
            cost = token_counter(
                json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=str)
            )
            if used + cost > max_tokens:
                break
            used += cost
            kept += 1
        if kept < len(out_rows):
            truncated, reason = True, "max_tokens"
            if kept == 0:
                global_notes.append(
                    f"max_tokens={max_tokens} is too small to return even one row; "
                    "raise it, select fewer/narrower columns, or lower max_cell_chars"
                )
            out_rows = out_rows[:kept]

    n_out = len(out_rows)
    column_meta: list[ColumnMeta] = []
    notes: list[str] = []
    for ci in range(ncols):
        col_notes = _dedupe([msg for row, msg in cols[ci].notes if row < n_out])
        column_meta.append(
            ColumnMeta(
                name=names[ci],
                clickhouse_type=type_strs[ci],
                json_type=_column_json_type(types[ci], cols[ci], converted[ci][:n_out]),
                note="; ".join(col_notes) or None,
            )
        )
        notes.extend(f"{names[ci]}: {msg}" for msg in col_notes)
    notes.extend(global_notes)

    return QueryResult(
        columns=tuple(column_meta),
        rows=out_rows,
        row_count=n_out,
        truncated=truncated,
        truncation_reason=reason,
        notes=_dedupe(notes),
        stats=_stats(raw.summary),
    )


def run_query(
    transport: Transport,
    sql: str,
    params: Mapping[str, Any] | None = None,
    *,
    max_rows: int = DEFAULT_MAX_ROWS,
    max_tokens: int | None = None,
    token_counter: TokenCounter = estimate_tokens,
    readonly: bool = True,
    vector_mode: VectorMode = "elide",
    max_cell_chars: int | None = DEFAULT_MAX_CELL_CHARS,
) -> QueryResult:
    """Validate arguments, run ``sql`` with server-side row limits, coerce the result.

    Raises ``ValueError`` for bad arguments (before any I/O) and ``QueryError`` for ClickHouse
    errors (raised by the transport).
    """
    if not isinstance(sql, str) or not sql.strip(" \t\r\n;"):
        raise ValueError("sql must be a non-empty string")
    max_rows = _check_limit("max_rows", max_rows, optional=False)
    max_tokens = _check_limit("max_tokens", max_tokens, optional=True)
    max_cell_chars = _check_limit("max_cell_chars", max_cell_chars, optional=True)
    if vector_mode not in ("elide", "full"):
        raise ValueError(f"vector_mode must be 'elide' or 'full', got {vector_mode!r}")

    statement = sql.strip(" \t\r\n;")
    settings: dict[str, Any] = {
        # N+1: seeing one row more than asked for tells us the result was truncated.
        "max_result_rows": max_rows + 1,
        # "break" stops at the next block boundary instead of raising (so the server can
        # overshoot; coerce_result always slices client-side).
        "result_overflow_mode": "break",
        # ...and the boundary is a block, so cap the block size too; otherwise a 50k-row result
        # fits in one default block and is shipped whole. Floor of 8192: smaller blocks make
        # big aggregations measurably slower (~10x at 101 vs ~1.2x at 8192 on ClickHouse 25.8).
        "max_block_size": min(max(max_rows + 1, MIN_BLOCK_SIZE), DEFAULT_BLOCK_SIZE),
    }
    if readonly:
        # 2 = read-only but settings may still be changed (we need that for the two above).
        settings["readonly"] = 2
    raw = transport.query(statement, params, settings)
    if not raw.rows and not raw.column_names:
        raw = _with_described_columns(transport, statement, params, raw, readonly)
    result = coerce_result(
        raw,
        max_rows=max_rows,
        max_tokens=max_tokens,
        token_counter=token_counter,
        vector_mode=vector_mode,
        max_cell_chars=max_cell_chars,
    )
    if logger.isEnabledFor(logging.DEBUG):
        qid = result.stats.get("query_id")
        cut = f" (truncated: {result.truncation_reason})" if result.truncated else ""
        logger.debug(
            "query %s: %d rows returned%s",
            qid,
            result.row_count,
            cut,
            extra={"chai_op": "query", "chai_query_id": qid, "chai_rows": result.row_count},
        )
    return result


def _check_limit(name: str, value: Any, *, optional: bool) -> Any:
    """An integer >= 1 as a plain ``int`` (anything with ``__index__``, e.g. ``numpy.int64``;
    ``bool`` excluded), or ``None`` when optional. ``ValueError`` otherwise."""
    if value is None and optional:
        return None
    expected = "an int >= 1" + (" or None" if optional else "")
    if isinstance(value, bool):
        raise ValueError(f"{name} must be {expected}, got {value!r}")
    try:
        n = operator.index(value)
    except TypeError:
        raise ValueError(f"{name} must be {expected}, got {value!r}") from None
    if n < 1:
        raise ValueError(f"{name} must be {expected}, got {value!r}")
    return n


def _with_described_columns(
    transport: Transport,
    statement: str,
    params: Mapping[str, Any] | None,
    raw: RawResult,
    readonly: bool,
) -> RawResult:
    """An empty result comes back from the driver without any column names. Ask the server
    for the statement's shape (``DESCRIBE`` does not run it) so "0 rows" still says which
    columns there would have been. Statements that can't be described (DDL, ``SHOW``) just
    keep their empty result."""
    try:
        described = transport.query(
            f"DESCRIBE TABLE (\n{statement}\n)", params, {"readonly": 2} if readonly else None
        )
    except QueryError:
        return raw
    if not described.rows:
        return raw
    return RawResult(
        column_names=tuple(str(r[0]) for r in described.rows),
        column_types=tuple(str(r[1]) for r in described.rows),
        rows=[],
        summary=raw.summary,
    )
