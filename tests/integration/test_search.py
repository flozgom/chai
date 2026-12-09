"""Search against a real ClickHouse: ranking, scores, filters, bad rows, error handling."""

from __future__ import annotations

import math
import sys
from typing import Any

import pytest

from chai import Client, DimensionMismatchError, QueryError, SearchError

pytestmark = pytest.mark.integration

DIM = 8
# Float32 storage + cosineDistance rounding: scores are only good to ~1e-6.
TOL = 1e-5


def unit(i: int, dim: int = DIM) -> list[float]:
    """The i-th basis vector."""
    return [1.0 if j == i else 0.0 for j in range(dim)]


def between(i: int, j: int, w: float = 0.5, dim: int = DIM) -> list[float]:
    """A unit vector in the plane of basis vectors i and j, closer to ``i`` for w > 0.5."""
    v = [0.0] * dim
    v[i], v[j] = w, 1 - w
    n = math.hypot(*v)
    return [x / n for x in v]


def ddl(client: Client, sql: str) -> None:
    client.query(sql, readonly=False)


def docs() -> list[dict[str, Any]]:
    return [
        {"id": 0, "kind": "a", "embedding": unit(0)},
        {"id": 1, "kind": "a", "embedding": between(0, 1, 0.9)},
        {"id": 2, "kind": "b", "embedding": between(0, 1, 0.5)},
        {"id": 3, "kind": "b", "embedding": unit(1)},
        {"id": 4, "kind": "a", "embedding": [-x for x in unit(0)]},  # opposite of the query
    ]


def ids(result: Any) -> list[int]:
    return [h.record["id"] for h in result.hits]


# -- ranking and scores -------------------------------------------------------------------


def test_nearest_neighbour_first_scores_descending_identical_is_one(
    live_client: Client, tbl: str
) -> None:
    report = live_client.ingest(tbl, docs(), order_by=["id"])
    assert report.schema["embedding"] == "Array(Float32)"

    res = live_client.search(tbl, unit(0), k=5)
    assert ids(res) == [0, 1, 2, 3, 4]
    scores = [h.score for h in res.hits]
    assert scores == sorted(scores, reverse=True)
    assert scores[0] == pytest.approx(1.0, abs=TOL)  # identical vector
    assert scores[3] == pytest.approx(0.0, abs=TOL)  # orthogonal
    assert scores[4] == pytest.approx(-1.0, abs=TOL)  # opposite
    expected_1 = 0.9 / math.hypot(0.9, 0.1)  # cos(angle) against basis vector 0
    assert scores[1] == pytest.approx(expected_1, abs=TOL)
    assert all(-1.0 <= s <= 1.0 for s in scores)
    assert res.dimension == DIM and res.metric == "cosine" and res.table == tbl


def test_k_limits_the_hits_and_hits_exclude_the_embedding_by_default(
    live_client: Client, tbl: str
) -> None:
    live_client.ingest(tbl, docs())
    res = live_client.search(tbl, unit(0), k=2)
    assert ids(res) == [0, 1]
    assert set(res.hits[0].record) == {"id", "kind"}


def test_query_vector_need_not_be_normalised(live_client: Client, tbl: str) -> None:
    live_client.ingest(tbl, docs())
    res = live_client.search(tbl, [x * 1000 for x in unit(0)], k=1)
    assert ids(res) == [0] and res.hits[0].score == pytest.approx(1.0, abs=TOL)


def test_plain_lists_tuples_and_ints_work_without_numpy(live_client: Client, tbl: str) -> None:
    assert "numpy" not in sys.modules
    live_client.ingest(tbl, docs())
    assert ids(live_client.search(tbl, tuple(unit(0)), k=1)) == [0]
    assert ids(live_client.search(tbl, [1, 0, 0, 0, 0, 0, 0, 0], k=1)) == [0]  # ints are fine


def test_float64_embedding_table(live_client: Client, tbl: str) -> None:
    ddl(
        live_client,
        f"CREATE TABLE {tbl} (id Int32, embedding Array(Float64)) ENGINE = MergeTree ORDER BY id",
    )
    live_client.ingest(
        tbl, [{"id": i, "embedding": between(0, 1, w)} for i, w in enumerate((1.0, 0.7, 0.3, 0.0))]
    )
    res = live_client.search(tbl, unit(0), k=4)
    assert ids(res) == [0, 1, 2, 3]
    assert res.hits[0].score == pytest.approx(1.0, abs=1e-12)  # no Float32 rounding noise
    assert res.hits[1].score == pytest.approx(0.7 / math.hypot(0.7, 0.3), abs=1e-12)


def test_bfloat16_embedding_table_is_searchable(live_client: Client, tbl: str) -> None:
    """ClickHouse 25.8 supports Array(BFloat16) and cosineDistance accepts a Float32 query."""
    ddl(
        live_client,
        f"CREATE TABLE {tbl} (id Int32, embedding Array(BFloat16)) ENGINE = MergeTree ORDER BY id",
    )
    live_client.ingest(
        tbl, [{"id": i, "embedding": between(0, 1, w)} for i, w in enumerate((1.0, 0.75, 0.0))]
    )
    res = live_client.search(tbl, unit(0), k=3)
    assert ids(res) == [0, 1, 2]
    assert res.hits[0].score == pytest.approx(1.0, abs=1e-3)  # bfloat16 has ~3 significant digits
    assert res.hits[1].score == pytest.approx(0.75 / math.hypot(0.75, 0.25), abs=1e-2)


def test_explicit_columns_including_the_embedding_are_elided_for_long_vectors(
    live_client: Client, tbl: str
) -> None:
    dim = 64
    live_client.ingest(
        tbl, [{"id": 1, "embedding": unit(3, dim)}, {"id": 2, "embedding": unit(4, dim)}]
    )
    res = live_client.search(tbl, unit(3, dim), k=1, columns=["id", "embedding"])
    assert res.hits[0].record == {"id": 1, "embedding": "<vector dim=64>"}
    assert any("vector" in n for n in res.notes)
    full = live_client.search(tbl, unit(3, dim), k=1, columns=["embedding"], vector_mode="full")
    assert full.hits[0].record["embedding"] == unit(3, dim)


def test_short_embedding_is_returned_as_numbers_when_selected(
    live_client: Client, tbl: str
) -> None:
    live_client.ingest(tbl, docs())
    res = live_client.search(tbl, unit(0), k=1, columns=["id", "embedding"])
    assert res.hits[0].record["embedding"] == unit(0)  # dim 8 <= 32: not elided


def test_columns_subset_and_order(live_client: Client, tbl: str) -> None:
    live_client.ingest(tbl, docs())
    res = live_client.search(tbl, unit(0), k=1, columns=["kind", "id"])
    assert list(res.hits[0].record) == ["kind", "id"]


# -- filters ------------------------------------------------------------------------------


def _filter_table(client: Client, tbl: str) -> None:
    ddl(
        client,
        f"""CREATE TABLE {tbl} (
            id Int32,
            kind LowCardinality(String),
            owner Nullable(String),
            rank Int64,
            embedding Array(Float32)
        ) ENGINE = MergeTree ORDER BY id""",
    )
    rows = [
        (0, "a", "ann", 1, unit(0)),
        (1, "a", None, 2, between(0, 1, 0.9)),
        (2, "b", "bob", 3, between(0, 1, 0.5)),
        (3, "b", None, 1, unit(1)),
        (4, "c", "ann", 2, between(0, 1, 0.1)),
    ]
    client.ingest(
        tbl,
        [dict(zip(("id", "kind", "owner", "rank", "embedding"), r, strict=True)) for r in rows],
    )


def test_scalar_filter_on_low_cardinality_string(live_client: Client, tbl: str) -> None:
    _filter_table(live_client, tbl)
    res = live_client.search(tbl, unit(0), k=10, filters={"kind": "b"})
    assert ids(res) == [2, 3]


def test_list_filter_means_any_of(live_client: Client, tbl: str) -> None:
    _filter_table(live_client, tbl)
    assert ids(live_client.search(tbl, unit(0), k=10, filters={"kind": ["a", "c"]})) == [0, 1, 4]
    assert ids(live_client.search(tbl, unit(0), k=10, filters={"owner": ["ann", "bob"]})) == [
        0,
        2,
        4,
    ]


def test_none_filter_matches_null_in_nullable_column(live_client: Client, tbl: str) -> None:
    _filter_table(live_client, tbl)
    assert ids(live_client.search(tbl, unit(0), k=10, filters={"owner": None})) == [1, 3]
    assert ids(live_client.search(tbl, unit(0), k=10, filters={"owner": "ann"})) == [0, 4]


def test_filters_combine_with_and(live_client: Client, tbl: str) -> None:
    _filter_table(live_client, tbl)
    res = live_client.search(
        tbl, unit(0), k=10, filters={"kind": ["a", "b"], "owner": None, "rank": 2}
    )
    assert ids(res) == [1]
    # Integer column, list of ints.
    assert ids(live_client.search(tbl, unit(0), k=10, filters={"rank": [1, 3]})) == [0, 2, 3]


def test_filter_values_are_bound_not_interpolated(live_client: Client, tbl: str) -> None:
    _filter_table(live_client, tbl)
    nasty = "a' OR 1=1 --"
    assert live_client.search(tbl, unit(0), k=10, filters={"kind": nasty}).hits == ()
    assert (
        live_client.search(tbl, unit(0), k=10, filters={"owner": [nasty, "bob"]})
        .hits[0]
        .record["id"]
        == 2
    )
    # the table survived
    assert live_client.query(f"SELECT count() AS c FROM {tbl}").rows == [{"c": 5}]


def test_filter_matching_nothing_returns_no_hits(live_client: Client, tbl: str) -> None:
    _filter_table(live_client, tbl)
    res = live_client.search(tbl, unit(0), k=10, filters={"kind": "zzz"})
    assert res.hits == () and res.dimension == DIM


@pytest.mark.parametrize(
    ("filters", "message"),
    [
        ({"nope": 1}, "nope"),
        ({"embedding": 1}, "embedding"),
        ({"kind": []}, "empty"),
        ({"kind": ["a", None]}, "None"),
    ],
)
def test_bad_filters_raise_search_error(
    live_client: Client, tbl: str, filters: dict[str, Any], message: str
) -> None:
    _filter_table(live_client, tbl)
    with pytest.raises(SearchError, match=message):
        live_client.search(tbl, unit(0), filters=filters)


def test_filter_value_of_the_wrong_type_is_a_query_error_naming_the_parameter(
    live_client: Client, tbl: str
) -> None:
    """A str against an Int64 column: the server rejects the bound parameter; it surfaces as a
    QueryError (never a driver exception) whose message says what could not be parsed."""
    _filter_table(live_client, tbl)
    with pytest.raises(QueryError) as info:
        live_client.search(tbl, unit(0), filters={"rank": "not a number"})
    assert info.value.code == 457 and "not a number" in str(info.value)


# -- bad rows in the table ---------------------------------------------------------------


def test_zero_norm_and_wrong_length_embeddings_are_excluded_without_error(
    live_client: Client, tbl: str
) -> None:
    ddl(
        live_client,
        f"CREATE TABLE {tbl} (id Int32, embedding Array(Float32)) ENGINE = MergeTree ORDER BY id",
    )
    live_client.ingest(
        tbl,
        [
            {"id": 0, "embedding": unit(0)},
            {"id": 1, "embedding": [0.0] * DIM},  # zero norm: cosine would be NaN
            {"id": 2, "embedding": []},  # failed embedding call
            {"id": 3, "embedding": [1.0, 0.0, 0.0]},  # wrong length: would fail the query
            {"id": 4, "embedding": between(0, 1, 0.8)},
        ],
    )
    res = live_client.search(tbl, unit(0), k=10)
    assert ids(res) == [0, 4]
    assert all(math.isfinite(h.score) for h in res.hits)


def test_dimension_probe_skips_empty_embeddings(live_client: Client, tbl: str) -> None:
    ddl(
        live_client,
        f"CREATE TABLE {tbl} (id Int32, embedding Array(Float32)) ENGINE = MergeTree ORDER BY id",
    )
    live_client.ingest(tbl, [{"id": 0, "embedding": []}, {"id": 1, "embedding": unit(2)}])
    assert ids(live_client.search(tbl, unit(2), k=5)) == [1]


# -- errors and edge cases --------------------------------------------------------------


def test_dimension_mismatch(live_client: Client, tbl: str) -> None:
    live_client.ingest(tbl, docs())
    with pytest.raises(DimensionMismatchError) as info:
        live_client.search(tbl, [1.0, 0.0, 0.0])
    assert (info.value.expected, info.value.got) == (DIM, 3)
    assert "3" in str(info.value) and str(DIM) in str(info.value)


def test_empty_table_returns_an_empty_result(live_client: Client, tbl: str) -> None:
    ddl(
        live_client,
        f"CREATE TABLE {tbl} (id Int32, embedding Array(Float32)) ENGINE = MergeTree ORDER BY id",
    )
    res = live_client.search(tbl, unit(0))
    assert res.hits == () and res.notes and "no rows" in res.notes[0]


def test_missing_table_and_missing_or_wrong_embedding_column(live_client: Client, tbl: str) -> None:
    with pytest.raises(SearchError, match="does not exist"):
        live_client.search(tbl, unit(0))
    live_client.ingest(tbl, [{"id": 1, "title": "x", "vec": unit(0)}])
    with pytest.raises(SearchError, match="no column 'embedding'"):
        live_client.search(tbl, unit(0))
    with pytest.raises(SearchError, match="has type String"):
        live_client.search(tbl, unit(0), embedding_column="title")
    assert ids(live_client.search(tbl, unit(0), embedding_column="vec")) == [1]


def test_unknown_selected_column(live_client: Client, tbl: str) -> None:
    live_client.ingest(tbl, docs())
    with pytest.raises(SearchError, match="nope"):
        live_client.search(tbl, unit(0), columns=["id", "nope"])


@pytest.mark.parametrize("bad", [[], [0.0] * DIM, [float("nan")] * DIM, [1.0, "x"]])
def test_unusable_query_vectors_are_search_errors(live_client: Client, tbl: str, bad: Any) -> None:
    live_client.ingest(tbl, docs())
    with pytest.raises(SearchError):
        live_client.search(tbl, bad)


def test_search_is_read_only_and_reads_do_not_modify(live_client: Client, tbl: str) -> None:
    live_client.ingest(tbl, docs())
    live_client.search(tbl, unit(0))
    assert live_client.query(f"SELECT count() AS c FROM {tbl}").rows == [{"c": 5}]


def test_db_dot_table_search(live_client: Client, second_db: str) -> None:
    target = f"{second_db}.vecs"
    live_client.ingest(target, docs())
    res = live_client.search(target, unit(1), k=1)
    assert ids(res) == [3] and res.table == target


def test_larger_table_ranks_correctly(live_client: Client, tbl: str) -> None:
    """2000 rows; the planted exact match must win and k=10 hits must be non-increasing."""
    import random

    rng = random.Random(7)
    rows = []
    for i in range(2000):
        v = [rng.gauss(0, 1) for _ in range(DIM)]
        n = math.hypot(*v)
        rows.append({"id": i, "embedding": [x / n for x in v]})
    target = rows[1234]["embedding"]
    live_client.ingest(tbl, rows, batch_size=500)
    res = live_client.search(tbl, target, k=10)
    assert ids(res)[0] == 1234 and res.hits[0].score == pytest.approx(1.0, abs=TOL)
    scores = [h.score for h in res.hits]
    assert scores == sorted(scores, reverse=True) and len(scores) == 10


# -- 003: v1 review fixes --------------------------------------------------------------------


def test_tiny_and_huge_vectors_raise_instead_of_wrong_hits(live_client: Client, tbl: str) -> None:
    """N3. Measured on 25.8: a Float32 query vector whose squares underflow gives distance -inf
    (every hit dropped); one whose squared norm overflows gives distance 1.0 for every row
    (arbitrary ranking). Both must be a SearchError, not a quiet wrong answer."""
    live_client.ingest(tbl, docs())
    with pytest.raises(SearchError, match="underflow"):
        live_client.search(tbl, [1e-30] * DIM, k=3)
    with pytest.raises(SearchError, match="overflow"):
        live_client.search(tbl, [1e20] * DIM, k=3)
    # Small but representable norms still rank correctly.
    assert ids(live_client.search(tbl, [x * 1e-18 for x in unit(0)], k=1)) == [0]
