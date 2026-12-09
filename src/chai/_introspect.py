"""Table introspection via ``system.columns``. Shared by ingest and search."""

from __future__ import annotations

from dataclasses import dataclass

from chai._sql import check_table_name, validate_identifier
from chai.errors import InvalidIdentifierError
from chai.transport import Transport


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    type: str  # ClickHouse type as reported by the server, e.g. "Nullable(Int64)"
    default_kind: str  # "" | "DEFAULT" | "MATERIALIZED" | "ALIAS" | "EPHEMERAL"

    @property
    def insertable(self) -> bool:
        """MATERIALIZED / ALIAS columns are computed and cannot be inserted into."""
        return self.default_kind not in {"MATERIALIZED", "ALIAS"}

    @property
    def has_default(self) -> bool:
        return self.default_kind in {"DEFAULT", "MATERIALIZED", "ALIAS", "EPHEMERAL"}


def split_table(table: str) -> tuple[str | None, str]:
    """``"db.t"`` -> ``("db", "t")``; ``"t"`` -> ``(None, "t")``. Validates both parts."""
    parts = check_table_name(table).split(".")
    if len(parts) == 1:
        return None, validate_identifier(parts[0])
    if len(parts) == 2:
        return validate_identifier(parts[0]), validate_identifier(parts[1])
    raise InvalidIdentifierError(f"invalid table name {table!r}")


def describe_table(transport: Transport, table: str) -> list[ColumnInfo] | None:
    """Columns of ``table`` in declaration order, or ``None`` if it does not exist."""
    database, name = split_table(table)
    db_expr = "{database:String}" if database else "currentDatabase()"
    sql = (
        "SELECT name, type, default_kind FROM system.columns "
        f"WHERE database = {db_expr} AND table = {{table:String}} ORDER BY position"
    )
    params: dict[str, str] = {"table": name}
    if database:
        params["database"] = database
    raw = transport.query(sql, params)
    if not raw.rows:
        return None
    return [ColumnInfo(str(r[0]), str(r[1]), str(r[2])) for r in raw.rows]
