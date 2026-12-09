"""Validate and coerce records against a schema before insert.

Coercion is deliberately strict: strings are never parsed into numbers, dates or UUIDs.
The only accepted conversions are the lossless ones (bool -> int, int -> float,
date -> datetime, anything -> String via a canonical text form).
"""

from __future__ import annotations

import json
import math
import operator
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from chai.models import RowError
from chai.schema.types import INT_BOUNDS, ColumnType, Kind

_MAX_REPR = 80
_F32_MAX = 3.4028234663852886e38
_INF = math.inf
_UTC = timezone.utc

_RANGES: dict[Kind, tuple[datetime, datetime]] = {
    Kind.DATETIME32: (
        datetime(1970, 1, 1, tzinfo=_UTC),
        datetime(2106, 2, 7, 6, 28, 15, tzinfo=_UTC),
    ),
    Kind.DATETIME: (
        datetime(1900, 1, 1, tzinfo=_UTC),
        datetime(2299, 12, 31, 23, 59, 59, 999999, tzinfo=_UTC),
    ),
}
_DATE_RANGES: dict[Kind, tuple[date, date]] = {
    Kind.DATE16: (date(1970, 1, 1), date(2149, 6, 6)),
    Kind.DATE: (date(1900, 1, 1), date(2299, 12, 31)),
}


class _Reject(Exception):
    """A single value failed validation (internal; turned into a ``RowError``)."""

    def __init__(self, message: str, value: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.value = value


Converter = Callable[[Any], Any]


def _tname(v: Any) -> str:
    return type(v).__name__


def _expected(kind_name: str, v: Any) -> _Reject:
    hint = " (strings are never parsed)" if isinstance(v, str) else ""
    return _Reject(f"expected {kind_name}, got {_tname(v)}{hint}", v)


# ------------------------------------------------------------------ scalar converters


def _int_converter(name: str, lo: int, hi: int) -> Converter:
    def conv(v: Any) -> Any:
        if type(v) is not int:
            if isinstance(v, bool):
                return int(v)
            if isinstance(v, int):
                v = int(v)
            elif isinstance(v, (float, Decimal, str)) or not hasattr(v, "__index__"):
                raise _expected(name, v)
            else:
                try:
                    v = operator.index(v)
                except TypeError:
                    raise _expected(name, v) from None
        if lo <= v <= hi:
            return v
        raise _Reject(f"{v} is out of range for {name} ({lo}..{hi})", v)

    return conv


def _float_converter(name: str, *, single: bool) -> Converter:
    def conv(v: Any) -> float:
        if isinstance(v, bool):
            raise _expected(name, v)
        if isinstance(v, float):
            f = float(v) if type(v) is not float else v
        elif isinstance(v, int):
            try:
                f = float(v)
            except OverflowError:
                raise _Reject(f"integer too large for {name}", v) from None
        else:
            raise _expected(name, v)
        if single and not (-_F32_MAX <= f <= _F32_MAX or f != f or f in (_INF, -_INF)):
            raise _Reject(f"{f!r} is out of range for Float32", v)
        return f

    return conv


def _bool_conv(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    raise _expected("Bool", v)


def _decimal_converter(precision: int, scale: int) -> Converter:
    name = f"Decimal({precision}, {scale})"
    max_int_digits = precision - scale

    def conv(v: Any) -> Decimal:
        if isinstance(v, bool):
            raise _expected(name, v)
        if isinstance(v, int):
            if v and len(str(abs(v))) > max_int_digits:
                raise _Reject(f"{v} has too many digits for {name}", v)
            return Decimal(int(v))
        if not isinstance(v, Decimal):
            if isinstance(v, float):
                raise _Reject(f"expected {name}, got float (floats are not accepted)", v)
            raise _expected(name, v)
        if not v.is_finite():
            raise _Reject(f"{v} cannot be stored in {name}", v)
        _, digits, exp = v.as_tuple()
        assert isinstance(exp, int)
        if exp < 0:  # drop trailing zeros: 1.50 fits Decimal(x, 1)
            n = len(digits)
            while exp < 0 and n > 1 and digits[n - 1] == 0:
                n -= 1
                exp += 1
            digits = digits[:n]
        frac = -exp if exp < 0 else 0
        int_digits = 0 if digits == (0,) else max(len(digits) + exp, 0)
        if frac > scale:
            raise _Reject(f"{v} has more than {scale} fractional digits ({name})", v)
        if int_digits > max_int_digits:
            raise _Reject(f"{v} has more than {max_int_digits} integer digits ({name})", v)
        return v

    return conv


def _to_text(v: Any) -> str | bytes:
    """Canonical text for storing any scalar/container in a String column."""
    if isinstance(v, str):
        return v
    if isinstance(v, bytes):
        return v
    if isinstance(v, bytearray):
        return bytes(v)
    if isinstance(v, (bool, Mapping, list, tuple)):
        if isinstance(v, Mapping) and not isinstance(v, dict):
            v = dict(v)
        return json.dumps(v, ensure_ascii=False, default=str)
    if isinstance(v, (int, float, Decimal, UUID)):
        return str(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    tolist = getattr(v, "tolist", None)
    if callable(tolist):
        return _to_text(tolist())
    return str(v)


def _string_conv(v: Any) -> str | bytes:
    return _to_text(v)


def _fixedstring_converter(length: int) -> Converter:
    name = f"FixedString({length})"

    def conv(v: Any) -> Any:
        if isinstance(v, str):
            size = len(v) if v.isascii() else len(v.encode("utf-8"))
        elif isinstance(v, (bytes, bytearray)):
            size = len(v)
            v = bytes(v)
        else:
            raise _expected(name, v)
        if size > length:
            raise _Reject(f"value is {size} bytes, longer than {name}", v)
        return v

    return conv


def _date_converter(kind: Kind) -> Converter:
    lo, hi = _DATE_RANGES[kind]
    name = "Date" if kind is Kind.DATE16 else "Date32"

    def conv(v: Any) -> date:
        if isinstance(v, datetime):
            raise _Reject(
                f"expected {name}, got datetime (time part would be lost; pass .date())", v
            )
        if not isinstance(v, date):
            raise _expected(name, v)
        if not lo <= v <= hi:
            raise _Reject(f"{v.isoformat()} is outside the {name} range ({lo}..{hi})", v)
        return v

    return conv


def _datetime_converter(kind: Kind) -> Converter:
    lo, hi = _RANGES[kind]
    name = "DateTime" if kind is Kind.DATETIME32 else "DateTime64"

    def conv(v: Any) -> Any:
        if isinstance(v, datetime):
            if v.tzinfo is None or v.utcoffset() is None:
                v = v.replace(tzinfo=_UTC)
        elif isinstance(v, date):
            v = datetime(v.year, v.month, v.day, tzinfo=_UTC)
        else:
            raise _expected(name, v)
        if not lo <= v <= hi:
            raise _Reject(f"{v.isoformat()} is outside the {name} range ({lo}..{hi})", v)
        return v

    return conv


def _uuid_conv(v: Any) -> UUID:
    if isinstance(v, UUID):
        return v
    raise _expected("UUID", v)


# ------------------------------------------------------------------ arrays


def _element_converter(ct: ColumnType) -> Converter:
    base = _converter(ct)
    if ct.nullable:

        def nullable(v: Any) -> Any:
            return None if v is None else base(v)

        return nullable
    if ct.kind is Kind.ARRAY:

        def array(v: Any) -> Any:
            return [] if v is None else base(v)

        return array

    def required(v: Any) -> Any:
        if v is None:
            raise _Reject("null is not allowed here (element type is not Nullable)", None)
        return base(v)

    return required


def _array_converter(ct: ColumnType) -> Converter:
    assert ct.element is not None
    el = ct.element
    elem_conv = _element_converter(el)
    fast_float = (
        el.kind in (Kind.FLOAT32, Kind.FLOAT64) and not el.nullable
    )  # embeddings: avoid a Python call per element
    single = el.kind is Kind.FLOAT32

    def conv(v: Any) -> list[Any]:
        if isinstance(v, (list, tuple)):
            seq: Sequence[Any] = v
        elif isinstance(v, (str, bytes, bytearray, Mapping)):
            raise _expected("Array", v)
        else:
            tolist = getattr(v, "tolist", None)
            seq = tolist() if callable(tolist) else None  # type: ignore[assignment]
            if not isinstance(seq, list):
                raise _expected("Array", v)
        if (
            fast_float
            and all(type(x) is float for x in seq)
            and (not single or all(-_F32_MAX <= x <= _F32_MAX for x in seq))
        ):
            return seq if type(seq) is list else list(seq)
        out: list[Any] = []
        for i, x in enumerate(seq):
            try:
                out.append(elem_conv(x))
            except _Reject as exc:
                raise _Reject(f"element [{i}]: {exc.message}", exc.value) from None
        return out

    return conv


def _converter(ct: ColumnType) -> Converter:
    kind = ct.kind
    if kind in INT_BOUNDS:
        lo, hi = INT_BOUNDS[kind]
        return _int_converter(kind.value, lo, hi)
    if kind is Kind.FLOAT32:
        return _float_converter("Float32", single=True)
    if kind is Kind.FLOAT64:
        return _float_converter("Float64", single=False)
    if kind is Kind.BOOL:
        return _bool_conv
    if kind is Kind.STRING:
        return _string_conv
    if kind is Kind.FIXEDSTRING:
        assert ct.length is not None
        return _fixedstring_converter(ct.length)
    if kind is Kind.DECIMAL:
        return _decimal_converter(ct.precision or 38, ct.scale or 0)
    if kind in (Kind.DATE16, Kind.DATE):
        return _date_converter(kind)
    if kind in (Kind.DATETIME32, Kind.DATETIME):
        return _datetime_converter(kind)
    if kind is Kind.UUID:
        return _uuid_conv
    if kind is Kind.ARRAY:
        return _array_converter(ct)
    raise AssertionError(f"unhandled kind {kind}")  # pragma: no cover


# ------------------------------------------------------------------ public


def _short_repr(value: Any) -> str:
    try:
        r = repr(value)
    except Exception:
        r = f"<{_tname(value)} (repr failed)>"
    return r if len(r) <= _MAX_REPR else r[: _MAX_REPR - 3] + "..."


def validate_records(
    records: Sequence[Mapping[str, Any]],
    schema: Mapping[str, ColumnType | None],
) -> tuple[list[tuple[Any, ...]], list[RowError]]:
    """Return ``(valid_rows_in_schema_column_order, errors)``.

    Never raises for bad data; the caller decides (``on_invalid``) whether
    errors abort the batch. Collects *every* error, not just the first, and a
    record with any error is left out of the valid rows. Keys of a record that
    are not in ``schema`` are ignored. A ``None`` schema entry means "unknown
    type": the value is passed through unchanged.

    A missing key or ``None`` becomes ``None`` for Nullable columns and ``[]`` for
    Array columns; for any other column it is a ``RowError``.
    """
    plan: list[tuple[str, bool, bool, Converter | None]] = []
    for name, ct in schema.items():
        if ct is None:
            plan.append((name, True, False, None))
        else:
            plan.append((name, ct.nullable, ct.kind is Kind.ARRAY, _converter(ct)))

    rows: list[tuple[Any, ...]] = []
    errors: list[RowError] = []
    for idx, rec in enumerate(records):
        if not isinstance(rec, Mapping):
            errors.append(
                RowError(
                    idx, None, f"record is not a mapping (got {_tname(rec)})", _short_repr(rec)
                )
            )
            continue
        row: list[Any] = []
        bad = False
        for name, nullable, is_array, conv in plan:
            v = rec.get(name)
            if v is None:
                if nullable:
                    row.append(None)
                elif is_array:
                    row.append([])
                else:
                    msg = (
                        "null value in a column that is not Nullable"
                        if name in rec
                        else (
                            "missing required value (column is not Nullable; a table DEFAULT "
                            "only applies when the column is omitted from every record)"
                        )
                    )
                    errors.append(RowError(idx, name, msg, None))
                    bad = True
                continue
            if conv is None:
                row.append(v)
                continue
            try:
                row.append(conv(v))
            except _Reject as exc:
                errors.append(RowError(idx, name, exc.message, _short_repr(exc.value)))
                bad = True
            except Exception as exc:
                errors.append(
                    RowError(idx, name, f"could not convert value: {exc}", _short_repr(v))
                )
                bad = True
        if not bad:
            rows.append(tuple(row))
    return rows, errors
