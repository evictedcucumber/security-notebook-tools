import functools
import re

import pandas as pd
import pytest

from security_notebook_tools._agg import (
    _DEFAULT_AGG,
    _agg_type,
    _aggregate,
    _check_agg_args,
    _check_columns,
    _names,
    agg_name,
)
from security_notebook_tools._exceptions import ConfigurationError
from security_notebook_tools._format import KQL_TYPES_ATTR
from security_notebook_tools._render import VISUALIZATION_ATTR


def _total(values):
    return sum(values)


def test_agg_name_of_a_string_is_itself():
    assert agg_name("mean") == "mean"


def test_agg_name_of_a_function_is_its_name():
    assert agg_name(_total) == "_total"
    assert agg_name(len) == "len"


def test_agg_name_without_dunder_name_is_the_repr():
    partial = functools.partial(_total)
    assert agg_name(partial) == repr(partial)


def test_default_agg_is_a_sum_told_apart_by_identity():
    assert _DEFAULT_AGG == "sum"
    assert _DEFAULT_AGG is not "sum"  # noqa: F632
    assert agg_name(_DEFAULT_AGG) == "sum"


def test_names_of_a_string_is_a_list():
    assert _names("a", "merge_on") == ["a"]


def test_names_of_a_list_keeps_order():
    assert _names(["b", "a"], "merge_on") == ["b", "a"]
    assert _names(("b", "a"), "merge_on") == ["b", "a"]


@pytest.mark.parametrize("value", [[], (), ""])
def test_names_rejects_empty(value):
    # "" is a str, so it becomes [""] and fails the item check instead.
    with pytest.raises(ConfigurationError, match="merge_on"):
        _names(value, "merge_on")


def test_names_rejects_empty_list_with_label():
    with pytest.raises(ConfigurationError, match="agg_column must not be empty"):
        _names([], "agg_column")


@pytest.mark.parametrize("value", [["a", 1], ["a", ""], [None], ["a", None]])
def test_names_rejects_non_string_or_empty_items(value):
    with pytest.raises(ConfigurationError, match="must be non-empty column names"):
        _names(value, "merge_on")


@pytest.mark.parametrize("value", [5, None, True])
def test_names_rejects_a_value_that_is_not_iterable(value):
    with pytest.raises(ConfigurationError, match="merge_on must be a column name or a list"):
        _names(value, "merge_on")


def test_names_rejects_a_repeated_name():
    with pytest.raises(ConfigurationError, match=r"must not repeat a column, got \['a', 'a'\]"):
        _names(["a", "a"], "merge_on")


def test_check_columns_passes_when_all_present():
    _check_columns(pd.DataFrame({"a": [1], "b": [2]}), ["a", "b"])


def test_check_columns_names_the_missing_ones_and_the_available():
    df = pd.DataFrame({"a": [1]})
    with pytest.raises(ConfigurationError) as info:
        _check_columns(df, ["a", "x", "y"])
    message = str(info.value)
    assert "['x', 'y']" in message
    assert "the query result" in message
    assert "available columns: ['a']" in message


def test_check_columns_uses_where():
    with pytest.raises(ConfigurationError, match="are not in run 2;"):
        _check_columns(pd.DataFrame({"a": [1]}), ["x"], "run 2")


def test_check_agg_args_returns_lists():
    assert _check_agg_args("k", ["v", "w"], "sum") == (["k"], ["v", "w"])


def test_check_agg_args_rejects_a_column_in_both():
    with pytest.raises(ConfigurationError, match=re.escape("['a'] cannot be in both")):
        _check_agg_args(["a", "b"], ["a"], "sum")


@pytest.mark.parametrize("func", ["", None, 5, ["sum"]])
def test_check_agg_args_rejects_a_bad_agg_func(func):
    with pytest.raises(ConfigurationError, match="agg_func must be a function name or a callable"):
        _check_agg_args("k", "v", func)


def test_check_agg_args_accepts_a_callable():
    _check_agg_args("k", "v", _total)


def test_check_agg_args_validates_names_first():
    with pytest.raises(ConfigurationError, match="merge_on must not be empty"):
        _check_agg_args([], "v", "sum")
    with pytest.raises(ConfigurationError, match="agg_column must not be empty"):
        _check_agg_args("k", [], "sum")


@pytest.mark.parametrize(
    ("func", "original", "expected"),
    [
        ("sum", "int", "int"),
        ("min", "datetime", "datetime"),
        ("max", None, None),
        ("first", "string", "string"),
        ("last", "real", "real"),
        ("count", "string", "long"),
        ("nunique", None, "long"),
        ("size", "real", "long"),
        ("mean", "long", "real"),
        ("median", None, "real"),
        ("std", "long", "real"),
        ("var", "long", "real"),
        ("prod", "long", None),
        (_total, "long", None),
    ],
)
def test_agg_type(func, original, expected):
    assert _agg_type(func, original) == expected


@pytest.fixture
def frame():
    out = pd.DataFrame({"k": ["b", "a", "b", None], "n": [1, 2, 3, 4], "m": [1.5, 2.5, 3.5, 4.5]})
    out.attrs[KQL_TYPES_ATTR] = {"k": "string", "n": "long", "m": "real", "other": "string"}
    out.attrs[VISUALIZATION_ATTR] = {"Visualization": "barchart"}
    return out


def test_aggregate_groups_sorted_and_keeps_null_keys(frame):
    out = _aggregate(frame, ["k"], ["n"], "sum")
    assert out["k"].tolist()[:2] == ["a", "b"]
    assert pd.isna(out["k"].iloc[2])
    assert out["n"].tolist() == [2, 4, 4]
    assert list(out.columns) == ["k", "n"]


def test_aggregate_types_by_function(frame):
    out = _aggregate(frame, ["k"], ["n", "m"], "sum")
    assert out.attrs[KQL_TYPES_ATTR] == {"k": "string", "n": "long", "m": "real"}
    out = _aggregate(frame, ["k"], ["n", "m"], "count")
    assert out.attrs[KQL_TYPES_ATTR] == {"k": "string", "n": "long", "m": "long"}
    out = _aggregate(frame, ["k"], ["n"], "mean")
    assert out.attrs[KQL_TYPES_ATTR] == {"k": "string", "n": "real"}


def test_aggregate_with_a_callable_leaves_the_value_type_out(frame):
    out = _aggregate(frame, ["k"], ["n"], _total)
    assert out.attrs[KQL_TYPES_ATTR] == {"k": "string"}


def test_aggregate_without_any_types_sets_no_attr():
    out = _aggregate(pd.DataFrame({"k": ["a"], "n": [1]}), ["k"], ["n"], _total)
    assert KQL_TYPES_ATTR not in out.attrs


def test_aggregate_drops_the_render_spec_and_leaves_the_input(frame):
    out = _aggregate(frame, ["k"], ["n"], "sum")
    assert VISUALIZATION_ATTR not in out.attrs
    assert VISUALIZATION_ATTR in frame.attrs
    assert len(frame) == 4


def test_aggregate_names_missing_columns_with_where(frame):
    with pytest.raises(ConfigurationError, match="are not in run 3"):
        _aggregate(frame, ["k"], ["nope"], "sum", where="run 3")


def test_aggregate_wraps_a_pandas_failure(frame):
    with pytest.raises(ConfigurationError, match=r"Cannot aggregate \['n'\] with 'bogus'") as info:
        _aggregate(frame, ["k"], ["n"], "bogus")
    assert info.value.__cause__ is not None
