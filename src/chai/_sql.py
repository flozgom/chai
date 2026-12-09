"""SQL helpers. Identifiers are validated + quoted; values are never interpolated
(they are always bound as server-side ``{name:Type}`` parameters)."""

from __future__ import annotations

import re

from chai.errors import InvalidIdentifierError

# Deliberately stricter than ClickHouse allows: predictable names are worth more
# than supporting exotic ones, and it makes injection via identifiers impossible.
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,254}$")


def validate_identifier(name: str) -> str:
    if not isinstance(name, str) or not _IDENTIFIER_RE.fullmatch(name):
        raise InvalidIdentifierError(
            f"invalid identifier {name!r}: use letters, digits and underscores, "
            "starting with a letter or underscore"
        )
    return name


def quote_identifier(name: str) -> str:
    """Validate a single identifier and return it backtick-quoted."""
    return f"`{validate_identifier(name)}`"


def check_table_name(name: str) -> str:
    """Reject a non-string table name with a ``ChaiError`` before anything calls ``.split``."""
    if not isinstance(name, str):
        raise InvalidIdentifierError(
            f"invalid table name {name!r}: expected a str, got {type(name).__name__}"
        )
    return name


def quote_table(name: str) -> str:
    """Quote ``table`` or ``database.table``."""
    parts = check_table_name(name).split(".")
    if len(parts) > 2:
        raise InvalidIdentifierError(f"invalid table name {name!r}")
    return ".".join(quote_identifier(p) for p in parts)
