from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from chai import Client


@pytest.fixture
def tbl(live_client: Client, table_name: str) -> Iterator[str]:
    """A unique table name that is dropped after the test (whether or not it was created)."""
    live_client.drop_table(table_name)
    try:
        yield table_name
    finally:
        live_client.drop_table(table_name)


@pytest.fixture
def second_db(live_client: Client) -> Iterator[str]:
    """A scratch database ``chai_it_<random>``, dropped (with its tables) after the test."""
    name = f"chai_it_{uuid.uuid4().hex[:10]}"
    live_client.query(f"CREATE DATABASE {name}", readonly=False)
    try:
        yield name
    finally:
        live_client.query(f"DROP DATABASE IF EXISTS {name}", readonly=False)
