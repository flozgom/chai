from __future__ import annotations

import os
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from chai import Client, ClientConfig
from chai.transport import RawResult


@dataclass
class Call:
    method: str
    sql: str | None = None
    params: Mapping[str, Any] | None = None
    settings: Mapping[str, Any] | None = None
    table: str | None = None
    rows: list[tuple[Any, ...]] | None = None
    column_names: tuple[str, ...] | None = None
    column_types: tuple[str, ...] | None = None
    query_id: str | None = None  # set by LoggingTransport; kept out of `settings`


def _split_query_id(
    settings: Mapping[str, Any] | None,
) -> tuple[Mapping[str, Any] | None, str | None]:
    """``LoggingTransport`` adds a ``query_id`` to every call's settings. Record it separately,
    so ``Call.settings`` keeps meaning "the settings the SDK chose" (None if it chose none)."""
    if settings is None or "query_id" not in settings:
        return settings, None
    rest = {k: v for k, v in settings.items() if k != "query_id"}
    return (rest or None), str(settings["query_id"])


@dataclass
class FakeTransport:
    """In-memory ``Transport``. Queue results with ``respond``; inspect ``calls``.

    Matching is by substring of the SQL so tests stay readable, e.g.
    ``fake.respond("system.columns", RawResult(...))``.
    """

    responses: list[tuple[str, RawResult]] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    closed: bool = False

    def respond(self, sql_contains: str, result: RawResult) -> None:
        self.responses.append((sql_contains, result))

    def command(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> None:
        settings, qid = _split_query_id(settings)
        self.calls.append(Call("command", sql=sql, params=params, settings=settings, query_id=qid))

    def query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> RawResult:
        settings, qid = _split_query_id(settings)
        self.calls.append(Call("query", sql=sql, params=params, settings=settings, query_id=qid))
        for i, (needle, result) in enumerate(self.responses):
            if needle in sql:
                del self.responses[i]
                return result
        return RawResult(column_names=(), column_types=(), rows=[])

    def insert(
        self,
        table: str,
        rows: Sequence[Sequence[Any]],
        column_names: Sequence[str],
        column_types: Sequence[str],
        settings: Mapping[str, Any] | None = None,
    ) -> None:
        settings, qid = _split_query_id(settings)
        self.calls.append(
            Call(
                "insert",
                settings=settings,
                query_id=qid,
                table=table,
                rows=[tuple(r) for r in rows],
                column_names=tuple(column_names),
                column_types=tuple(column_types),
            )
        )

    def close(self) -> None:
        self.closed = True

    def of(self, method: str) -> list[Call]:
        return [c for c in self.calls if c.method == method]


@pytest.fixture
def fake() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def client(fake: FakeTransport) -> Client:
    return Client(ClientConfig(), transport=fake)


# -- integration -----------------------------------------------------------------------


@pytest.fixture(scope="session")
def live_client() -> Iterator[Client]:
    """Real client against docker compose. Skips (not fails) if unreachable,
    unless CHAI_REQUIRE_CLICKHOUSE=1 (useful in CI)."""
    from chai.errors import ChaiError

    try:
        c = Client.from_env()
        c._transport.query("SELECT 1")
    except ChaiError as exc:
        if os.environ.get("CHAI_REQUIRE_CLICKHOUSE") == "1":
            raise
        pytest.skip(f"ClickHouse not reachable ({exc}); run `docker compose up -d --wait`")
    yield c
    c.close()


@pytest.fixture
def table_name() -> str:
    """Unique table name per test so integration tests never collide."""
    return f"t_{uuid.uuid4().hex[:12]}"
