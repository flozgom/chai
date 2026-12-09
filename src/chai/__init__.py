"""chai: a lightweight ClickHouse SDK for AI data applications."""

from __future__ import annotations

import logging

from chai.client import Client
from chai.config import ClientConfig
from chai.errors import (
    ChaiError,
    ClickHouseConnectionError,
    ConfigurationError,
    DimensionMismatchError,
    IngestError,
    InvalidIdentifierError,
    QueryError,
    RecordValidationError,
    SchemaInferenceError,
    SchemaMismatchError,
    SearchError,
)
from chai.models import (
    ColumnMeta,
    InferenceDecision,
    IngestReport,
    QueryResult,
    RowError,
    SearchHit,
    SearchResult,
    Severity,
)

logging.getLogger(__name__).addHandler(logging.NullHandler())

__version__ = "0.1.0"

__all__ = [
    "ChaiError",
    "ClickHouseConnectionError",
    "Client",
    "ClientConfig",
    "ColumnMeta",
    "ConfigurationError",
    "DimensionMismatchError",
    "InferenceDecision",
    "IngestError",
    "IngestReport",
    "InvalidIdentifierError",
    "QueryError",
    "QueryResult",
    "RecordValidationError",
    "RowError",
    "SchemaInferenceError",
    "SchemaMismatchError",
    "SearchError",
    "SearchHit",
    "SearchResult",
    "Severity",
]
