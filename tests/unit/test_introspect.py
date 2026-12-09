from __future__ import annotations

import pytest

from chai._introspect import describe_table, split_table
from chai.errors import InvalidIdentifierError
from chai.transport import RawResult


def test_describe_missing_table_returns_none(fake) -> None:  # type: ignore[no-untyped-def]
    assert describe_table(fake, "nope") is None
    call = fake.of("query")[0]
    assert "currentDatabase()" in call.sql
    assert call.params == {"table": "nope"}


def test_describe_table_with_database(fake) -> None:  # type: ignore[no-untyped-def]
    fake.respond(
        "system.columns",
        RawResult(
            ("name", "type", "default_kind"),
            ("String", "String", "String"),
            [("id", "Int64", ""), ("total", "Float64", "MATERIALIZED")],
        ),
    )
    cols = describe_table(fake, "db.t")
    assert cols is not None
    assert [c.name for c in cols] == ["id", "total"]
    assert cols[0].insertable and not cols[1].insertable
    assert fake.of("query")[0].params == {"table": "t", "database": "db"}


@pytest.mark.parametrize("bad", ["a.b.c", "t; DROP", ""])
def test_split_table_rejects_bad_names(bad: str) -> None:
    with pytest.raises(InvalidIdentifierError):
        split_table(bad)
