"""Tests for the pieces implemented in the scaffold phase."""

from __future__ import annotations

import pytest

import chai
from chai import ClientConfig, ConfigurationError, InvalidIdentifierError
from chai._sql import quote_identifier, quote_table
from chai.schema.types import ColumnType, Kind
from conftest import FakeTransport


def test_public_api_exports() -> None:
    for name in chai.__all__:
        assert hasattr(chai, name), name


def test_client_closes_transport(fake, client) -> None:  # type: ignore[no-untyped-def]
    with client:
        pass
    assert fake.closed


@pytest.mark.parametrize("name", ["docs", "_x", "Table_1"])
def test_quote_identifier_accepts_safe_names(name: str) -> None:
    assert quote_identifier(name) == f"`{name}`"


@pytest.mark.parametrize(
    "name", ["", "1abc", "a-b", "a b", "a`b", "x; DROP TABLE y", "naïve", "a.b"]
)
def test_quote_identifier_rejects_unsafe_names(name: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        quote_identifier(name)


def test_quote_table_with_database() -> None:
    assert quote_table("db.t") == "`db`.`t`"
    with pytest.raises(InvalidIdentifierError):
        quote_table("a.b.c")


@pytest.mark.parametrize(
    ("ct", "expected"),
    [
        (ColumnType(Kind.INT64), "Int64"),
        (ColumnType(Kind.STRING, nullable=True), "Nullable(String)"),
        (ColumnType(Kind.DATETIME), "DateTime64(6, 'UTC')"),
        (ColumnType(Kind.DECIMAL, scale=4), "Decimal(38, 4)"),
        (ColumnType(Kind.ARRAY, element=ColumnType(Kind.FLOAT32)), "Array(Float32)"),
        (
            ColumnType(Kind.ARRAY, element=ColumnType(Kind.STRING, nullable=True)),
            "Array(Nullable(String))",
        ),
    ],
)
def test_column_type_rendering(ct: ColumnType, expected: str) -> None:
    assert ct.to_clickhouse() == expected


def test_array_cannot_be_nullable() -> None:
    arr = ColumnType(Kind.ARRAY, element=ColumnType(Kind.FLOAT32))
    with pytest.raises(ValueError):
        ColumnType(Kind.ARRAY, nullable=True, element=ColumnType(Kind.FLOAT32))
    assert arr.as_nullable() is arr


def test_config_from_env() -> None:
    cfg = ClientConfig.from_env(
        {"CLICKHOUSE_HOST": "ch", "CLICKHOUSE_PORT": "9999", "CLICKHOUSE_SECURE": "true"}
    )
    assert (cfg.host, cfg.port, cfg.secure, cfg.database) == ("ch", 9999, True, "chai")


def test_config_bad_port() -> None:
    with pytest.raises(ConfigurationError):
        ClientConfig.from_env({"CLICKHOUSE_PORT": "abc"})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", True),
        ("true", True),
        (" YES ", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("No", False),
        ("off", False),
        ("", False),
    ],
)
def test_secure_env_values(raw: str, expected: bool) -> None:  # 003 N1
    assert ClientConfig.from_env({"CLICKHOUSE_SECURE": raw}).secure is expected


@pytest.mark.parametrize("raw", ["ture", "2", "enabled", "tls"])
def test_secure_env_unrecognised_value_is_an_error(raw: str) -> None:  # 003 N1: fail closed
    with pytest.raises(ConfigurationError, match="CLICKHOUSE_SECURE"):
        ClientConfig.from_env({"CLICKHOUSE_SECURE": raw})


# L13 (plan 004, Review log): a non-string table name must raise a ChaiError
# (InvalidIdentifierError), not a bare AttributeError from ``.split(".")``.
_NON_STRING_TABLES = [5, None, b"docs", ["docs"], 1.5]


@pytest.mark.parametrize("bad", _NON_STRING_TABLES)
def test_table_helpers_reject_non_string_names(bad: object) -> None:
    from chai._introspect import split_table

    with pytest.raises(InvalidIdentifierError, match="table name"):
        quote_table(bad)  # type: ignore[arg-type]
    with pytest.raises(InvalidIdentifierError, match="table name"):
        split_table(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", _NON_STRING_TABLES)
def test_public_operations_reject_non_string_table_names(
    fake: FakeTransport, client: chai.Client, bad: object
) -> None:
    calls = [
        lambda: client.drop_table(bad),
        lambda: client.ingest(bad, [{"a": 1}]),
        lambda: client.search(bad, [1.0, 2.0]),
    ]
    for call in calls:
        with pytest.raises(InvalidIdentifierError):
            call()
    assert fake.calls == []  # rejected before any I/O
