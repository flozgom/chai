from __future__ import annotations

import pytest

from chai import Client, QueryError

pytestmark = pytest.mark.integration


def test_server_reachable(live_client: Client) -> None:
    raw = live_client._transport.query("SELECT 1 AS one, version() AS v")
    assert raw.column_names == ("one", "v")
    assert raw.rows[0][0] == 1


def test_server_errors_are_wrapped(live_client: Client) -> None:
    with pytest.raises(QueryError) as info:
        live_client._transport.query("SELECT * FROM definitely_missing_table")
    assert info.value.code == 60  # UNKNOWN_TABLE
