"""Exact (brute-force) cosine similarity search (docs/specs/search.md).

Everything that can be checked without a server (``k``, the vector, identifiers, filter shape)
is checked first, so a bad call never costs a round trip. Values are always bound as
``{name:Type}`` parameters; only validated identifiers are ever interpolated into the SQL.
"""

from __future__ import annotations

import logging
import math
import re
from array import array
from collections.abc import Mapping, Sequence
from typing import Any

from chai._introspect import ColumnInfo, describe_table, split_table
from chai._sql import quote_identifier, quote_table, validate_identifier
from chai._values import to_builtin
from chai.errors import DimensionMismatchError, SearchError
from chai.models import SearchHit, SearchResult
from chai.query import VectorMode, coerce_result
from chai.transport import RawResult, Transport

logger = logging.getLogger("chai.search")

MAX_K = 10_000
DISTANCE_ALIAS = "__chai_distance"
_SETTINGS: Mapping[str, Any] = {"readonly": 2}
_FLOAT32_MAX = 3.4028234663852886e38
_EMBEDDING_TYPE_RE = re.compile(r"Array\((Float32|Float64|BFloat16)\)")
_WRAPPERS = ("Nullable(", "LowCardinality(")


def search(
    transport: Transport,
    table: str,
    vector: Sequence[float],
    *,
    k: int = 10,
    embedding_column: str = "embedding",
    columns: Sequence[str] | None = None,
    filters: Mapping[str, Any] | None = None,
    vector_mode: VectorMode = "elide",
) -> SearchResult:
    """Top-``k`` rows of ``table`` by cosine similarity to ``vector`` (exact, brute force).

    ``score = 1 - cosineDistance`` (in [-1, 1], higher is closer); hits are sorted best first.
    Raises ``ValueError`` for a bad ``k`` / ``vector_mode`` / identifier, ``SearchError`` for an
    unusable vector, table, column or filter, and ``DimensionMismatchError`` when the vector's
    length differs from the stored embeddings. Nothing is sent to the server before the
    arguments pass validation.
    """
    # -- argument validation: no I/O ------------------------------------------------------
    k = _validate_k(k)
    if vector_mode not in ("elide", "full"):
        raise ValueError(f"vector_mode must be 'elide' or 'full', got {vector_mode!r}")
    values = _validate_vector(vector)
    split_table(table)
    validate_identifier(embedding_column)
    wanted = _validate_columns(columns)
    filter_items = _validate_filters(filters)

    # -- introspection ------------------------------------------------------------------
    infos = describe_table(transport, table)
    if infos is None:
        raise SearchError(f"table {table!r} does not exist")
    by_name = {c.name: c for c in infos}

    emb = by_name.get(embedding_column)
    if emb is None:
        raise SearchError(
            f"table {table!r} has no column {embedding_column!r} "
            f"(columns: {', '.join(by_name)}); pass embedding_column="
        )
    match = _EMBEDDING_TYPE_RE.fullmatch(emb.type)
    if match is None:
        raise SearchError(
            f"column {embedding_column!r} has type {emb.type}, "
            "expected Array(Float32), Array(Float64) or Array(BFloat16)"
        )
    # Bind the query vector with the column's own element type so the server never has to
    # cast between float widths. BFloat16 columns are queried with a Float32 vector.
    elem = "Float64" if match.group(1) == "Float64" else "Float32"
    if elem == "Float32" and any(abs(x) > _FLOAT32_MAX for x in values):
        raise SearchError(f"vector has values outside the Float32 range (|x| > {_FLOAT32_MAX:g})")
    _check_norm(values, elem)

    selected = _select_columns(table, by_name, embedding_column, wanted)
    filter_sql, filter_params = _build_filters(by_name, embedding_column, filter_items)

    # -- dimension check (one cheap probe: the first non-empty embedding) --------
    quoted_emb = quote_identifier(embedding_column)
    quoted_table = quote_table(table)
    probe = transport.query(
        f"SELECT length({quoted_emb}) FROM {quoted_table} WHERE notEmpty({quoted_emb}) LIMIT 1",
        None,
        _SETTINGS,
    )
    if not probe.rows:
        logger.debug("search %s: no row has a non-empty embedding", table, extra=_EXTRA)
        return SearchResult(
            table=table,
            hits=(),
            dimension=len(values),
            notes=("the table has no rows with a non-empty embedding",),
        )
    stored = int(probe.rows[0][0])
    logger.debug(
        "search %s: stored dimension %d, query dimension %d",
        table,
        stored,
        len(values),
        extra=_EXTRA,
    )
    if stored != len(values):
        raise DimensionMismatchError(expected=stored, got=len(values))

    # -- main query ---------------------------------------------------------------------
    select_list = ", ".join(_quote_known(c) for c in selected)
    sql = (
        f"SELECT {select_list}, cosineDistance({quoted_emb}, {{q:Array({elem})}}) "
        f"AS {DISTANCE_ALIAS} FROM {quoted_table} "
        # Wrong-length / zero-norm embeddings are skipped instead of failing the whole query.
        f"WHERE length({quoted_emb}) = {{dim:UInt32}} AND L2Norm({quoted_emb}) > 0"
        f"{filter_sql} ORDER BY {DISTANCE_ALIAS} ASC LIMIT {{k:UInt32}}"
    )
    params: dict[str, Any] = {"q": values, "dim": len(values), "k": k, **filter_params}
    raw = transport.query(sql, params, _SETTINGS)
    result, dropped = _build_result(table, raw, k=k, dimension=len(values), vector_mode=vector_mode)
    logger.debug(
        "search %s: %d hits (k=%d, filters on %s, %d dropped for a non-finite distance)",
        table,
        len(result.hits),
        k,
        ", ".join(name for name, _ in filter_items) or "nothing",  # names only, never values
        dropped,
        extra={**_EXTRA, "chai_rows": len(result.hits)},
    )
    return result


# -- validation -------------------------------------------------------------------------


def _validate_k(k: Any) -> int:
    if isinstance(k, bool) or not isinstance(k, int):
        raise ValueError(f"k must be an int, got {type(k).__name__}")
    if not 1 <= k <= MAX_K:
        raise ValueError(f"k must be between 1 and {MAX_K}, got {k}")
    return k


def _validate_vector(vector: Any) -> list[float]:
    if isinstance(vector, (str, bytes, bytearray)):
        raise SearchError(f"vector must be a sequence of numbers, got {type(vector).__name__}")
    if hasattr(vector, "tolist"):  # numpy arrays (and anything shaped like them)
        vector = vector.tolist()
    if not isinstance(vector, Sequence):
        raise SearchError(
            f"vector must be a sequence of numbers or a numpy array, got {type(vector).__name__}"
        )
    if len(vector) == 0:
        raise SearchError("vector is empty; cosine similarity needs at least one dimension")
    out: list[float] = []
    for i, x in enumerate(vector):
        x = to_builtin(x)  # list(ndarray) holds numpy scalars
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            raise SearchError(f"vector[{i}] is {type(x).__name__} {x!r}, expected a real number")
        try:
            f = float(x)
        except OverflowError:
            raise SearchError(f"vector[{i}] is too large to be a float") from None
        if not math.isfinite(f):
            raise SearchError(f"vector[{i}] is {f}; NaN and infinity are not allowed")
        out.append(f)
    if math.hypot(*out) == 0.0:
        raise SearchError("vector has zero norm; cosine similarity is undefined for it")
    return out


def _check_norm(values: list[float], elem: str) -> None:
    """ClickHouse squares and sums the vector in the column's float type. If every square
    underflows to 0 there, every distance is -inf (all hits dropped); if the sum overflows,
    every distance is 1.0 (arbitrary ranking). Both measured on 25.8 (docs/specs/search.md)."""
    if elem == "Float32":
        narrowed = array("f", values)
        squares: Sequence[float] = array("f", [x * x for x in narrowed])  # f32-rounded
        limit = _FLOAT32_MAX
    else:
        squares = [x * x for x in values]
        limit = math.inf
    if not any(squares):
        raise SearchError(
            f"vector's squared values underflow to zero in {elem}, so its norm is 0 for "
            "ClickHouse and cosine similarity is undefined; scale the vector up (e.g. normalize it)"
        )
    if not sum(squares) < limit:  # a plain sum overflows to inf (math.fsum would raise)
        raise SearchError(
            f"vector's squared norm overflows {elem}, so ClickHouse would score every row "
            "the same; scale the vector down (e.g. normalize it)"
        )


def _validate_columns(columns: Sequence[str] | None) -> list[str] | None:
    if columns is None:
        return None
    if isinstance(columns, str):
        raise ValueError("columns must be a sequence of column names, not a single string")
    names = list(dict.fromkeys(validate_identifier(c) for c in columns))
    if not names:
        raise ValueError("columns must not be empty (use None for all columns)")
    return names


def _validate_filters(filters: Mapping[str, Any] | None) -> list[tuple[str, Any]]:
    if not filters:
        return []
    items: list[tuple[str, Any]] = []
    for name, value in filters.items():
        validate_identifier(name)
        if isinstance(value, (list, tuple, set, frozenset)):
            if not value:
                raise SearchError(
                    f"filter on {name!r} is an empty list, which matches nothing; "
                    "remove it or pass at least one value"
                )
            if any(v is None for v in value):
                raise SearchError(
                    f"filter on {name!r} contains None; filter on None separately "
                    f"({{{name!r}: None}} matches NULLs)"
                )
            value = list(value)
        items.append((name, value))
    return items


# -- SQL pieces -------------------------------------------------------------------------


def _quote_known(name: str) -> str:
    """Quote a column name that the server told us exists (may be more exotic than our
    identifier rule allows, so escape instead of validating)."""
    return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"


def _select_columns(
    table: str, by_name: Mapping[str, ColumnInfo], embedding_column: str, wanted: list[str] | None
) -> list[str]:
    if wanted is None:
        return [n for n in by_name if n != embedding_column]
    unknown = [c for c in wanted if c not in by_name]
    if unknown:
        raise SearchError(
            f"unknown column(s) in {table!r}: {', '.join(unknown)} "
            f"(available: {', '.join(by_name)})"
        )
    return wanted


def _bare_type(type_str: str) -> str:
    """Strip ``Nullable(...)`` / ``LowCardinality(...)`` wrappers: parameters of those types
    are awkward to bind and the comparison semantics are the same."""
    t = type_str.strip()
    while t.endswith(")") and t.startswith(_WRAPPERS):
        t = t[t.index("(") + 1 : -1].strip()
    return t


def _build_filters(
    by_name: Mapping[str, ColumnInfo], embedding_column: str, items: list[tuple[str, Any]]
) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    for i, (name, value) in enumerate(items):
        info = by_name.get(name)
        if info is None:
            raise SearchError(
                f"cannot filter on unknown column {name!r} (available: {', '.join(by_name)})"
            )
        if name == embedding_column:
            raise SearchError(f"cannot filter on the embedding column {name!r}")
        col = _quote_known(name)
        ptype = _bare_type(info.type)
        key = f"f{i}"
        if value is None:
            clauses.append(f"isNull({col})")
        elif isinstance(value, list):
            clauses.append(f"has({{{key}:Array({ptype})}}, {col})")
            params[key] = value
        else:
            clauses.append(f"{col} = {{{key}:{ptype}}}")
            params[key] = value
    return "".join(f" AND {c}" for c in clauses), params


# -- results ----------------------------------------------------------------------------


_EXTRA: Mapping[str, Any] = {"chai_op": "search"}


def _build_result(
    table: str, raw: RawResult, *, k: int, dimension: int, vector_mode: VectorMode
) -> tuple[SearchResult, int]:
    """The result, and how many rows were dropped for a non-finite distance."""
    if not raw.rows:
        # The driver returns no column names at all for an empty result.
        return SearchResult(
            table=table,
            hits=(),
            dimension=dimension,
            notes=(
                "no rows matched (rows with an empty, zero-norm or wrong-length embedding, "
                "or that fail the filters, are excluded)",
            ),
        ), 0
    try:
        di = raw.column_names.index(DISTANCE_ALIAS)
    except ValueError:  # pragma: no cover - the server always returns the alias
        raise SearchError("unexpected result shape: distance column missing") from None
    coerced = coerce_result(raw, max_rows=k, vector_mode=vector_mode)
    # Float32/BFloat16 distances arrive widened to a double; drop the widening noise like
    # query() does (0.99391007423... -> 0.9939101).
    narrow = raw.column_types[di] in ("Float32", "BFloat16")

    hits: list[SearchHit] = []
    skipped = 0
    for raw_row, record in zip(raw.rows[:k], coerced.rows, strict=True):
        distance = raw_row[di]
        record.pop(DISTANCE_ALIAS, None)
        if distance is None or not math.isfinite(distance):
            skipped += 1  # e.g. an embedding containing inf/NaN: no meaningful score
            continue
        # cosineDistance is in [0, 2]; float rounding can push it a hair outside.
        if narrow:
            distance = float(f"{distance:.7g}")
        score = max(-1.0, min(1.0, 1.0 - float(distance)))
        hits.append(SearchHit(score=score, record=record))
    hits.sort(key=lambda h: h.score, reverse=True)

    notes = [n for n in coerced.notes if not n.startswith(f"{DISTANCE_ALIAS}:")]
    if skipped:
        notes.append(f"{skipped} row(s) with a non-finite distance were dropped")
    return SearchResult(
        table=table, hits=tuple(hits), dimension=dimension, metric="cosine", notes=tuple(notes)
    ), skipped
