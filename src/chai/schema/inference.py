"""Schema inference over a batch of records. See docs/specs/ingest.md for the lattice.

Inference is a single pass that gathers per-column statistics (``_Stats``, recursive
for lists) followed by a resolution step that maps the statistics onto one
``ColumnType`` and a de-duplicated list of ``InferenceDecision``s. Gathering
statistics rather than pairwise-merging types keeps the merge rules order independent.
"""

from __future__ import annotations

import math
from array import array
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from chai._sql import validate_identifier
from chai._values import to_builtin
from chai.errors import SchemaInferenceError
from chai.models import InferenceDecision, Severity
from chai.schema.types import INT_BOUNDS, ColumnType, Kind

OnConflict = Literal["widen", "error"]

_INT64_MIN, _INT64_MAX = INT_BOUNDS[Kind.INT64]
_UINT64_MAX = INT_BOUNDS[Kind.UINT64][1]
_FLOAT_EXACT_INT = 2**53
_DECIMAL_MAX_DIGITS = 38

_STRING = ColumnType(Kind.STRING)

# Types we classify without looking for a ``tolist()`` (numpy) conversion.
_PLAIN_TYPES = frozenset(
    {bool, int, float, str, bytes, list, tuple, dict, datetime, date, Decimal, UUID}
)


@dataclass(frozen=True)
class InferredSchema:
    columns: dict[str, ColumnType]  # insertion order = first-seen key order
    decisions: tuple[InferenceDecision, ...]

    def rendered(self) -> dict[str, str]:
        return {name: t.to_clickhouse() for name, t in self.columns.items()}


# --------------------------------------------------------------------- statistics


class _Stats:
    """What we have seen for one column (or for the elements of a list column)."""

    __slots__ = (
        "classes",
        "elem",
        "f32_inexact",
        "f32_overflow",
        "has_naive",
        "int_max",
        "int_min",
        "lmax",
        "lmin",
        "max_int_digits",
        "max_scale",
        "names",
        "nonfinite",
        "nonnull",
        "nulls",
        "present",
    )

    def __init__(self) -> None:
        self.classes: set[str] = set()
        self.names: set[str] = set()  # python type names, incl. "NoneType"
        self.nonnull = 0
        self.nulls = 0
        self.present = 0  # records containing the key (top-level only)
        self.int_min: int | None = None
        self.int_max: int | None = None
        self.max_scale = 0
        self.max_int_digits = 0
        self.nonfinite = False
        self.has_naive = False
        self.lmin = 0
        self.lmax = 0
        self.elem: _Stats | None = None
        # Lists only: would Array(Float32) change a value (round it / overflow it to inf)?
        self.f32_inexact = False
        self.f32_overflow = False

    @property
    def max_abs_int(self) -> int:
        if self.int_min is None or self.int_max is None:
            return 0
        return max(abs(self.int_min), abs(self.int_max))

    def add(self, value: Any) -> None:
        if value is None:
            self.nulls += 1
            self.names.add("NoneType")
            return
        self.names.add(type(value).__name__)
        self.nonnull += 1
        t = type(value)
        if t not in _PLAIN_TYPES:
            value = to_builtin(value)
            t = type(value)
        if t is int:
            self._add_int(value)
        elif t is str:
            self.classes.add("str")
        elif t is float:
            self.classes.add("float")
        elif t is bool:
            self.classes.add("bool")
        elif isinstance(value, int):
            self._add_int(int(value))
        elif isinstance(value, float):
            self.classes.add("float")
        elif isinstance(value, str):
            self.classes.add("str")
        elif isinstance(value, datetime):
            self.classes.add("datetime")
            if value.tzinfo is None or value.utcoffset() is None:
                self.has_naive = True
        elif isinstance(value, date):
            self.classes.add("date")
        elif isinstance(value, Decimal):
            self._add_decimal(value)
        elif isinstance(value, UUID):
            self.classes.add("uuid")
        elif isinstance(value, (bytes, bytearray)):
            self.classes.add("bytes")
        elif isinstance(value, Mapping):
            self.classes.add("dict")
        elif isinstance(value, (list, tuple)):
            self._add_list(value)
        else:
            self.classes.add("other")

    def _add_int(self, v: int) -> None:
        self.classes.add("int")
        if self.int_min is None or v < self.int_min:
            self.int_min = v
        if self.int_max is None or v > self.int_max:
            self.int_max = v

    def _add_decimal(self, v: Decimal) -> None:
        self.classes.add("decimal")
        if not v.is_finite():
            self.nonfinite = True
            return
        _, digits, exp = v.as_tuple()
        assert isinstance(exp, int)
        scale = -exp if exp < 0 else 0
        int_digits = 0 if digits == (0,) else max(len(digits) + exp, 0)
        if scale > self.max_scale:
            self.max_scale = scale
        if int_digits > self.max_int_digits:
            self.max_int_digits = int_digits

    def _add_list(self, v: Sequence[Any]) -> None:
        n = len(v)
        if "list" not in self.classes:
            self.classes.add("list")
            self.lmin = self.lmax = n
            self.elem = _Stats()
        else:
            self.lmin = min(self.lmin, n)
            self.lmax = max(self.lmax, n)
        assert self.elem is not None
        for x in v:
            self.elem.add(x)
        if not self.f32_overflow:
            self._check_float32(v)

    def _check_float32(self, v: Sequence[Any]) -> None:
        """Record whether storing ``v`` as ``Array(Float32)`` would change any value. Decides
        the embedding's severity and type (docs/specs/ingest.md, type lattice)."""
        values = list(v)
        try:
            narrowed = array("f", values).tolist()
        except TypeError:  # numpy-like elements, or not a numeric list at all
            values = [to_builtin(x) for x in values]
            try:
                narrowed = array("f", values).tolist()
            except (TypeError, OverflowError):
                return
        except OverflowError:  # an int too large for any float: never an embedding
            return
        if narrowed == values:
            return
        may_overflow = math.inf in narrowed or -math.inf in narrowed  # C-level scans
        if self.f32_inexact and not may_overflow:
            return  # already known to round; only an overflow could change the outcome
        for x, y in zip(values, narrowed, strict=True):
            if x == y or (x != x and y != y):  # equal, or NaN both ways
                continue
            if math.isinf(y) and not math.isinf(x):
                self.f32_overflow = True
                return
            self.f32_inexact = True
            if not may_overflow:
                return


# --------------------------------------------------------------------- resolution

_Note = tuple[str, Severity, tuple[str, ...]]  # (reason, severity, observed)


def _observed(stats: _Stats) -> tuple[str, ...]:
    return tuple(sorted(stats.names))


def _int_type(stats: _Stats, notes: list[_Note], where: str) -> ColumnType:
    assert stats.int_min is not None and stats.int_max is not None
    if stats.int_min >= _INT64_MIN and stats.int_max <= _INT64_MAX:
        return ColumnType(Kind.INT64)
    if stats.int_min >= 0 and stats.int_max <= _UINT64_MAX:
        notes.append(
            (
                f"{where}integers exceed the Int64 maximum; stored as UInt64",
                Severity.INFO,
                _observed(stats),
            )
        )
        return ColumnType(Kind.UINT64)
    notes.append(
        (
            f"{where}integers do not fit Int64 or UInt64; stored as String",
            Severity.WARNING,
            _observed(stats),
        )
    )
    return _STRING


def _decimal_type(
    stats: _Stats, notes: list[_Note], where: str, *, with_ints: bool = False
) -> ColumnType:
    obs = _observed(stats)
    if stats.nonfinite:
        notes.append(
            (
                f"{where}non-finite Decimal (NaN/Infinity) cannot be stored in a Decimal "
                "column; stored as String",
                Severity.WARNING,
                obs,
            )
        )
        return _STRING
    scale = stats.max_scale
    digits = stats.max_int_digits
    if with_ints and stats.int_min is not None:
        digits = max(digits, len(str(stats.max_abs_int)))
    if digits + scale > _DECIMAL_MAX_DIGITS:
        notes.append(
            (
                f"{where}Decimal values need {digits} integer + {scale} fractional digits, "
                f"more than Decimal({_DECIMAL_MAX_DIGITS}, s) holds; stored as String",
                Severity.WARNING,
                obs,
            )
        )
        return _STRING
    notes.append(
        (
            f"{where}Decimal({_DECIMAL_MAX_DIGITS}, {scale}) with scale = max observed scale"
            + ("; ints and Decimals mixed" if with_ints else ""),
            Severity.INFO,
            obs,
        )
    )
    return ColumnType(Kind.DECIMAL, scale=scale)


def _mixed_string(stats: _Stats, notes: list[_Note], where: str) -> ColumnType:
    obs = _observed(stats)
    if "other" in stats.classes and len(stats.classes) == 1:
        reason = f"unsupported Python type(s) {', '.join(obs)}; stored as String via str()"
    else:
        reason = f"mixed types ({', '.join(obs)}); stored as String (str() / JSON form)"
    notes.append((f"{where}{reason}", Severity.WARNING, obs))
    return _STRING


def _resolve_scalar(stats: _Stats, notes: list[_Note], where: str) -> ColumnType:
    cls = frozenset(stats.classes)
    obs = _observed(stats)

    def note(reason: str, sev: Severity) -> None:
        notes.append((f"{where}{reason}", sev, obs))

    if len(cls) == 1:
        (c,) = cls
        if c == "bool":
            return ColumnType(Kind.BOOL)
        if c == "int":
            return _int_type(stats, notes, where)
        if c == "float":
            return ColumnType(Kind.FLOAT64)
        if c == "str":
            return _STRING
        if c == "decimal":
            return _decimal_type(stats, notes, where)
        if c == "bytes":
            note("bytes values stored as String", Severity.INFO)
            return _STRING
        if c == "datetime":
            if stats.has_naive:
                note("naive datetimes assumed UTC", Severity.WARNING)
            return ColumnType(Kind.DATETIME)
        if c == "date":
            return ColumnType(Kind.DATE)
        if c == "uuid":
            return ColumnType(Kind.UUID)
        if c == "dict":
            note("dict values are serialized to JSON and stored as String", Severity.WARNING)
            return _STRING
        return _mixed_string(stats, notes, where)

    if cls == {"bool", "int"}:
        ctype = _int_type(stats, notes, where)
        note("bool and int mixed; True/False stored as 1/0", Severity.WARNING)
        return ctype
    if cls == {"int", "float"}:
        if stats.max_abs_int > _FLOAT_EXACT_INT:
            note("ints larger than 2**53 lose precision when widened to Float64", Severity.WARNING)
        else:
            note("int and float mixed; widened to Float64", Severity.INFO)
        return ColumnType(Kind.FLOAT64)
    if cls == {"date", "datetime"}:
        note("date and datetime mixed; dates become midnight UTC", Severity.INFO)
        if stats.has_naive:
            note("naive datetimes assumed UTC", Severity.WARNING)
        return ColumnType(Kind.DATETIME)
    if cls == {"decimal", "int"}:
        return _decimal_type(stats, notes, where, with_ints=True)
    if "decimal" in cls and "float" in cls and cls <= {"decimal", "int", "float"}:
        note("Decimal and float mixed; widened to Float64 (may lose precision)", Severity.WARNING)
        return ColumnType(Kind.FLOAT64)
    return _mixed_string(stats, notes, where)


def _resolve(column: str, stats: _Stats, notes: list[_Note], where: str = "") -> ColumnType:
    """Type of the non-null values described by ``stats`` (never itself Nullable)."""
    if "list" in stats.classes:
        if len(stats.classes) > 1:
            raise SchemaInferenceError(
                f"column {column!r}: {where}cannot mix arrays and scalar values "
                f"(observed types: {', '.join(_observed(stats))}); there is no sane widening"
            )
        return _resolve_list(column, stats, notes, where)
    return _resolve_scalar(stats, notes, where)


def _resolve_list(column: str, stats: _Stats, notes: list[_Note], where: str) -> ColumnType:
    elem = stats.elem
    assert elem is not None
    obs = _observed(stats)
    if elem.nonnull == 0:
        if elem.nulls == 0:
            notes.append(
                (
                    f"{where}only empty lists observed; element type unknown, "
                    "defaulting to Array(String)",
                    Severity.WARNING,
                    obs,
                )
            )
            return ColumnType(Kind.ARRAY, element=_STRING)
        notes.append(
            (
                f"{where}list elements are all None; defaulting to Array(Nullable(String))",
                Severity.WARNING,
                obs,
            )
        )
        return ColumnType(Kind.ARRAY, element=_STRING.as_nullable())

    numeric = elem.classes <= {"int", "float"} and "float" in elem.classes and elem.nulls == 0
    if numeric and not where:
        if stats.lmin == stats.lmax >= 2 and elem.max_abs_int <= _FLOAT_EXACT_INT:
            dim = stats.lmin
            if stats.f32_overflow:
                notes.append(
                    (
                        f"embedding detected, dim={dim}, but values exceed the Float32 range; "
                        "stored as Array(Float64)",
                        Severity.INFO,
                        obs,
                    )
                )
                return ColumnType(Kind.ARRAY, element=ColumnType(Kind.FLOAT64))
            if stats.f32_inexact:
                notes.append(
                    (
                        f"embedding detected, dim={dim}, stored as Float32: values are rounded "
                        "to ~7 significant digits (create the table with Array(Float64) first "
                        "to keep them exact)",
                        Severity.WARNING,
                        obs,
                    )
                )
            else:
                notes.append(
                    (f"embedding detected, dim={dim}, stored as Float32", Severity.INFO, obs)
                )
            return ColumnType(Kind.ARRAY, element=ColumnType(Kind.FLOAT32))
        notes.append(
            (
                "float lists without a consistent length >= 2 are not treated as embeddings; "
                "stored as Array(Float64)",
                Severity.INFO,
                obs,
            )
        )

    etype = _resolve(column, elem, notes, f"{where}array elements: ")
    if elem.nulls:
        if etype.kind is Kind.ARRAY:
            notes.append(
                (
                    f"{where}None list elements of nested arrays replaced by []",
                    Severity.WARNING,
                    obs,
                )
            )
        else:
            etype = etype.as_nullable()
            notes.append(
                (f"{where}None inside lists; array elements are Nullable", Severity.INFO, obs)
            )
    return ColumnType(Kind.ARRAY, element=etype)


# ------------------------------------------------------------------------ driver


def _infer_column(name: str, st: _Stats, n_records: int) -> tuple[ColumnType, list[_Note]]:
    notes: list[_Note] = []
    obs = _observed(st)
    if st.nonnull == 0:
        notes.append(
            (
                "no non-null values (all None or missing); defaulting to Nullable(String)",
                Severity.WARNING,
                obs,
            )
        )
        return _STRING.as_nullable(), notes

    ctype = _resolve(name, st, notes)
    missing = n_records - st.present
    if missing or st.nulls:
        parts = []
        if missing:
            parts.append(f"missing from {missing} record(s)")
        if st.nulls:
            parts.append(f"None in {st.nulls} record(s)")
        what = " and ".join(parts)
        if ctype.kind is Kind.ARRAY:
            notes.append(
                (
                    f"{what}; Array columns cannot be Nullable, so these become []",
                    Severity.WARNING,
                    obs,
                )
            )
        else:
            ctype = ctype.as_nullable()
            notes.append((f"{what}; column is Nullable", Severity.INFO, obs))
    return ctype, notes


def infer_schema(
    records: Sequence[Mapping[str, Any]],
    *,
    on_conflict: OnConflict = "widen",
) -> InferredSchema:
    """Infer a ClickHouse schema from ``records``.

    Raises ``SchemaInferenceError`` for an empty batch, irreconcilable types
    (e.g. array vs scalar), or any warning-level widening when
    ``on_conflict="error"``. Raises ``InvalidIdentifierError`` for unsafe keys.
    """
    if on_conflict not in ("widen", "error"):
        raise ValueError(f"on_conflict must be 'widen' or 'error', got {on_conflict!r}")
    if len(records) == 0:
        raise SchemaInferenceError("cannot infer a schema from an empty batch of records")

    stats: dict[str, _Stats] = {}
    for i, rec in enumerate(records):
        if not isinstance(rec, Mapping):
            raise SchemaInferenceError(
                f"record at index {i} is not a mapping (got {type(rec).__name__})"
            )
        for key, value in rec.items():
            st = stats.get(key)
            if st is None:
                if not isinstance(key, str):
                    raise SchemaInferenceError(
                        f"record at index {i} has a non-string key {key!r} "
                        f"({type(key).__name__}); column names must be strings"
                    )
                validate_identifier(key)
                st = stats[key] = _Stats()
            st.present += 1
            st.add(value)
    if not stats:
        raise SchemaInferenceError("cannot infer a schema: no record has any keys")

    columns: dict[str, ColumnType] = {}
    decisions: list[InferenceDecision] = []
    for name, st in stats.items():
        ctype, notes = _infer_column(name, st, len(records))
        columns[name] = ctype
        rendered = ctype.to_clickhouse()
        seen: set[str] = set()
        for reason, severity, observed in notes:
            if reason in seen:
                continue
            seen.add(reason)
            decisions.append(InferenceDecision(name, rendered, observed, reason, severity))

    if on_conflict == "error":
        warnings = [d for d in decisions if d.severity is Severity.WARNING]
        if warnings:
            details = "; ".join(
                f"column {d.column!r}: {d.reason} (observed: {', '.join(d.observed)})"
                for d in warnings
            )
            raise SchemaInferenceError(
                f"inference needs {len(warnings)} lossy or surprising decision(s) and "
                f"on_conflict='error': {details}"
            )
    return InferredSchema(columns, tuple(decisions))
