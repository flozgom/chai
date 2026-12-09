# Spec: search

> **Living spec**: describes how the SDK behaves *now*. Each change edits it in place, and the spec gate reviews that diff. History lives in `docs/intents/`, `docs/plans/` and git.
> Last changed by: [`004-logging`](../plans/004-logging.md) (logging; proposed). Before that, [`003-v1-review-fixes`](../plans/003-v1-review-fixes.md) (R3, N2, N3). Before that, [`001-sdk-v1`](../plans/001-sdk-v1.md): its v1 content was reconstructed after the fact from `docs/PLAN.md` (baseline commit `382eeea`). Statements were consolidated and corrected to match the code as built; the original wording is recoverable with `git show 382eeea:docs/PLAN.md`.
> Covers: `Client.search`.

`client.search(table, vector, *, k=10, embedding_column="embedding", columns=None, filters=None, vector_mode="elide") -> SearchResult`

- **SQL:**
  ```sql
  SELECT <cols>, cosineDistance(<emb>, {q:Array(<elem>)}) AS __chai_distance
  FROM <t>
  WHERE length(<emb>) = {dim:UInt32} AND L2Norm(<emb>) > 0 [AND filters]
  ORDER BY __chai_distance ASC
  LIMIT {k:UInt32}
  ```
  `score = 1 - distance`, clamped to [-1, 1]. Float32/BFloat16 distances are rounded to 7 significant digits. Hits with a non-finite distance (a stored embedding containing NaN/inf) are dropped, with a note.
- **Validation before any I/O:**
  - Empty vector, NaN/inf, or zero norm -> `SearchError`.
  - Elements may be numpy-style scalars (anything with `.tolist()`, e.g. a `list(ndarray)`); they're converted to Python numbers first.
  - `k` must be an int between 1 and 10,000, otherwise `ValueError`.
  - The embedding column must be `Array(Float32|Float64|BFloat16)`.
  - The query vector is bound with the column's element type (BFloat16 -> Float32). On a Float32 column, values outside the Float32 range raise `SearchError`.
  - **Norm in the column's precision** (after introspection, before the probe): ClickHouse squares and sums the elements in the column's float type. If every square underflows to 0 there, the server's distance is `-inf` and every hit would be dropped. If the sum overflows, every distance is `1.0` and the ranking is arbitrary (both measured on 25.8). Either way -> `SearchError` asking the caller to rescale or normalise the vector.
- **Dimension:** checked against one sample row -> `DimensionMismatchError`. An empty table returns an empty result.
- **Excluded rows:** rows with a mismatched-length or zero-norm embedding are excluded in SQL rather than failing the query. The excluded count isn't reported in v1. **Not handled:** a stored embedding whose norm overflows its float type (e.g. `[1e20, 1e20]` in Float32) gets distance `1.0`, so it scores 0 whatever its direction (measured on 25.8; see plan 003, Review log).
- **Unknown names:** unknown `columns` are listed together in one `SearchError`. Unknown `filters` names are reported one at a time (the first one found).
- **`filters`:** equality, bound as parameters. `None` -> `isNull`; a list -> `has(...)`. An empty list, or a `None` inside a list, is a `SearchError`. Filtering on the embedding column is rejected. There's no raw `where=` string. A richer filter DSL is a next step.
- **Hits** reuse `coerce_result`, so they're JSON-safe and vectors are elided. `SearchResult.notes` carries coercion notes.
- **Logging** (architecture spec, "Logging"): `chai.search` DEBUG for the probed dimension, the hit count and rows dropped for a non-finite distance; the two statements are logged by `chai.transport`. The query vector and filter values are never logged; filter column names are.
- **Limitation:** a brute-force scan. It's exact and fine to ~millions of rows. Next step: ClickHouse's vector similarity (HNSW) index, which is approximate.
