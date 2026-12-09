"""Error wrapping in transport.py: concise QueryError messages, codes, ``__cause__``."""

from __future__ import annotations

import types
from typing import Any

import pytest

from chai.errors import QueryError
from chai.transport import (
    ClickHouseConnectTransport,
    _decode_utf8,
    _error_code,
    _error_message,
    _query_error,
)

SERVER = (
    "Code: 62. DB::Exception: Syntax error: failed at position 8 ('FRM') (line 1, col 8): "
    "FRM t. Expected one of: FROM. (SYNTAX_ERROR)"
)


class DriverError(Exception):
    """Stand-in for clickhouse_connect's DatabaseError (has ``code``)."""

    def __init__(self, msg: str, code: Any = None) -> None:
        super().__init__(msg)
        self.code = code


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # what clickhouse-connect really produces
        (
            "Received ClickHouse exception, code: 62, server response: "
            f"{SERVER} (version 24.8.4.13 (official build)) (for url http://localhost:8123)",
            SERVER,
        ),
        # version trailer only
        (f"{SERVER} (version 25.1.2.3)", SERVER),
        # Altinity-style version
        (f"{SERVER} (version 22.8.15.25.altinitystable)", SERVER),
        # stack trace after the message
        (
            f"{SERVER} (version 24.8.4.13)\n\n0. DB::Exception::Exception() @ 0x000\n"
            "1. DB::foo() @ 0x111\nStack trace:\n\n0. bar\n",
            SERVER,
        ),
        # newlines inside the message collapse
        (
            "Code: 60. DB::Exception: Unknown table\n  expression identifier 'x'. (UNKNOWN_TABLE)",
            "Code: 60. DB::Exception: Unknown table expression identifier 'x'. (UNKNOWN_TABLE)",
        ),
        # nothing to extract: message is kept, only noise trimmed
        (
            "HTTPConnectionPool: connection reset (for url http://h:8123)",
            "HTTPConnectionPool: connection reset",
        ),
    ],
)
def test_error_message_extraction(raw: str, expected: str) -> None:
    assert _error_message(DriverError(raw)) == expected


def test_syntax_error_grammar_dump_and_driver_format_suffix_are_removed() -> None:
    grammar = ", ".join(f"STATEMENT {i}" for i in range(80))
    raw = (
        "Received ClickHouse exception, code: 62, server response: Code: 62. DB::Exception: "
        "Syntax error: failed at position 1 (SELEC) (line 1, col 1): SELEC 1\n FORMAT Native. "
        f"Expected one of: Query, {grammar}. (SYNTAX_ERROR) (version 25.8.1.1 (official build)) "
        "(for url http://localhost:8123)"
    )
    assert _error_message(DriverError(raw)) == (
        "Code: 62. DB::Exception: Syntax error: failed at position 1 (SELEC) "
        "(line 1, col 1): SELEC 1. (SYNTAX_ERROR)"
    )


def test_format_suffix_is_removed_from_the_echoed_scope() -> None:
    raw = (
        "Code: 47. DB::Exception: Unknown expression or function identifier `FORMAT` in scope "
        "SELECT 1 +\n FORMAT AS Native. (UNKNOWN_IDENTIFIER)"
    )
    assert _error_message(DriverError(raw)).endswith("in scope SELECT 1 +. (UNKNOWN_IDENTIFIER)")


def test_error_message_is_capped() -> None:
    msg = _error_message(DriverError("Code: 1. DB::Exception: " + "x" * 5000))
    assert len(msg) == 1000
    assert msg.endswith("…")


def test_error_message_empty_falls_back_to_type_name() -> None:
    assert _error_message(RuntimeError()) == "RuntimeError"


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (DriverError("whatever", code=62), 62),  # structured attribute wins
        (DriverError(f"{SERVER} (version 24.8)", code=None), 62),  # parsed from text
        (DriverError("Received ClickHouse exception, code: 81, server response: x"), 81),
        (DriverError("no code here"), None),
        (DriverError("Code: 60. DB::Exception: x", code="60"), 60),  # non-int attr -> parse
        (DriverError("Code: 60. DB::Exception: x", code=True), 60),  # bool is not a code
        (ValueError("boom"), None),
    ],
)
def test_error_code(exc: BaseException, code: int | None) -> None:
    assert _error_code(exc) == code


def test_query_error_keeps_sql_code_and_cause() -> None:
    cause = DriverError(f"Received ClickHouse exception, code: 62, server response: {SERVER}")
    err = _query_error(cause, "SELEC 1")
    assert isinstance(err, QueryError)
    assert err.sql == "SELEC 1"
    assert err.code == 62
    assert str(err) == SERVER
    # the transport raises it with ``from exc``
    with pytest.raises(QueryError) as info:
        try:
            raise cause
        except Exception as exc:
            raise _query_error(exc, "SELEC 1") from exc
    assert info.value.__cause__ is cause


class _BoomClient:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def create_query_context(self, *a: Any, **k: Any) -> Any:
        return types.SimpleNamespace(is_command=False)

    def query(self, *a: Any, **k: Any) -> Any:
        raise self.exc

    def command(self, *a: Any, **k: Any) -> Any:
        raise self.exc

    def insert(self, *a: Any, **k: Any) -> Any:
        raise self.exc


@pytest.mark.parametrize("method", ["query", "command", "insert"])
def test_transport_methods_wrap_driver_errors(method: str) -> None:
    cause = DriverError(f"{SERVER} (version 24.8.4.13)", code=62)
    transport = ClickHouseConnectTransport.__new__(ClickHouseConnectTransport)
    transport._client = _BoomClient(cause)  # type: ignore[attr-defined]
    with pytest.raises(QueryError) as info:
        if method == "query":
            transport.query("SELEC 1")
        elif method == "command":
            transport.command("SELEC 1")
        else:
            transport.insert("t", [[1]], ["a"], ["Int64"])
    assert info.value.code == 62
    assert str(info.value) == SERVER
    assert info.value.__cause__ is cause


class _OkClient:
    """Driver stand-in that returns canned results and records how it was called."""

    def __init__(self, *, is_command: bool = False, rows: Any = (), types_: Any = ()) -> None:
        self.is_command = is_command
        self.rows = list(rows)
        self.types_ = list(types_)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def create_query_context(self, **k: Any) -> Any:
        return types.SimpleNamespace(is_command=self.is_command)

    def command(self, sql: str, **k: Any) -> Any:
        self.calls.append(("command", k))
        return None

    def query(self, sql: str, **k: Any) -> Any:
        self.calls.append(("query", k))
        names = [f"c{i}" for i in range(len(self.types_))]
        return types.SimpleNamespace(
            column_names=names,
            column_types=[types.SimpleNamespace(name=t) for t in self.types_],
            result_rows=self.rows,
            summary={"read_rows": "1"},
        )


def _transport(client: Any) -> ClickHouseConnectTransport:
    transport = ClickHouseConnectTransport.__new__(ClickHouseConnectTransport)
    transport._client = client  # type: ignore[attr-defined]
    return transport


def test_commands_go_through_command_and_return_an_empty_result() -> None:
    """The driver's query() would return its execution summary as a one-row result set."""
    client = _OkClient(is_command=True)
    raw = _transport(client).query("CREATE TABLE t (a Int8) ENGINE = Memory", None, {"x": 1})
    assert raw.rows == [] and raw.column_names == ()
    assert [name for name, _ in client.calls] == ["command"]


def test_queries_ask_the_driver_for_string_bytes() -> None:
    client = _OkClient(rows=[("ok", 1)], types_=["String", "Int8"])
    _transport(client).query("SELECT 1")
    ((_, kwargs),) = client.calls
    assert kwargs["query_formats"] == {"String": "bytes"}


def test_undecodable_strings_stay_bytes_and_valid_ones_are_decoded() -> None:
    client = _OkClient(
        rows=[(b"h\xc3\xa9", b"\xff\x00", 7, [b"a", b"\xfe"], {b"k": b"v"})],
        types_=["String", "String", "Int8", "Array(String)", "Map(String, String)"],
    )
    (row,) = _transport(client).query("SELECT 1").rows
    assert row == ("h\u00e9", b"\xff\x00", 7, ["a", b"\xfe"], {"k": "v"})


def test_non_string_columns_are_not_touched() -> None:
    client = _OkClient(rows=[(b"\xff", [b"x"])], types_=["Int8", "Array(UInt8)"])
    (row,) = _transport(client).query("SELECT 1").rows
    assert row == (b"\xff", [b"x"])


def test_decode_utf8_keeps_container_types() -> None:
    assert _decode_utf8((b"a", [b"b"])) == ("a", ["b"])
    assert _decode_utf8(None) is None
