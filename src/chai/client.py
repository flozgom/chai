"""``Client``: the single entry point. Thin facade over ingest/query/search."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from types import TracebackType
from typing import Any

from chai import ingest as _ingest
from chai import query as _query
from chai import search as _search
from chai.config import ClientConfig
from chai.models import IngestReport, QueryResult, SearchResult
from chai.schema.inference import OnConflict
from chai.transport import ClickHouseConnectTransport, LoggingTransport, Transport


class Client:
    """Usage::

    with Client.from_env() as ch:
        report = ch.ingest("docs", records)
        result = ch.query("SELECT count() FROM docs")
        hits = ch.search("docs", query_vector, k=5)
    """

    def __init__(
        self,
        config: ClientConfig | None = None,
        *,
        transport: Transport | None = None,
    ) -> None:
        self.config = config or ClientConfig()
        # Every statement goes through LoggingTransport: query_id + DEBUG trail (spec: Logging).
        self._transport = LoggingTransport(transport or ClickHouseConnectTransport(self.config))

    @classmethod
    def from_env(cls) -> Client:
        return cls(ClientConfig.from_env())

    # -- operations -----------------------------------------------------------------

    def ingest(
        self,
        table: str,
        records: Iterable[Mapping[str, Any]],
        *,
        on_conflict: OnConflict = "widen",
        on_invalid: _ingest.OnInvalid = "raise",
        extra_columns: _ingest.ExtraColumns = "error",
        order_by: Sequence[str] = (),
        batch_size: int = 10_000,
    ) -> IngestReport:
        """Infer (or load) a schema, validate ``records`` and insert them.

        New table: schema is inferred, records are validated, then ``CREATE TABLE`` (nothing is
        created if the batch is rejected). Existing table: never altered; records are
        validated against its schema. ``on_invalid="raise"`` (default) rejects the whole batch
        with every bad row listed; ``"skip"`` writes the valid rows and reports the rest in
        ``report.rejected``. ``extra_columns`` handles record keys the table lacks (``"error"``
        or ``"ignore"``). Inserts run in chunks of ``batch_size``; a failed chunk raises
        ``IngestError`` (earlier chunks stay written). Every non-obvious choice is in
        ``report.decisions``.
        """
        return _ingest.ingest(
            self._transport,
            table,
            records,
            on_conflict=on_conflict,
            on_invalid=on_invalid,
            extra_columns=extra_columns,
            order_by=order_by,
            batch_size=batch_size,
        )

    def query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        max_rows: int = _query.DEFAULT_MAX_ROWS,
        max_tokens: int | None = None,
        token_counter: _query.TokenCounter = _query.estimate_tokens,
        readonly: bool = True,
        vector_mode: _query.VectorMode = "elide",
        max_cell_chars: int | None = _query.DEFAULT_MAX_CELL_CHARS,
    ) -> QueryResult:
        """Run ``sql`` and return a bounded, JSON-safe ``QueryResult``.

        Bind values with ``{name:Type}`` placeholders and ``params``, never by string
        formatting. ``max_rows`` / ``max_tokens`` cap the result (``result.truncated`` says
        whether they bit); ``max_cell_chars`` cuts long strings (``None`` disables);
        ``readonly=True`` (default) makes the server reject writes and DDL;
        ``vector_mode="elide"`` replaces float arrays longer than 32 with ``"<vector dim=N>"``.
        Raises ``ValueError`` for bad arguments and ``QueryError`` for ClickHouse errors.
        """
        return _query.run_query(
            self._transport,
            sql,
            params,
            max_rows=max_rows,
            max_tokens=max_tokens,
            token_counter=token_counter,
            readonly=readonly,
            vector_mode=vector_mode,
            max_cell_chars=max_cell_chars,
        )

    def search(
        self,
        table: str,
        vector: Sequence[float],
        *,
        k: int = 10,
        embedding_column: str = "embedding",
        columns: Sequence[str] | None = None,
        filters: Mapping[str, Any] | None = None,
        vector_mode: _query.VectorMode = "elide",
    ) -> SearchResult:
        """Top-``k`` rows by cosine similarity to ``vector`` (exact scan, ``score = 1 - distance``).

        ``filters`` is ``{column: value}`` (equality; a list means "any of"; ``None`` means
        NULL), always bound as parameters. ``columns=None`` returns every column except the
        embedding. Raises ``ValueError`` for a bad ``k``, ``SearchError`` for an unusable
        vector / table / column / filter and ``DimensionMismatchError`` for a wrong-length
        vector.
        """
        return _search.search(
            self._transport,
            table,
            vector,
            k=k,
            embedding_column=embedding_column,
            columns=columns,
            filters=filters,
            vector_mode=vector_mode,
        )

    def drop_table(self, table: str, *, if_exists: bool = True) -> None:
        """``DROP TABLE [IF EXISTS] table``. The name is validated and quoted.

        Raises ``InvalidIdentifierError`` for a bad name and ``QueryError`` if ClickHouse
        refuses (e.g. the table does not exist and ``if_exists=False``).
        """
        _ingest.drop_table(self._transport, table, if_exists=if_exists)

    # -- lifecycle ------------------------------------------------------------------

    def close(self) -> None:
        self._transport.close()

    def __enter__(self) -> Client:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
