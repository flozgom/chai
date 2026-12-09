"""Ingest orchestration: infer-or-load schema -> validate -> DDL -> chunked insert.

Two paths, chosen by whether the table already exists:

* **new table**: infer a schema from the batch, validate the records against it, and only
  then ``CREATE TABLE`` (so a rejected batch leaves nothing behind).
* **existing table**: never infer and never ``ALTER``. The server's schema is the contract;
  records are validated against it and inserted with the server's own type strings.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

from chai._introspect import ColumnInfo, describe_table, split_table
from chai._sql import quote_identifier, quote_table
from chai.errors import (
    IngestError,
    RecordValidationError,
    SchemaInferenceError,
    SchemaMismatchError,
)
from chai.models import InferenceDecision, IngestReport, RowError, Severity
from chai.schema.inference import OnConflict, infer_schema
from chai.schema.types import ColumnType, Kind, parse_clickhouse_type, passthrough_shape
from chai.schema.validation import PassThrough, SchemaEntry, non_text_types, validate_records
from chai.transport import Transport

OnInvalid = Literal["raise", "skip"]
ExtraColumns = Literal["error", "ignore"]

logger = logging.getLogger("chai.ingest")

_SHOWN_ERRORS = 3


def ingest(
    transport: Transport,
    table: str,
    records: Iterable[Mapping[str, Any]],
    *,
    on_conflict: OnConflict = "widen",
    on_invalid: OnInvalid = "raise",
    extra_columns: ExtraColumns = "error",
    order_by: Sequence[str] = (),
    batch_size: int = 10_000,
) -> IngestReport:
    """Insert ``records`` into ``table``, creating it from an inferred schema if needed.

    See ``Client.ingest`` and README "Ingest" for semantics. Raises ``ValueError`` for bad
    arguments, ``SchemaInferenceError`` / ``SchemaMismatchError`` / ``RecordValidationError``
    for bad data (before anything is written), ``QueryError`` if DDL fails and
    ``IngestError`` if an insert chunk fails (earlier chunks stay written).
    """
    split_table(table)
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError(f"batch_size must be an integer >= 1, got {batch_size!r}")
    if on_invalid not in ("raise", "skip"):
        raise ValueError(f"on_invalid must be 'raise' or 'skip', got {on_invalid!r}")
    if extra_columns not in ("error", "ignore"):
        raise ValueError(f"extra_columns must be 'error' or 'ignore', got {extra_columns!r}")
    if on_conflict not in ("widen", "error"):
        raise ValueError(f"on_conflict must be 'widen' or 'error', got {on_conflict!r}")
    if isinstance(records, (Mapping, str, bytes)):
        raise TypeError(
            "records must be an iterable of mappings, not a single "
            f"{type(records).__name__}; wrap one record in a list"
        )
    batch = list(records)
    order_cols = (order_by,) if isinstance(order_by, str) else tuple(order_by)

    existing = describe_table(transport, table)
    if existing is None:
        return _ingest_new(transport, table, batch, on_conflict, on_invalid, order_cols, batch_size)
    return _ingest_existing(
        transport, table, existing, batch, on_invalid, extra_columns, order_cols, batch_size
    )


# ------------------------------------------------------------------------ new table


def _ingest_new(
    transport: Transport,
    table: str,
    batch: list[Mapping[str, Any]],
    on_conflict: OnConflict,
    on_invalid: OnInvalid,
    order_by: tuple[str, ...],
    batch_size: int,
) -> IngestReport:
    if not batch:
        raise SchemaInferenceError(
            f"table {table!r} does not exist and the batch is empty, so there is nothing to "
            "infer a schema from"
        )
    inferred = infer_schema(batch, on_conflict=on_conflict)
    _check_order_by(order_by, inferred.columns)
    rows, errors = _validate(batch, dict(inferred.columns), ())
    if errors and on_invalid == "raise":
        raise _validation_error(errors, len(batch))

    decisions = list(inferred.decisions)
    if not order_by:
        decisions.append(
            InferenceDecision(
                "order_by",
                "tuple()",
                (),
                "no order_by given: table created with ORDER BY tuple() (no sorting key, "
                "so no primary-index pruning)",
                Severity.INFO,
            )
        )
    _log_warnings(table, decisions)

    names = list(inferred.columns)
    types = [t.to_clickhouse() for t in inferred.columns.values()]
    transport.command(_create_table_sql(table, inferred.columns, order_by))
    logger.info(
        "ingest into %s: CREATE TABLE issued (%d columns)",
        table,
        len(names),
        extra={"chai_op": "ingest"},
    )
    written = _insert_chunks(
        transport,
        table,
        rows,
        names,
        types,
        batch_size,
        created_table=True,
        received=len(batch),
        rejected=len({e.index for e in errors}),
    )
    _log_written(table, written, len(batch), errors)
    return IngestReport(
        table=table,
        created_table=True,
        rows_received=len(batch),
        rows_written=written,
        schema=inferred.rendered(),
        decisions=tuple(decisions),
        rejected=tuple(errors),
    )


def _check_order_by(order_by: tuple[str, ...], columns: Mapping[str, ColumnType]) -> None:
    seen: set[str] = set()
    for col in order_by:
        quote_identifier(col)  # validates (raises InvalidIdentifierError)
        if col not in columns:
            raise SchemaInferenceError(
                f"order_by column {col!r} is not in the inferred schema "
                f"(columns: {', '.join(columns)})"
            )
        if col in seen:
            raise SchemaInferenceError(f"order_by lists column {col!r} more than once")
        seen.add(col)
        ct = columns[col]
        if ct.nullable:
            raise SchemaInferenceError(
                f"order_by column {col!r} is {ct.to_clickhouse()}: ClickHouse rejects Nullable "
                "sorting keys. Choose a column that is never null in this batch."
            )
        if ct.kind is Kind.ARRAY:
            raise SchemaInferenceError(
                f"order_by column {col!r} is {ct.to_clickhouse()}: sorting by an array "
                "(e.g. an embedding) is almost certainly a mistake. Choose a scalar column."
            )


def _create_table_sql(
    table: str, columns: Mapping[str, ColumnType], order_by: tuple[str, ...]
) -> str:
    cols = ", ".join(f"{quote_identifier(n)} {t.to_clickhouse()}" for n, t in columns.items())
    key = "(" + ", ".join(quote_identifier(c) for c in order_by) + ")" if order_by else "tuple()"
    return (
        f"CREATE TABLE IF NOT EXISTS {quote_table(table)} ({cols}) "
        f"ENGINE = MergeTree ORDER BY {key}"
    )


# -------------------------------------------------------------------- existing table


def _ingest_existing(
    transport: Transport,
    table: str,
    existing: list[ColumnInfo],
    batch: list[Mapping[str, Any]],
    on_invalid: OnInvalid,
    extra_columns: ExtraColumns,
    order_by: tuple[str, ...],
    batch_size: int,
) -> IngestReport:
    by_name = {c.name: c for c in existing}
    table_schema = {c.name: c.type for c in existing}
    decisions: list[InferenceDecision] = []
    if order_by:
        decisions.append(
            InferenceDecision(
                "order_by",
                "",
                (),
                f"table already exists: order_by={list(order_by)!r} ignored",
                Severity.INFO,
            )
        )
    if not batch:
        _log_written(table, 0, 0, [])
        return IngestReport(table, False, 0, 0, table_schema, tuple(decisions))

    # One pass over the records: which keys are used, and which python types the extras had.
    present: set[Any] = set()
    extra_types: dict[Any, set[str]] = {}
    for rec in batch:
        if not isinstance(rec, Mapping):
            continue  # validate_records reports it as a RowError
        for key, value in rec.items():
            present.add(key)
            if key not in by_name:
                extra_types.setdefault(key, set()).add(type(value).__name__)

    if extra_types:
        extras = sorted(extra_types, key=str)
        if extra_columns == "error":
            raise SchemaMismatchError(
                f"records have keys that are not columns of {table!r}: "
                f"{', '.join(map(str, extras))}. Table columns: {', '.join(by_name)}. "
                "Fix the records or pass extra_columns='ignore' to drop them."
            )
        for key in extras:
            decisions.append(
                InferenceDecision(
                    str(key),
                    "(dropped)",
                    tuple(sorted(extra_types[key])),
                    f"not a column of {table!r}; dropped from every record "
                    "(extra_columns='ignore')",
                    Severity.WARNING,
                )
            )

    # Columns we cannot write to; a record that supplies one is rejected.
    blocked = {c.name: c for c in existing if not c.insertable}
    pre_errors = [
        RowError(
            i,
            name,
            f"column {name!r} is {c.default_kind} and cannot be inserted into; "
            "remove it from the record",
        )
        for i, rec in enumerate(batch)
        if isinstance(rec, Mapping)
        for name, c in blocked.items()
        if name in rec
    ]

    schema: dict[str, SchemaEntry] = {}
    insert_types: list[str] = []
    omitted: list[str] = []
    passthrough: list[str] = []
    for c in existing:
        if not c.insertable:
            continue
        parsed = parse_clickhouse_type(c.type)
        entry: ColumnType | PassThrough = (
            parsed if parsed is not None else PassThrough(passthrough_shape(c.type))
        )
        if c.name not in present and _fills_itself(c, entry):
            omitted.append(c.name)
            continue
        schema[c.name] = entry
        insert_types.append(c.type)
        if parsed is None:
            passthrough.append(c.name)
    if omitted:
        decisions.append(
            InferenceDecision(
                ", ".join(omitted),
                "",
                (),
                "in no record; omitted from the INSERT so the table default applies",
                Severity.INFO,
            )
        )
    for name in passthrough:
        decisions.append(
            InferenceDecision(
                name,
                by_name[name].type,
                (),
                f"type {by_name[name].type} is not validated by chai; the server validates it",
                Severity.INFO,
            )
        )
    for name, observed in non_text_types(batch, schema).items():
        decisions.append(
            InferenceDecision(
                name,
                by_name[name].type,
                observed,
                "non-string values were stored as text (JSON for bool/dict/list, str() "
                "otherwise); pass strings to control the format",
                Severity.WARNING,
            )
        )
    for name, schema_entry in schema.items():
        if (
            isinstance(schema_entry, ColumnType)
            and schema_entry.kind in _DATETIME_KINDS
            and _has_naive(batch, name)
        ):
            decisions.append(
                InferenceDecision(
                    name,
                    by_name[name].type,
                    ("datetime",),
                    "naive datetimes were interpreted as UTC (pass tz-aware values to be explicit)",
                    Severity.WARNING,
                )
            )
    if not schema:
        raise SchemaMismatchError(
            f"no record has any column of {table!r} (table columns: {', '.join(by_name)})"
        )

    rows, errors = _validate(batch, schema, pre_errors)
    if errors and on_invalid == "raise":
        raise _validation_error(errors, len(batch))
    _log_warnings(table, decisions)

    written = _insert_chunks(
        transport,
        table,
        rows,
        list(schema),
        insert_types,
        batch_size,
        created_table=False,
        received=len(batch),
        rejected=len({e.index for e in errors}),
    )
    _log_written(table, written, len(batch), errors)
    return IngestReport(
        table=table,
        created_table=False,
        rows_received=len(batch),
        rows_written=written,
        schema=table_schema,
        decisions=tuple(decisions),
        rejected=tuple(errors),
    )


_DATETIME_KINDS = (Kind.DATETIME, Kind.DATETIME32)


def _has_naive(batch: Sequence[Mapping[str, Any]], name: str) -> bool:
    for rec in batch:
        v = rec.get(name) if isinstance(rec, Mapping) else None
        if isinstance(v, dt.datetime) and (v.tzinfo is None or v.utcoffset() is None):
            return True
    return False


def _fills_itself(info: ColumnInfo, entry: ColumnType | PassThrough) -> bool:
    """True if this column is left out of the INSERT when no record has it, so the server
    fills it (default / NULL / []). A required *validated* column without a default stays in,
    so each row gets a RowError instead of a silent 0 or ''. Pass-through types are always left
    to the server: their empty values (geo arrays, aggregate states, ...) are the server's to
    decide, and the INFO decision lists them."""
    if info.has_default or isinstance(entry, PassThrough):
        return True
    return entry.nullable or entry.kind is Kind.ARRAY


# ------------------------------------------------------------------------- shared


def _validate(
    batch: Sequence[Mapping[str, Any]],
    schema: Mapping[str, SchemaEntry],
    pre_errors: Sequence[RowError],
) -> tuple[list[tuple[Any, ...]], list[RowError]]:
    """``validate_records`` plus extra per-row errors; returns the valid rows and all errors."""
    rows, errors = validate_records(batch, schema)
    failed = {e.index for e in errors}
    pre_failed = {e.index for e in pre_errors}
    valid_idx = (i for i in range(len(batch)) if i not in failed)
    kept = [row for i, row in zip(valid_idx, rows, strict=False) if i not in pre_failed]
    merged = sorted([*errors, *pre_errors], key=lambda e: e.index)  # stable
    return kept, merged


def _error_line(e: RowError) -> str:
    where = f"row {e.index}" + (f", column {e.column}" if e.column else "")
    return f"{where}: {e.message}"


def _validation_error(errors: Sequence[RowError], total: int) -> RecordValidationError:
    bad_rows = len({e.index for e in errors})
    shown = "; ".join(_error_line(e) for e in errors[:_SHOWN_ERRORS])
    more = f"; ... and {len(errors) - _SHOWN_ERRORS} more" if len(errors) > _SHOWN_ERRORS else ""
    message = (
        f"{bad_rows} of {total} record(s) failed validation ({len(errors)} error(s)); "
        f"nothing was written. {shown}{more}. "
        "Pass on_invalid='skip' to write the valid rows and get the rest in report.rejected."
    )
    return RecordValidationError(message, list(errors))


def _log_warnings(table: str, decisions: Sequence[InferenceDecision]) -> None:
    for d in decisions:
        if d.severity is Severity.WARNING:
            logger.warning(
                "ingest into %s: column %s: %s",
                table,
                d.column,
                d.reason,
                extra={"chai_op": "ingest"},
            )


def _insert_chunks(
    transport: Transport,
    table: str,
    rows: list[tuple[Any, ...]],
    names: Sequence[str],
    types: Sequence[str],
    batch_size: int,
    *,
    created_table: bool,
    received: int,
    rejected: int,
) -> int:
    written = 0
    n_chunks = -(-len(rows) // batch_size)
    for i, start in enumerate(range(0, len(rows), batch_size), 1):
        chunk = rows[start : start + batch_size]
        logger.debug(
            "ingest into %s: chunk %d/%d, %d rows",
            table,
            i,
            n_chunks,
            len(chunk),
            extra={"chai_op": "ingest", "chai_rows": len(chunk)},
        )
        try:
            transport.insert(table, chunk, names, types)
        except Exception as exc:
            logger.info(
                "ingest into %s: wrote %d of %d rows (%d rejected), then chunk %d/%d failed",
                table,
                written,
                received,
                rejected,
                i,
                n_chunks,
                extra={"chai_op": "ingest", "chai_rows": written},
            )
            created = " The table was created by this call." if created_table else ""
            raise IngestError(
                f"insert into {table!r} failed after {written} of {len(rows)} valid row(s) "
                f"were written: {exc}. Ingest is not atomic across chunks: the {written} "
                f"row(s) already written stay in the table.{created}",
                table=table,
                rows_written=written,
            ) from exc
        written += len(chunk)
    return written


def drop_table(transport: Transport, table: str, *, if_exists: bool = True) -> None:
    """``DROP TABLE [IF EXISTS] <table>``. The name is validated and quoted."""
    split_table(table)
    transport.command(f"DROP TABLE {'IF EXISTS ' if if_exists else ''}{quote_table(table)}")
    logger.info("DROP TABLE issued for %s", table, extra={"chai_op": "drop_table"})


def _log_written(table: str, written: int, received: int, errors: Sequence[RowError]) -> None:
    """Counts only, never row values (spec: Logging)."""
    rejected = len({e.index for e in errors})
    logger.info(
        "ingest into %s: wrote %d of %d rows (%d rejected)",
        table,
        written,
        received,
        rejected,
        extra={"chai_op": "ingest", "chai_rows": written},
    )
