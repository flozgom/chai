from __future__ import annotations

import math
import re
from typing import Any

import pytest

from chai import Client, DimensionMismatchError, InvalidIdentifierError, SearchError
from chai.search import search
from chai.transport import RawResult

FakeTransport = Any  # the `fake` fixture from conftest.py
COLS = ("name", "type", "default_kind")


def describe(fake: FakeTransport, *cols: tuple[str, str]) -> None:
    fake.respond(
        "system.columns",
        RawResult(COLS, ("String",) * 3, [(n, t, "") for n, t in cols]),
    )


def table_with(fake: FakeTransport, emb_type: str = "Array(Float32)", dim: int = 3) -> None:
    describe(
        fake,
        ("id", "Int64"),
        ("title", "String"),
        ("category", "LowCardinality(Nullable(String))"),
        ("score", "Nullable(Int32)"),
        ("embedding", emb_type),
    )
    fake.respond("notEmpty", RawResult(("length(embedding)",), ("UInt64",), [(dim,)]))


def hits_response(
    rows: list[tuple[Any, ...]],
    names: tuple[str, ...] = ("id", "title", "category", "score", "__chai_distance"),
    types: tuple[str, ...] = ("Int64", "String", "String", "Int32", "Float64"),
) -> RawResult:
    return RawResult(names, types, rows)


def main_call(fake: FakeTransport) -> Any:
    return next(c for c in fake.of("query") if "cosineDistance" in (c.sql or ""))


def run(fake: FakeTransport, vector: Any = (1.0, 0.0, 0.0), **kw: Any) -> Any:
    return search(fake, "docs", vector, **kw)


# -- SQL shape ---------------------------------------------------------------------------


def test_sql_shape_and_bound_params(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, [1, 2, 3], k=5)
    call = main_call(fake)
    assert call.sql == (
        "SELECT `id`, `title`, `category`, `score`, "
        "cosineDistance(`embedding`, {q:Array(Float32)}) AS __chai_distance FROM `docs` "
        "WHERE length(`embedding`) = {dim:UInt32} AND L2Norm(`embedding`) > 0 "
        "ORDER BY __chai_distance ASC LIMIT {k:UInt32}"
    )
    assert call.params == {"q": [1.0, 2.0, 3.0], "dim": 3, "k": 5}


def test_values_never_interpolated(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, [1.5, 2.5, 3.5], filters={"title": "x' OR 1=1 --"})
    sql = main_call(fake).sql
    assert "1.5" not in sql and "OR 1=1" not in sql and "LIMIT 10" not in sql


def test_qualified_table_is_quoted(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    search(fake, "mydb.docs", [1.0, 0.0, 0.0])
    assert "FROM `mydb`.`docs`" in main_call(fake).sql
    assert fake.of("query")[0].params == {"table": "docs", "database": "mydb"}


@pytest.mark.parametrize(
    ("emb_type", "elem"),
    [
        ("Array(Float32)", "Float32"),
        ("Array(Float64)", "Float64"),
        ("Array(BFloat16)", "Float32"),
    ],
)
def test_query_vector_bound_with_column_element_type(
    fake: FakeTransport, emb_type: str, elem: str
) -> None:
    table_with(fake, emb_type)
    fake.respond("cosineDistance", hits_response([]))
    run(fake)
    assert f"{{q:Array({elem})}}" in main_call(fake).sql


def test_readonly_setting_sent_on_every_search_query(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake)
    probe, main = fake.of("query")[1:]
    assert probe.settings == {"readonly": 2}
    assert main.settings == {"readonly": 2}


def test_numpy_like_tolist_object(fake: FakeTransport) -> None:
    class FakeArray:
        def tolist(self) -> list[float]:
            return [3.0, 4.0, 0.0]

    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, FakeArray())
    assert main_call(fake).params["q"] == [3.0, 4.0, 0.0]


def test_tuple_vector_accepted(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, (0.0, 1.0, 0.0))
    assert main_call(fake).params["q"] == [0.0, 1.0, 0.0]


# -- columns -----------------------------------------------------------------------------


def test_default_columns_exclude_embedding(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake)
    select = main_call(fake).sql.split(" FROM ")[0]
    assert "`id`" in select and "`title`" in select
    assert "`embedding`" not in select.replace("cosineDistance(`embedding`", "")


def test_explicit_columns(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([(1, 0.1)], ("title", "__chai_distance")))
    run(fake, columns=["title"])
    assert main_call(fake).sql.startswith("SELECT `title`, cosineDistance(")


def test_explicit_embedding_column_is_elided(fake: FakeTransport) -> None:
    table_with(fake, dim=64)
    emb = [0.5] * 64
    fake.respond(
        "cosineDistance",
        RawResult(
            ("id", "embedding", "__chai_distance"),
            ("Int64", "Array(Float32)", "Float64"),
            [(1, emb, 0.25)],
        ),
    )
    res = run(fake, [1.0] * 64, columns=["id", "embedding"])
    assert res.hits[0].record == {"id": 1, "embedding": "<vector dim=64>"}
    assert any("vector" in n for n in res.notes)


def test_explicit_embedding_column_full_mode(fake: FakeTransport) -> None:
    table_with(fake, dim=40)
    emb = [0.5] * 40
    fake.respond(
        "cosineDistance",
        RawResult(("embedding", "__chai_distance"), ("Array(Float32)", "Float64"), [(emb, 0.25)]),
    )
    res = run(fake, [1.0] * 40, columns=["embedding"], vector_mode="full")
    assert res.hits[0].record["embedding"] == emb


def test_unknown_columns_listed(fake: FakeTransport) -> None:
    table_with(fake)
    with pytest.raises(SearchError, match=r"nope.*also_nope"):
        run(fake, columns=["id", "nope", "also_nope"])
    assert len(fake.of("query")) == 1  # only the introspection query


def test_empty_columns_rejected(fake: FakeTransport) -> None:
    with pytest.raises(ValueError, match="columns"):
        run(fake, columns=[])
    with pytest.raises(ValueError, match="columns"):
        run(fake, columns="title")
    assert fake.calls == []


# -- table / embedding column errors ------------------------------------------------------


def test_missing_table(fake: FakeTransport) -> None:
    with pytest.raises(SearchError, match="does not exist"):
        run(fake)
    assert len(fake.calls) == 1


def test_missing_embedding_column(fake: FakeTransport) -> None:
    table_with(fake)
    with pytest.raises(SearchError, match="no column 'vec'"):
        run(fake, embedding_column="vec")


@pytest.mark.parametrize("bad", ["Array(Int32)", "String", "Array(Nullable(Float32))", "Float32"])
def test_non_float_embedding_type(fake: FakeTransport, bad: str) -> None:
    table_with(fake, bad)
    with pytest.raises(SearchError, match=f"has type {re.escape(bad)}"):
        run(fake)
    assert len(fake.of("query")) == 1


# -- vector validation ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("vector", "match"),
    [
        ([], "empty"),
        ((), "empty"),
        ([0.0, 0, 0.0], "zero norm"),
        ([1.0, math.nan], "NaN"),
        ([1.0, math.inf], "infinity"),
        ([1.0, -math.inf], "infinity"),
        ([1.0, True], "vector\\[1\\]"),
        ([1.0, "2"], "vector\\[1\\]"),
        ([1.0, None], "vector\\[1\\]"),
        ([[1.0, 2.0]], "vector\\[0\\]"),
        ("1,2,3", "sequence"),
        (b"abc", "sequence"),
        (5, "sequence"),
        (None, "sequence"),
        ([10**400], "too large"),
    ],
)
def test_bad_vectors(fake: FakeTransport, vector: Any, match: str) -> None:
    with pytest.raises(SearchError, match=match):
        run(fake, vector)
    assert fake.calls == []


def test_float32_overflow_rejected_for_float32_column(fake: FakeTransport) -> None:
    table_with(fake)
    with pytest.raises(SearchError, match="Float32 range"):
        run(fake, [1e300, 1.0, 0.0])


def test_large_values_fine_for_float64_column(fake: FakeTransport) -> None:
    table_with(fake, "Array(Float64)")
    fake.respond("cosineDistance", hits_response([]))
    # 003 N3: was 1e300, whose square overflows Float64 (every distance 1.0 on 25.8, measured);
    # 1e150 is still far outside the Float32 range, which is what this test is about.
    run(fake, [1e150, 1.0, 0.0])
    assert main_call(fake).params["q"][0] == 1e150


# -- k ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("k", [0, -1, 10_001, True, 1.5, "3", None])
def test_bad_k(fake: FakeTransport, k: Any) -> None:
    with pytest.raises(ValueError, match="k must"):
        run(fake, k=k)
    assert fake.calls == []


@pytest.mark.parametrize("k", [1, 10_000])
def test_k_bounds_accepted(fake: FakeTransport, k: int) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, k=k)
    assert main_call(fake).params["k"] == k


def test_bad_vector_mode_and_identifiers_do_no_io(fake: FakeTransport) -> None:
    with pytest.raises(ValueError, match="vector_mode"):
        run(fake, vector_mode="nope")
    with pytest.raises(InvalidIdentifierError):
        search(fake, "docs; DROP TABLE x", [1.0])
    with pytest.raises(InvalidIdentifierError):
        search(fake, "a.b.c", [1.0])
    with pytest.raises(InvalidIdentifierError):
        run(fake, embedding_column="emb`; --")
    with pytest.raises(InvalidIdentifierError):
        run(fake, columns=["id", "bad col"])
    with pytest.raises(InvalidIdentifierError):
        run(fake, filters={"bad col": 1})
    assert fake.calls == []


# -- dimension ---------------------------------------------------------------------------------


def test_dimension_mismatch(fake: FakeTransport) -> None:
    table_with(fake, dim=1536)
    with pytest.raises(DimensionMismatchError) as exc:
        run(fake)
    assert (exc.value.expected, exc.value.got) == (1536, 3)
    assert all("cosineDistance" not in (c.sql or "") for c in fake.calls)


def test_empty_table_returns_empty_result(fake: FakeTransport) -> None:
    describe(fake, ("id", "Int64"), ("embedding", "Array(Float32)"))
    fake.respond("notEmpty", RawResult(("length(embedding)",), ("UInt64",), []))
    res = run(fake)
    assert res.hits == () and res.dimension == 3 and res.metric == "cosine"
    assert all("cosineDistance" not in (c.sql or "") for c in fake.calls)


def test_dimension_probe_sql(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake)
    assert fake.of("query")[1].sql == (
        "SELECT length(`embedding`) FROM `docs` WHERE notEmpty(`embedding`) LIMIT 1"
    )


# -- filters -----------------------------------------------------------------------------------


def test_scalar_filter(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, filters={"title": "hello"})
    call = main_call(fake)
    assert "AND `title` = {f0:String} ORDER BY" in call.sql
    assert call.params["f0"] == "hello"


def test_none_filter(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, filters={"category": None})
    call = main_call(fake)
    assert "AND isNull(`category`) ORDER BY" in call.sql
    assert "f0" not in call.params


@pytest.mark.parametrize("container", [list, tuple, set])
def test_list_filter(fake: FakeTransport, container: Any) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, filters={"id": container([7])})
    call = main_call(fake)
    assert "AND has({f0:Array(Int64)}, `id`) ORDER BY" in call.sql
    assert call.params["f0"] == [7]


def test_wrappers_stripped_in_bound_type(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, filters={"category": "docs", "score": [1, 2]})
    call = main_call(fake)
    assert "`category` = {f0:String}" in call.sql
    assert "has({f1:Array(Int32)}, `score`)" in call.sql
    assert call.params["f0"] == "docs" and call.params["f1"] == [1, 2]


def test_multiple_filters_are_anded_in_order(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, filters={"id": 1, "category": None, "title": "t"})
    sql = main_call(fake).sql
    assert "AND `id` = {f0:Int64} AND isNull(`category`) AND `title` = {f2:String} ORDER" in sql


def test_unknown_filter_column(fake: FakeTransport) -> None:
    table_with(fake)
    with pytest.raises(SearchError, match="unknown column 'nope'"):
        run(fake, filters={"nope": 1})
    assert len(fake.of("query")) == 1


def test_filter_on_embedding_column_rejected(fake: FakeTransport) -> None:
    table_with(fake)
    with pytest.raises(SearchError, match="embedding column"):
        run(fake, filters={"embedding": [1.0]})


@pytest.mark.parametrize("empty", [[], (), set()])
def test_empty_list_filter_rejected_before_io(fake: FakeTransport, empty: Any) -> None:
    with pytest.raises(SearchError, match="matches nothing"):
        run(fake, filters={"id": empty})
    assert fake.calls == []


def test_none_inside_list_filter_rejected(fake: FakeTransport) -> None:
    with pytest.raises(SearchError, match="None"):
        run(fake, filters={"id": [1, None]})
    assert fake.calls == []


def test_empty_filters_dict_is_no_filter(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, filters={})
    assert "AND L2Norm(`embedding`) > 0 ORDER BY" in main_call(fake).sql


# -- results -----------------------------------------------------------------------------------


def test_score_is_one_minus_distance_and_sorted(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond(
        "cosineDistance",
        hits_response(
            [
                (2, "b", "x", 1, 0.5),
                (1, "a", "x", 1, 0.0),
                (3, "c", "y", 2, 1.25),
            ]
        ),
    )
    res = run(fake)
    assert [h.record["id"] for h in res.hits] == [1, 2, 3]
    assert [h.score for h in res.hits] == [1.0, 0.5, -0.25]
    assert res.dimension == 3 and res.metric == "cosine" and res.table == "docs"


def test_distance_removed_from_records(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([(1, "a", "x", 1, 0.1)]))
    res = run(fake)
    assert res.hits[0].record == {"id": 1, "title": "a", "category": "x", "score": 1}
    assert "__chai_distance" not in res.hits[0].record


def test_score_clamped_for_float_noise(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond(
        "cosineDistance",
        hits_response([(1, "a", "x", 1, -1.2e-7), (2, "b", "x", 1, 2.0000001)]),
    )
    res = run(fake)
    assert [h.score for h in res.hits] == [1.0, -1.0]


def test_records_are_json_safe(fake: FakeTransport) -> None:
    import datetime as dt
    import json
    from decimal import Decimal

    table_with(fake)
    fake.respond(
        "cosineDistance",
        RawResult(
            ("id", "title", "__chai_distance"),
            ("DateTime", "Decimal(10, 2)", "Float64"),
            [(dt.datetime(2024, 1, 2, 3, 4, 5), Decimal("1.50"), 0.2)],
        ),
    )
    res = run(fake, columns=["id", "title"])
    json.dumps(res.hits[0].record)
    assert res.hits[0].record == {"id": "2024-01-02T03:04:05", "title": "1.50"}


def test_non_finite_distance_rows_dropped_with_note(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond(
        "cosineDistance",
        hits_response([(1, "a", "x", 1, math.nan), (2, "b", "x", 1, 0.2)]),
    )
    res = run(fake)
    assert [h.record["id"] for h in res.hits] == [2]
    assert any("non-finite" in n for n in res.notes)


def test_no_matches_gives_empty_hits(fake: FakeTransport) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    res = run(fake)
    assert res.hits == () and res.dimension == 3


def test_client_search_delegates(fake: FakeTransport, client: Client) -> None:
    table_with(fake)
    fake.respond("cosineDistance", hits_response([(1, "a", "x", 1, 0.0)]))
    res = client.search("docs", [1.0, 0.0, 0.0], k=3)
    assert res.hits[0].score == 1.0
    assert main_call(fake).params["k"] == 3


def test_empty_main_result_without_column_names_is_an_empty_result(fake: FakeTransport) -> None:
    """The real driver returns no column names when nothing matches (e.g. a filter)."""
    table_with(fake)
    fake.respond("cosineDistance", RawResult((), (), []))
    res = run(fake, filters={"title": "nothing"})
    assert res.hits == () and res.dimension == 3 and res.metric == "cosine"
    assert any("no rows matched" in n for n in res.notes)


def test_float32_distance_noise_is_removed_from_scores(fake: FakeTransport) -> None:
    table_with(fake)
    float32_of_point_one = 0.10000000149011612  # what the driver returns for Float32 0.1
    types = ("Int64", "String", "String", "Int32", "Float32")
    fake.respond(
        "cosineDistance", hits_response([(1, "t", "c", 1, float32_of_point_one)], types=types)
    )
    (hit,) = run(fake).hits
    assert hit.score == 0.9


# -- 003: v1 review fixes --------------------------------------------------------------------


class _NpScalar:
    """Duck-typed numpy scalar: what ``list(ndarray)`` yields."""

    def __init__(self, v: Any) -> None:
        self.v = v

    def tolist(self) -> Any:
        return self.v


def test_numpy_like_scalar_elements_accepted(fake: FakeTransport) -> None:  # R3
    table_with(fake)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, [_NpScalar(1.0), _NpScalar(0.0), _NpScalar(0)])
    assert main_call(fake).params["q"] == [1.0, 0.0, 0.0]


def test_numpy_like_bool_element_still_rejected(fake: FakeTransport) -> None:  # R3
    with pytest.raises(SearchError, match=r"vector\[1\]"):
        run(fake, [1.0, _NpScalar(True), 0.0])
    assert fake.calls == []


@pytest.mark.parametrize(
    ("emb_type", "vector", "match"),
    [
        ("Array(Float32)", [1e-30, 1e-30, 0.0], "underflow"),
        ("Array(Float32)", [1e-23, 0.0, 0.0], "underflow"),
        ("Array(BFloat16)", [1e-30, 1e-30, 0.0], "underflow"),
        ("Array(Float64)", [1e-200, 1e-200, 0.0], "underflow"),
        ("Array(Float32)", [1e20, 1e20, 0.0], "overflow"),
        ("Array(Float64)", [1e200, 1e200, 0.0], "overflow"),
    ],
)
def test_vector_norm_underflow_or_overflow_in_column_precision(
    fake: FakeTransport, emb_type: str, vector: list[float], match: str
) -> None:  # N3 (overflow: found while writing this test)
    table_with(fake, emb_type)
    with pytest.raises(SearchError, match=match):
        run(fake, vector)
    assert len(fake.of("query")) == 1  # introspection only: no probe, no search


@pytest.mark.parametrize(
    ("emb_type", "vector"),
    [
        ("Array(Float32)", [1e-20, 1e-20, 0.0]),  # squares are Float32 subnormals, not 0
        ("Array(Float32)", [1e19, 1e19, 0.0]),  # sum of squares 2e38 < Float32 max
        ("Array(Float64)", [1e-160, 1e-160, 0.0]),
        ("Array(Float64)", [1e30, 1e-30, 0.0]),
    ],
)
def test_vector_norm_within_column_precision_is_accepted(
    fake: FakeTransport, emb_type: str, vector: list[float]
) -> None:  # N3: values measured as fine on ClickHouse 25.8
    table_with(fake, emb_type)
    fake.respond("cosineDistance", hits_response([]))
    run(fake, vector)
    assert main_call(fake).params["q"] == vector
