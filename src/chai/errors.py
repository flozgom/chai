"""Exception hierarchy. Every error raised by the SDK is a ``ChaiError``.

Driver exceptions are never leaked; they are wrapped and keep the original
as ``__cause__`` plus the ClickHouse error code when available.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from chai.models import RowError


class ChaiError(Exception):
    """Base class for all SDK errors."""


class ConfigurationError(ChaiError):
    """Invalid client configuration (bad env var, missing host, ...)."""


class ClickHouseConnectionError(ChaiError):
    """The server could not be reached or rejected the credentials."""


class InvalidIdentifierError(ChaiError, ValueError):
    """A table or column name is not a safe ClickHouse identifier."""


class SchemaInferenceError(ChaiError):
    """A schema could not be inferred (empty batch, irreconcilable types,
    or a widening occurred while ``on_conflict="error"``)."""


class SchemaMismatchError(ChaiError):
    """Records are incompatible with the schema of an existing table."""


class RecordValidationError(ChaiError):
    """One or more records failed validation. ``errors`` lists *all* of them."""

    def __init__(self, message: str, errors: list[RowError]) -> None:
        super().__init__(message)
        self.errors = errors


class QueryError(ChaiError):
    """ClickHouse rejected a query. The message is concise enough to be
    returned to an LLM agent so it can correct its SQL."""

    def __init__(self, message: str, *, sql: str | None = None, code: int | None = None) -> None:
        super().__init__(message)
        self.sql = sql
        self.code = code


class SearchError(ChaiError):
    """Invalid vector search request (empty/zero/NaN vector, bad column, ...)."""


class DimensionMismatchError(SearchError):
    """Query vector dimension differs from the stored embeddings."""

    def __init__(self, expected: int, got: int) -> None:
        super().__init__(f"query vector has dimension {got}, table embeddings have {expected}")
        self.expected = expected
        self.got = got


class IngestError(ChaiError):
    """An insert chunk failed part-way through ``ingest``.

    Ingest is not atomic across chunks: ``rows_written`` rows from earlier chunks are
    already in the table. The original error is available as ``__cause__``.
    """

    def __init__(self, message: str, *, table: str, rows_written: int) -> None:
        super().__init__(message)
        self.table = table
        self.rows_written = rows_written
