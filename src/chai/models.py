"""Public result types. All frozen, all free of driver types."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

# What a query result value may be after coercion: plain JSON.
JSONValue = None | bool | int | float | str | list[Any] | dict[str, Any]


class Severity(str, Enum):
    INFO = "info"  # lossless choice the caller may still want to know about
    WARNING = "warning"  # potentially lossy / surprising choice


@dataclass(frozen=True)
class InferenceDecision:
    """One decision the SDK made on the caller's behalf during inference."""

    column: str
    chosen_type: str  # rendered ClickHouse type
    observed: tuple[str, ...]  # python type names seen in this column
    reason: str
    severity: Severity = Severity.INFO


@dataclass(frozen=True)
class RowError:
    index: int  # position in the input batch
    column: str | None
    message: str
    value_repr: str | None = None


_SUMMARY_MAX_REJECTED = 5


@dataclass(frozen=True)
class IngestReport:
    table: str
    created_table: bool
    rows_received: int
    rows_written: int
    schema: dict[str, str]  # column -> ClickHouse type
    decisions: tuple[InferenceDecision, ...] = ()
    rejected: tuple[RowError, ...] = ()

    @property
    def warnings(self) -> tuple[InferenceDecision, ...]:
        return tuple(d for d in self.decisions if d.severity is Severity.WARNING)

    def summary(self) -> str:
        """Compact, deterministic, multi-line text for logs or an LLM.

        Line 1 says what landed; then the schema, the WARNING decisions (``- column: reason``)
        and up to five rejected-row errors (``- row 5, col x: message``).
        """
        word = "row" if self.rows_received == 1 else "rows"
        head = f"Wrote {self.rows_written} of {self.rows_received} {word} to `{self.table}`"
        lines = [head + (" (table created)." if self.created_table else ".")]
        if self.schema:
            lines.append("Schema: " + ", ".join(f"{c} {t}" for c, t in self.schema.items()))
        if self.warnings:
            lines.append("Warnings:")
            lines.extend(f"- {d.column}: {d.reason}" for d in self.warnings)
        if self.rejected:
            n_rows = len({e.index for e in self.rejected})
            lines.append(f"Rejected {n_rows} {'row' if n_rows == 1 else 'rows'}:")
            for e in self.rejected[:_SUMMARY_MAX_REJECTED]:
                where = f"row {e.index}" + (f", col {e.column}" if e.column else "")
                lines.append(f"- {where}: {e.message}")
            if len(self.rejected) > _SUMMARY_MAX_REJECTED:
                lines.append(f"... and {len(self.rejected) - _SUMMARY_MAX_REJECTED} more")
        return "\n".join(lines)


@dataclass(frozen=True)
class ColumnMeta:
    name: str
    clickhouse_type: str
    # "string" | "integer" | "number" | "boolean" | "array" | "object" | "null": the JSON type
    # the *cells* of this column actually have after coercion (not the ClickHouse type).
    json_type: str
    note: str | None = None  # e.g. "Int64 values outside ±2^53 returned as strings"


@dataclass(frozen=True)
class QueryResult:
    columns: tuple[ColumnMeta, ...]
    rows: list[dict[str, JSONValue]]
    row_count: int  # len(rows): rows actually returned, not rows that matched
    truncated: bool = False
    truncation_reason: str | None = None  # "max_rows" | "max_tokens"
    notes: tuple[str, ...] = ()  # coercions applied (NaN -> null, vectors elided, ...)
    # read_rows, read_bytes, elapsed_ms, query_id
    stats: dict[str, Any] = field(default_factory=dict)

    def to_records(self) -> list[dict[str, JSONValue]]:
        """The rows as a plain ``list[dict]`` (JSON-safe values only)."""
        return self.rows

    def to_json(self) -> str:
        """Deterministic JSON: columns, rows, row_count, truncated, truncation_reason, notes."""
        columns: list[dict[str, str]] = []
        for c in self.columns:
            col = {"name": c.name, "type": c.clickhouse_type, "json_type": c.json_type}
            if c.note:
                col["note"] = c.note
            columns.append(col)
        payload = {
            "columns": columns,
            "rows": self.rows,
            "row_count": self.row_count,
            "truncated": self.truncated,
            "truncation_reason": self.truncation_reason,
            "notes": list(self.notes),
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)

    def to_markdown(self) -> str:
        """GitHub-flavoured markdown table. ``|`` and newlines in cells are escaped."""
        if not self.columns:
            return "_(no rows)_"
        names = [c.name for c in self.columns]
        lines = [
            "| " + " | ".join(_md_escape(n) for n in names) + " |",
            "| " + " | ".join("---" for _ in names) + " |",
        ]
        if not self.rows:
            return "\n".join(lines) + "\n\n_(no rows)_"
        for row in self.rows:
            lines.append("| " + " | ".join(_md_cell(row.get(n)) for n in names) + " |")
        return "\n".join(lines)

    def to_llm_context(self) -> str:
        """Header line (row count, truncation, columns), note bullets, then the table.

        Made to be pasted straight into a prompt: truncation is stated explicitly so a model
        never mistakes a partial result for a complete one.
        """
        header = f"{self.row_count} row{'' if self.row_count == 1 else 's'}"
        if self.truncated:
            header += f" (truncated: {self.truncation_reason or 'limit'} \u2014 more rows exist)"
        if self.columns:
            cols = ", ".join(f"{c.name} {c.clickhouse_type}" for c in self.columns)
            header += f" \u00b7 columns: {cols}"
        parts = [header, *(f"- {n}" for n in self.notes)]
        return "\n".join(parts) + "\n\n" + self.to_markdown()


def _md_escape(text: str) -> str:
    text = text.replace("|", "\\|")
    return text.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")


def _md_cell(value: JSONValue) -> str:
    if value is None:
        return "null"
    if isinstance(value, str):
        return _md_escape(value)
    return _md_escape(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str))


@dataclass(frozen=True)
class SearchHit:
    score: float  # cosine similarity in [-1, 1]; higher is closer
    record: dict[str, JSONValue]


@dataclass(frozen=True)
class SearchResult:
    table: str
    hits: tuple[SearchHit, ...]
    dimension: int
    metric: str = "cosine"
    notes: tuple[str, ...] = ()  # coercions applied to the records, empty-table remark, ...
