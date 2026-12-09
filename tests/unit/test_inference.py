"""Schema inference: lattice, merge rules, decisions, error handling."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

import pytest

from chai.errors import InvalidIdentifierError, SchemaInferenceError
from chai.models import Severity
from chai.schema.inference import InferredSchema, infer_schema

UTC = timezone.utc
I64_MAX = 2**63 - 1
U64_MAX = 2**64 - 1


def infer_one(values: Sequence[Any], **kw: Any) -> InferredSchema:
    return infer_schema([{"c": v} for v in values], **kw)


def type_of(values: Sequence[Any], **kw: Any) -> str:
    return infer_one(values, **kw).rendered()["c"]


def decisions(values: Sequence[Any], severity: Severity | None = None) -> list[str]:
    inferred = infer_one(values)
    return [d.reason for d in inferred.decisions if severity is None or d.severity is severity]


class FakeArray:
    """Duck-typed numpy-like array."""

    def __init__(self, data: list[Any]) -> None:
        self._data = data

    def tolist(self) -> list[Any]:
        return self._data


# ---------------------------------------------------------------- single-type lattice


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([True, False], "Bool"),
        ([1, 2, -3], "Int64"),
        ([I64_MAX, -(2**63)], "Int64"),
        ([I64_MAX + 1], "UInt64"),
        ([1, U64_MAX], "UInt64"),
        ([1.5, 2.0], "Float64"),
        (["a", "b"], "String"),
        ([b"abc"], "String"),
        ([datetime(2024, 1, 1, tzinfo=UTC)], "DateTime64(6, 'UTC')"),
        ([date(2024, 1, 1)], "Date32"),
        ([uuid.uuid4()], "UUID"),
        ([Decimal("1.5"), Decimal("2.25")], "Decimal(38, 2)"),
        ([Decimal("3")], "Decimal(38, 0)"),
        ([{"a": 1}], "String"),
    ],
)
def test_single_type(values: list[Any], expected: str) -> None:
    assert type_of(values) == expected


def test_bool_checked_before_int() -> None:
    assert type_of([True]) == "Bool"
    assert type_of([1]) == "Int64"


def test_int_subclass_is_int() -> None:
    import enum

    class N(enum.IntEnum):
        A = 1

    assert type_of([N.A]) == "Int64"


def test_strings_are_never_parsed() -> None:
    assert type_of(["2024-01-01"]) == "String"
    assert type_of(["123"]) == "String"
    assert type_of(["true"]) == "String"
    assert type_of(["3.14"]) == "String"
    assert type_of(["00000000-0000-0000-0000-000000000000"]) == "String"


def test_uint64_decision_is_info() -> None:
    inferred = infer_one([I64_MAX + 1])
    (d,) = inferred.decisions
    assert d.severity is Severity.INFO and d.chosen_type == "UInt64"


@pytest.mark.parametrize(
    "values",
    [
        [U64_MAX + 1],
        [-1, I64_MAX + 1],  # negatives mixed with > Int64 max
        [-(2**63) - 1],
    ],
)
def test_ints_beyond_ranges_become_string_with_warning(values: list[int]) -> None:
    inferred = infer_one(values)
    assert inferred.rendered()["c"] == "String"
    assert [d.severity for d in inferred.decisions] == [Severity.WARNING]


def test_unknown_python_type_is_string_warning() -> None:
    inferred = infer_one([{1, 2}])
    assert inferred.rendered()["c"] == "String"
    (d,) = inferred.decisions
    assert d.severity is Severity.WARNING and "set" in d.observed


def test_dict_is_string_json_warning() -> None:
    inferred = infer_one([{"a": {"b": 1}}, {"x": [1, 2]}])
    assert inferred.rendered()["c"] == "String"
    (d,) = inferred.decisions
    assert d.severity is Severity.WARNING and "JSON" in d.reason
    assert d.observed == ("dict",)


def test_bytes_info() -> None:
    inferred = infer_one([b"x"])
    (d,) = inferred.decisions
    assert d.severity is Severity.INFO


# ---------------------------------------------------------------- merges


@pytest.mark.parametrize(
    ("values", "expected", "severity"),
    [
        ([True, 2], "Int64", Severity.WARNING),
        ([1, 2.5], "Float64", Severity.INFO),
        ([2**53, 2.5], "Float64", Severity.INFO),
        ([2**53 + 1, 2.5], "Float64", Severity.WARNING),
        ([-(2**53) - 1, 2.5], "Float64", Severity.WARNING),
        (
            [date(2024, 1, 1), datetime(2024, 1, 1, tzinfo=UTC)],
            "DateTime64(6, 'UTC')",
            Severity.INFO,
        ),
        ([Decimal("1.5"), 2], "Decimal(38, 1)", Severity.INFO),
        ([Decimal("1.5"), 2.5], "Float64", Severity.WARNING),
        ([Decimal("1.5"), 2, 2.5], "Float64", Severity.WARNING),
        (["a", 1], "String", Severity.WARNING),
        ([1, "a"], "String", Severity.WARNING),
        ([True, "a"], "String", Severity.WARNING),
        ([True, 1.5], "String", Severity.WARNING),
        ([1.5, "a"], "String", Severity.WARNING),
        ([uuid.uuid4(), "a"], "String", Severity.WARNING),
        ([date(2024, 1, 1), "2024-01-01"], "String", Severity.WARNING),
        ([date(2024, 1, 1), 5], "String", Severity.WARNING),
        ([{"a": 1}, 1], "String", Severity.WARNING),
        ([b"x", "y"], "String", Severity.WARNING),
    ],
)
def test_merges(values: list[Any], expected: str, severity: Severity) -> None:
    inferred = infer_one(values)
    assert inferred.rendered()["c"] == expected
    has_warning = any(d.severity is Severity.WARNING for d in inferred.decisions)
    assert has_warning == (severity is Severity.WARNING)
    assert inferred.decisions  # a merge is never silent


def test_merge_is_order_independent() -> None:
    a = infer_one([1, 2.5, "x"]).rendered()
    b = infer_one(["x", 2.5, 1]).rendered()
    assert a == b == {"c": "String"}


def test_bool_int_with_huge_int() -> None:
    assert type_of([True, I64_MAX + 1]) == "UInt64"
    assert type_of([True, U64_MAX + 1]) == "String"


def test_decimal_scale_is_max_observed() -> None:
    assert type_of([Decimal("1.1"), Decimal("2.123"), Decimal("3")]) == "Decimal(38, 3)"


def test_decimal_overflow_is_string_warning() -> None:
    big = Decimal("1" + "0" * 36 + ".12345")  # 37 integer digits + 5 scale
    inferred = infer_one([big])
    assert inferred.rendered()["c"] == "String"
    assert inferred.decisions[0].severity is Severity.WARNING


def test_decimal_exactly_38_digits_fits() -> None:
    assert type_of([Decimal("1" * 33 + "." + "2" * 5)]) == "Decimal(38, 5)"
    assert type_of([Decimal("1" * 34 + "." + "2" * 5)]) == "String"


def test_decimal_with_large_int_overflow() -> None:
    assert type_of([Decimal("0.5"), 10**40]) == "String"


def test_decimal_nonfinite_is_string() -> None:
    assert type_of([Decimal("NaN"), Decimal("1")]) == "String"
    assert type_of([Decimal("Infinity")]) == "String"


def test_decimal_info_decision_present() -> None:
    (d,) = infer_one([Decimal("1.50")]).decisions
    assert d.severity is Severity.INFO and d.chosen_type == "Decimal(38, 2)"


# ---------------------------------------------------------------- datetimes


def test_naive_datetime_warns() -> None:
    inferred = infer_one([datetime(2024, 1, 1)])
    assert inferred.rendered()["c"] == "DateTime64(6, 'UTC')"
    (d,) = inferred.decisions
    assert d.severity is Severity.WARNING and "naive datetimes assumed UTC" in d.reason


def test_aware_datetime_has_no_decision() -> None:
    assert infer_one([datetime(2024, 1, 1, tzinfo=UTC)]).decisions == ()


def test_one_naive_among_aware_warns_once() -> None:
    inferred = infer_one([datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 2)] * 5)
    assert len([d for d in inferred.decisions if d.severity is Severity.WARNING]) == 1


def test_date_plus_naive_datetime_has_both_decisions() -> None:
    reasons = decisions([date(2024, 1, 1), datetime(2024, 1, 1)])
    assert any("naive" in r for r in reasons)
    assert any("midnight" in r for r in reasons)


# ---------------------------------------------------------------- nullability / missing


def test_missing_key_makes_nullable() -> None:
    inferred = infer_schema([{"a": 1, "b": "x"}, {"a": 2}])
    assert inferred.rendered() == {"a": "Int64", "b": "Nullable(String)"}
    (d,) = inferred.decisions
    assert d.column == "b" and d.severity is Severity.INFO and "missing" in d.reason


def test_none_makes_nullable() -> None:
    inferred = infer_one([1, None, 3])
    assert inferred.rendered()["c"] == "Nullable(Int64)"
    (d,) = inferred.decisions
    assert d.severity is Severity.INFO and "NoneType" in d.observed


def test_none_and_missing_message_mentions_both() -> None:
    inferred = infer_schema([{"a": 1}, {"a": None}, {}])
    (d,) = inferred.decisions
    assert "missing" in d.reason and "None" in d.reason


@pytest.mark.parametrize("values", [[None], [None, None, None]])
def test_all_none_is_nullable_string_warning(values: list[None]) -> None:
    inferred = infer_one(values)
    assert inferred.rendered()["c"] == "Nullable(String)"
    (d,) = inferred.decisions
    assert d.severity is Severity.WARNING


def test_column_only_present_as_none_in_some_records() -> None:
    inferred = infer_schema([{"a": 1}, {"a": 2, "b": None}])
    assert inferred.rendered() == {"a": "Int64", "b": "Nullable(String)"}


def test_nullable_decision_reports_final_type() -> None:
    (d,) = infer_one([1.5, None]).decisions
    assert d.chosen_type == "Nullable(Float64)"


def test_column_order_is_first_seen() -> None:
    inferred = infer_schema([{"b": 1, "a": 2}, {"c": 3, "a": 1}])
    assert list(inferred.columns) == ["b", "a", "c"]


# ---------------------------------------------------------------- arrays


def test_embedding_detected() -> None:
    # Float32-exact values: detection is lossless, so INFO (003 R4: rounded values warn, below).
    inferred = infer_one([[0.5, 0.25, 0.125], [0.75, 1.0, 2.0]])
    assert inferred.rendered()["c"] == "Array(Float32)"
    (d,) = inferred.decisions
    assert d.severity is Severity.INFO
    assert d.reason == "embedding detected, dim=3, stored as Float32"


def test_embedding_with_mixed_int_and_float_elements() -> None:
    assert type_of([[1, 0.5], [2, 0.25]]) == "Array(Float32)"


def test_embedding_with_tuples_and_array_like() -> None:
    assert type_of([(0.1, 0.2), FakeArray([0.3, 0.4])]) == "Array(Float32)"


def test_embedding_nullable_rows_become_empty_arrays() -> None:
    inferred = infer_one([[0.1, 0.2], None, [0.3, 0.4]])
    assert inferred.rendered()["c"] == "Array(Float32)"
    severities = {d.reason: d.severity for d in inferred.decisions}
    assert any(s is Severity.WARNING and "[]" in r for r, s in severities.items())


def test_ragged_float_lists_are_float64() -> None:
    inferred = infer_one([[0.1, 0.2], [0.1, 0.2, 0.3]])
    assert inferred.rendered()["c"] == "Array(Float64)"
    assert all(d.severity is Severity.INFO for d in inferred.decisions)
    assert inferred.decisions  # reported, not silent


def test_single_element_float_lists_are_not_embeddings() -> None:
    assert type_of([[0.1], [0.2]]) == "Array(Float64)"


def test_int_only_lists_are_not_embeddings() -> None:
    inferred = infer_one([[1, 2, 3], [4, 5, 6]])
    assert inferred.rendered()["c"] == "Array(Int64)"
    assert inferred.decisions == ()


def test_embedding_with_huge_int_is_float64_warning() -> None:
    inferred = infer_one([[2**60, 0.5], [1, 0.5]])
    assert inferred.rendered()["c"] == "Array(Float64)"
    assert any(d.severity is Severity.WARNING for d in inferred.decisions)


def test_nested_lists() -> None:
    assert type_of([[[1, 2], [3]], [[4]]]) == "Array(Array(Int64))"


def test_nested_float_lists_are_not_embeddings() -> None:
    assert type_of([[[0.1, 0.2], [0.3, 0.4]]]) == "Array(Array(Float64))"


def test_string_lists() -> None:
    assert type_of([["a", "b"], ["c"]]) == "Array(String)"


def test_mixed_element_types_in_list_become_string() -> None:
    inferred = infer_one([["a", 1]])
    assert inferred.rendered()["c"] == "Array(String)"
    assert any(d.severity is Severity.WARNING for d in inferred.decisions)


def test_only_empty_lists_is_array_string_warning() -> None:
    inferred = infer_one([[], []])
    assert inferred.rendered()["c"] == "Array(String)"
    (d,) = inferred.decisions
    assert d.severity is Severity.WARNING


def test_empty_lists_alongside_typed_lists_are_fine() -> None:
    inferred = infer_one([[], [1, 2]])
    assert inferred.rendered()["c"] == "Array(Int64)"
    assert inferred.decisions == ()


def test_none_inside_list_is_nullable_element() -> None:
    inferred = infer_one([[1, None, 3]])
    assert inferred.rendered()["c"] == "Array(Nullable(Int64))"
    (d,) = inferred.decisions
    assert d.severity is Severity.INFO


def test_none_inside_float_list_is_not_embedding() -> None:
    assert type_of([[0.1, None], [0.2, 0.3]]) == "Array(Nullable(Float64))"


def test_list_of_only_none_elements() -> None:
    inferred = infer_one([[None, None]])
    assert inferred.rendered()["c"] == "Array(Nullable(String))"
    assert inferred.decisions[0].severity is Severity.WARNING


def test_dict_elements_become_array_string_warning() -> None:
    inferred = infer_one([[{"a": 1}, {"b": 2}]])
    assert inferred.rendered()["c"] == "Array(String)"
    (d,) = inferred.decisions
    assert d.severity is Severity.WARNING and "JSON" in d.reason


def test_nested_dict_values_in_record() -> None:
    inferred = infer_schema([{"meta": {"a": {"b": 1}}, "n": 1}])
    assert inferred.rendered() == {"meta": "String", "n": "Int64"}


def test_missing_array_is_warning_not_nullable() -> None:
    inferred = infer_schema([{"v": [1, 2]}, {}, {"v": None}])
    assert inferred.rendered() == {"v": "Array(Int64)"}
    (d,) = inferred.decisions
    assert d.severity is Severity.WARNING and "[]" in d.reason


def test_numpy_scalar_like_objects() -> None:
    class Scalar:
        def tolist(self) -> float:
            return 1.5

    assert type_of([Scalar()]) == "Float64"


def test_array_vs_scalar_conflict_raises_in_both_modes() -> None:
    for mode in ("widen", "error"):
        with pytest.raises(SchemaInferenceError, match="'c'"):
            infer_one([[1, 2], 3], on_conflict=mode)  # type: ignore[arg-type]
        with pytest.raises(SchemaInferenceError):
            infer_one([1, [1]], on_conflict=mode)  # type: ignore[arg-type]


def test_nested_array_vs_scalar_conflict() -> None:
    with pytest.raises(SchemaInferenceError):
        infer_one([[[1], 2]])


def test_array_vs_string_conflict() -> None:
    with pytest.raises(SchemaInferenceError):
        infer_one([["a"], "a"])


# ---------------------------------------------------------------- on_conflict


@pytest.mark.parametrize(
    "values",
    [
        [1, "a"],
        [True, 1],
        [2**53 + 1, 1.5],
        [{"a": 1}],
        [None],
        [datetime(2024, 1, 1)],
        [Decimal("1.5"), 1.5],
        [[], []],
        [I64_MAX + 1, -1],
    ],
)
def test_error_mode_raises_on_warnings(values: list[Any]) -> None:
    with pytest.raises(SchemaInferenceError, match="'c'"):
        infer_one(values, on_conflict="error")
    # widen mode accepts the same input
    infer_one(values, on_conflict="widen")


def test_error_message_names_column_and_observed_types() -> None:
    with pytest.raises(SchemaInferenceError) as ei:
        infer_one([1, "a"], on_conflict="error")
    msg = str(ei.value)
    assert "'c'" in msg and "int" in msg and "str" in msg


@pytest.mark.parametrize(
    "values",
    [
        [1, 2.5],  # int + float, small ints: INFO
        [None, 1],  # nullable: INFO
        [date(2024, 1, 1), datetime(2024, 1, 1, tzinfo=UTC)],
        [Decimal("1.5"), 2],
        [[0.5, 0.25], [0.75, 1.0]],  # Float32-exact embedding (003 R4: rounded ones warn)
        [b"x"],
        [I64_MAX + 1],
    ],
)
def test_error_mode_allows_info_decisions(values: list[Any]) -> None:
    inferred = infer_one(values, on_conflict="error")
    assert all(d.severity is Severity.INFO for d in inferred.decisions)


def test_invalid_on_conflict_value() -> None:
    with pytest.raises(ValueError):
        infer_one([1], on_conflict="nope")  # type: ignore[arg-type]


# ---------------------------------------------------------------- decisions aggregation


def test_decisions_are_aggregated_not_per_row() -> None:
    records = [{"a": i if i % 2 else "x", "b": None if i % 3 else 1.5} for i in range(1000)]
    inferred = infer_schema(records)
    by_col: dict[str, list[str]] = {}
    for d in inferred.decisions:
        by_col.setdefault(d.column, []).append(d.reason)
    for reasons in by_col.values():
        assert len(reasons) == len(set(reasons))
    assert len(inferred.decisions) <= 4


def test_observed_is_sorted_type_names() -> None:
    (d,) = infer_one([1, "a", 2.5]).decisions
    assert d.observed == ("float", "int", "str")


def test_decision_chosen_type_is_rendered_final_type() -> None:
    inferred = infer_one([datetime(2024, 1, 1)])
    assert inferred.decisions[0].chosen_type == "DateTime64(6, 'UTC')"


# ---------------------------------------------------------------- input errors


def test_empty_batch() -> None:
    with pytest.raises(SchemaInferenceError, match="empty"):
        infer_schema([])


def test_records_without_keys() -> None:
    with pytest.raises(SchemaInferenceError):
        infer_schema([{}, {}])


def test_non_mapping_record_names_index() -> None:
    with pytest.raises(SchemaInferenceError, match="index 2"):
        infer_schema([{"a": 1}, {"a": 2}, [1, 2]])  # type: ignore[list-item]


def test_non_string_key_names_index() -> None:
    with pytest.raises(SchemaInferenceError, match="index 1"):
        infer_schema([{"a": 1}, {1: 2}])  # type: ignore[dict-item]


@pytest.mark.parametrize("key", ["a-b", "1abc", "x; DROP TABLE y", "", "a`b", "naïve", "a b"])
def test_invalid_identifier_names_key(key: str) -> None:
    with pytest.raises(InvalidIdentifierError) as ei:
        infer_schema([{"ok": 1, key: 2}])
    assert repr(key) in str(ei.value)


def test_mapping_records_other_than_dict() -> None:
    from types import MappingProxyType

    assert infer_schema([MappingProxyType({"a": 1})]).rendered() == {"a": "Int64"}


def test_inferred_types_render_valid_ddl_names() -> None:
    inferred = infer_schema(
        [
            {
                "b": True,
                "i": 1,
                "f": 1.5,
                "d": Decimal("1.25"),
                "s": "x",
                "dt": datetime(2024, 1, 1, tzinfo=UTC),
                "dd": date(2024, 1, 1),
                "u": uuid.uuid4(),
                "emb": [0.1, 0.2],
                "tags": ["a"],
                "n": None,
            }
        ]
    )
    assert inferred.rendered() == {
        "b": "Bool",
        "i": "Int64",
        "f": "Float64",
        "d": "Decimal(38, 2)",
        "s": "String",
        "dt": "DateTime64(6, 'UTC')",
        "dd": "Date32",
        "u": "UUID",
        "emb": "Array(Float32)",
        "tags": "Array(String)",
        "n": "Nullable(String)",
    }


# ---------------------------------------------------------------- 003: Float32 embeddings (R4)


def test_embedding_rounded_by_float32_warns() -> None:
    inferred = infer_one([[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]])
    assert inferred.rendered()["c"] == "Array(Float32)"
    (d,) = inferred.decisions
    assert d.severity is Severity.WARNING
    assert d.reason.startswith("embedding detected, dim=3, stored as Float32")
    assert "rounded" in d.reason and "Array(Float64)" in d.reason


def test_embedding_with_ints_beyond_float32_precision_warns() -> None:
    (d,) = infer_one([[2**24 + 1, 0.5], [1, 0.5]]).decisions
    assert d.severity is Severity.WARNING and "rounded" in d.reason


def test_embedding_nan_is_not_reported_as_rounding() -> None:
    (d,) = infer_one([[float("nan"), 0.5], [0.25, 0.5]]).decisions
    assert d.severity is Severity.INFO


def test_embedding_beyond_float32_range_is_float64() -> None:
    inferred = infer_one([[1e300, 0.5], [0.1, 0.2]])
    assert inferred.rendered()["c"] == "Array(Float64)"
    (d,) = inferred.decisions
    assert d.severity is Severity.INFO and "Float32 range" in d.reason


def test_numpy_like_float32_elements_are_exact() -> None:
    class F32:
        def __init__(self, v: float) -> None:
            self.v = v

        def tolist(self) -> float:
            return self.v

    (d,) = infer_one([[F32(0.5), F32(0.25)], [F32(1.0), F32(2.0)]]).decisions
    assert d.severity is Severity.INFO


def test_on_conflict_error_rejects_rounded_embedding() -> None:
    with pytest.raises(SchemaInferenceError, match="rounded"):
        infer_one([[0.1, 0.2]], on_conflict="error")
    assert type_of([[0.5, 0.25]], on_conflict="error") == "Array(Float32)"
