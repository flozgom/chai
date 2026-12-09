"""I/O seam. The rest of the SDK only talks to a ``Transport``, so all SDK logic
is unit-testable with an in-memory fake, while the real implementation stays a
thin, dumb wrapper over ``clickhouse-connect``."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from chai.config import ClientConfig
from chai.errors import ClickHouseConnectionError, QueryError


@dataclass(frozen=True)
class RawResult:
    """Driver-agnostic query result: native Python values, not yet coerced."""

    column_names: tuple[str, ...]
    column_types: tuple[str, ...]  # ClickHouse type names, e.g. "Nullable(Int64)"
    rows: list[tuple[Any, ...]]
    summary: Mapping[str, Any] = field(default_factory=dict)  # read_rows, elapsed, ...


class Transport(Protocol):
    def command(
        self, sql: str, params: Mapping[str, Any] | None = None
    ) -> None: ...  # DDL / statements without a result set

    def query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> RawResult: ...

    def insert(
        self,
        table: str,
        rows: Sequence[Sequence[Any]],
        column_names: Sequence[str],
        column_types: Sequence[str],
    ) -> None: ...

    def close(self) -> None: ...


_CODE_RE = re.compile(r"\bcode:\s*(\d+)", re.IGNORECASE)
_SERVER_EXC_RE = re.compile(r"Code:\s*\d+\.\s*DB::Exception:.*", re.DOTALL)
_STACK_RE = re.compile(r"\s*Stack trace:.*", re.DOTALL)
_VERSION_RE = re.compile(r"\s*\(version\s+(?:[^()]|\([^()]*\))*\)")
_URL_RE = re.compile(r"\s*\(for url [^)]*\)")
# A syntax error at the start of a statement lists every statement the parser could have begun
# with (~2 kB of grammar). Short lists ("Expected one of: FROM") are useful and kept.
_EXPECTED_MAX_CHARS = 200
_EXPECTED_RE = re.compile(r"\s*Expected one of:.*?(?=\s*\([A-Z][A-Z_0-9]*\)\s*$|$)", re.DOTALL)
# The driver appends "FORMAT Native" to every query; it shows up in the server's echo of the SQL.
_FORMAT_RE = re.compile(r"\s+FORMAT\s+(?:AS\s+)?Native\b")
_MAX_MESSAGE_CHARS = 1000


def _error_code(exc: BaseException) -> int | None:
    """The ClickHouse error code: the driver's ``code`` attribute, else parsed from the text."""
    code = getattr(exc, "code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    match = _CODE_RE.search(str(exc))
    return int(match.group(1)) if match else None


def _drop_long_expected(match: re.Match[str]) -> str:
    return "" if len(match.group(0)) > _EXPECTED_MAX_CHARS else match.group(0)


def _error_message(exc: BaseException) -> str:
    """Concise, agent-friendly text: ``Code: 62. DB::Exception: <what went wrong> (NAME)``.

    clickhouse-connect wraps the server text in HTTP noise ("Received ClickHouse exception,
    code: 62, server response: ... (version 24.8 ...) (for url http://...)") and the server may
    append a C++ stack trace. None of that helps someone fixing their SQL.
    """
    text = str(exc).strip() or type(exc).__name__
    match = _SERVER_EXC_RE.search(text)
    if match:
        text = match.group(0)
    # The server appends "(version X)" after the message; anything after that (or after a
    # "Stack trace:" marker) is C++ frames and URLs, not information for the caller.
    for noise in (_VERSION_RE, _STACK_RE):
        cut = noise.search(text)
        if cut:
            text = text[: cut.start()]
    text = _URL_RE.sub("", text)
    text = " ".join(text.split())
    text = _EXPECTED_RE.sub(_drop_long_expected, text)
    text = _FORMAT_RE.sub("", text)
    if len(text) > _MAX_MESSAGE_CHARS:
        text = text[: _MAX_MESSAGE_CHARS - 1] + "\u2026"
    return text


def _decode_utf8(value: Any) -> Any:
    """``bytes`` -> ``str`` when valid UTF-8 (recursing into arrays, tuples and maps); invalid
    sequences stay ``bytes`` so the caller can tell binary data from text."""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value
    if isinstance(value, (list, tuple)):
        return type(value)(_decode_utf8(v) for v in value)
    if isinstance(value, dict):
        return {_decode_utf8(k): _decode_utf8(v) for k, v in value.items()}
    return value


def _query_error(exc: BaseException, sql: str) -> QueryError:
    return QueryError(_error_message(exc), sql=sql, code=_error_code(exc))


class ClickHouseConnectTransport:
    """``Transport`` backed by the official ``clickhouse-connect`` HTTP client."""

    def __init__(self, config: ClientConfig) -> None:
        import clickhouse_connect
        from clickhouse_connect.driver.exceptions import OperationalError

        try:
            self._client = clickhouse_connect.get_client(
                host=config.host,
                port=config.port,
                username=config.username,
                password=config.password,
                database=config.database,
                secure=config.secure,
                connect_timeout=config.connect_timeout_s,
                send_receive_timeout=config.query_timeout_s,
            )
        except OperationalError as exc:
            raise ClickHouseConnectionError(
                f"cannot connect to ClickHouse at {config.host}:{config.port}: {exc}"
            ) from exc
        except Exception as exc:  # auth failures surface as DatabaseError
            raise ClickHouseConnectionError(str(exc)) from exc

    def command(self, sql: str, params: Mapping[str, Any] | None = None) -> None:
        try:
            self._client.command(sql, parameters=dict(params or {}))
        except Exception as exc:
            raise _query_error(exc, sql) from exc

    def query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> RawResult:
        try:
            if self._is_command(sql, params, settings):
                # DDL / SET / KILL ...: the driver's query() would hand back its own execution
                # summary dressed up as a result set (a bogus row of read_rows/elapsed_ns/...).
                self._client.command(
                    sql, parameters=dict(params or {}), settings=dict(settings or {})
                )
                return RawResult(column_names=(), column_types=(), rows=[])
            # The driver silently turns undecodable String values into a hex string, which
            # is indistinguishable from text. Ask for bytes and decode here (see _decode_utf8).
            res = self._client.query(
                sql,
                parameters=dict(params or {}),
                settings=dict(settings or {}),
                query_formats={"String": "bytes"},
            )
        except Exception as exc:
            raise _query_error(exc, sql) from exc
        types = tuple(t.name for t in res.column_types)
        text_cols = [i for i, t in enumerate(types) if "String" in t]
        rows = [tuple(r) for r in res.result_rows]
        if text_cols:
            rows = [
                tuple(_decode_utf8(v) if i in text_cols else v for i, v in enumerate(r))
                for r in rows
            ]
        return RawResult(
            column_names=tuple(res.column_names),
            column_types=types,
            rows=rows,
            summary=dict(res.summary or {}),
        )

    def _is_command(
        self, sql: str, params: Mapping[str, Any] | None, settings: Mapping[str, Any] | None
    ) -> bool:
        ctx = self._client.create_query_context(
            query=sql, parameters=dict(params or {}), settings=dict(settings or {})
        )
        return bool(ctx.is_command)

    def insert(
        self,
        table: str,
        rows: Sequence[Sequence[Any]],
        column_names: Sequence[str],
        column_types: Sequence[str],
    ) -> None:
        from clickhouse_connect.datatypes.registry import get_from_name

        try:
            self._client.insert(
                table,
                [list(r) for r in rows],
                column_names=list(column_names),
                column_types=[get_from_name(t) for t in column_types],
            )
        except Exception as exc:
            raise _query_error(exc, f"INSERT INTO {table}") from exc

    def close(self) -> None:
        self._client.close()
