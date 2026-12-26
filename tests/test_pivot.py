import re

import numpy as np
import pandas as pd
import pytest

from security_notebook_tools import display_dataframe, pivot_dataframe
from security_notebook_tools._exceptions import ConfigurationError
from security_notebook_tools._format import KQL_TYPES_ATTR, PIVOT_TOTALS_ATTR
from security_notebook_tools._pivot import _nullable_ints, _with_nulls


@pytest.fixture
def df():
    out = pd.DataFrame(
        {
            "User": ["a", "a", "a", "b", "b", None],
            "Result": ["0", "0", "50126", "0", None, "0"],
            "App": ["x", "y", "x", "x", "x", "y"],
            "Bytes": [1, 2, 3, 4, 5, 6],
        }
    )
    out.attrs[KQL_TYPES_ATTR] = {
        "User": "string",
        "Result": "string",
        "App": "string",
        "Bytes": "long",
    }
    return out


def _rows(out):
    return [[None if pd.isna(c) else c for c in row] for row in out.to_numpy().tolist()]


def test_count(df):
    out = pivot_dataframe(df, "User", "Result")
    assert list(out.columns) == ["User", "0", "50126", "(null)"]
    assert _rows(out) == [["a", 2, 1, 0], ["b", 1, 0, 1], [None, 1, 0, 0]]
    assert isinstance(out.index, pd.RangeIndex)
    assert out.attrs[KQL_TYPES_ATTR] == {
        "User": "string",
        "0": "long",
        "50126": "long",
        "(null)": "long",
    }


def test_sum_values_and_missing_null(df):
    out = pivot_dataframe(df, "User", "Result", "Bytes")
    assert list(out.columns) == ["User", "0", "50126", "(null)"]
    assert _rows(out) == [["a", 3, 3, None], ["b", 4, None, 5], [None, 6, None, None]]
    assert out.attrs[KQL_TYPES_ATTR]["0"] == "long"


def test_fill_value(df):
    out = pivot_dataframe(df, "User", "Result", "Bytes", fill_value=0)
    assert _rows(out) == [["a", 3, 3, 0], ["b", 4, 0, 5], [None, 6, 0, 0]]


def test_mean_is_real(df):
    out = pivot_dataframe(df, "User", "App", "Bytes", agg_func="mean")
    assert out.attrs[KQL_TYPES_ATTR]["x"] == "real"
    assert out.attrs[KQL_TYPES_ATTR]["User"] == "string"
    assert _rows(out)[0] == ["a", 2.0, 2.0]


def test_callable_agg_has_no_type(df):
    out = pivot_dataframe(df, "User", "App", "Bytes", agg_func=lambda s: s.max())
    assert _rows(out)[0] == ["a", 3, 2]
    assert out.attrs[KQL_TYPES_ATTR] == {"User": "string"}


def test_multiple_values_and_columns(df):
    df["N"] = df["Bytes"] * 10
    df.attrs[KQL_TYPES_ATTR]["N"] = "long"
    out = pivot_dataframe(df, "User", ["App", "Result"], ["Bytes", "N"])
    assert list(out.columns)[:3] == ["User", "Bytes_x_0", "Bytes_x_50126"]
    assert "N_y_0" in out.columns
    assert "Bytes_x_(null)" in out.columns
    assert out.loc[0, "N_x_50126"] == 30
    assert out.attrs[KQL_TYPES_ATTR]["N_x_0"] == "long"


def test_null_keys_kept(df):
    out = pivot_dataframe(df, "User", "Result")
    assert out["User"].isna().sum() == 1
    assert "(null)" in out.columns


def test_totals_count(df):
    out = pivot_dataframe(df, "User", "Result", totals=True)
    assert list(out.columns) == ["User", "0", "50126", "(null)", "Total"]
    assert _rows(out) == [
        ["a", 2, 1, 0, 3],
        ["b", 1, 0, 1, 2],
        [None, 1, 0, 0, 1],
        ["Total", 4, 1, 1, 6],
    ]
    assert out.attrs[KQL_TYPES_ATTR]["Total"] == "long"


def test_totals_mean_uses_underlying_rows(df):
    out = pivot_dataframe(df, ["User", "App"], "Result", "Bytes", agg_func="mean", totals=True)
    last = out.iloc[-1]
    assert last["User"] == "Total"
    assert pd.isna(last["App"])
    assert last["Total"] == pytest.approx(df["Bytes"].mean())
    assert last["0"] == pytest.approx(df.loc[df["Result"] == "0", "Bytes"].mean())
    assert out.loc[0, "Total"] == pytest.approx(2.0)


def test_totals_multiple_values(df):
    df["N"] = 1
    df.attrs[KQL_TYPES_ATTR]["N"] = "long"
    out = pivot_dataframe(df, "User", "App", ["Bytes", "N"], totals=True)
    assert out.iloc[-1]["Bytes_Total"] == 21
    assert out.iloc[-1]["N_Total"] == 6
    assert out.attrs[KQL_TYPES_ATTR]["N_Total"] == "long"
    assert out.attrs[PIVOT_TOTALS_ATTR]["columns"] == ["Bytes_Total", "N_Total"]


def test_totals_metadata(df):
    out = pivot_dataframe(df, ["User", "App"], "Result", totals=True)
    assert out.attrs[PIVOT_TOTALS_ATTR] == {
        "columns": ["Total"],
        "row": len(out) - 1,
        "label_column": "User",
    }
    assert out.loc[out.attrs[PIVOT_TOTALS_ATTR]["row"], "User"] == "Total"


def test_no_totals_metadata_without_totals(df):
    df.attrs[PIVOT_TOTALS_ATTR] = {"columns": ["Bytes"], "row": 0, "label_column": "User"}
    assert PIVOT_TOTALS_ATTR not in pivot_dataframe(df, "User", "Result").attrs


def test_totals_metadata_empty(df):
    out = pivot_dataframe(df.iloc[0:0], "User", "Result", totals=True)
    assert out.attrs[PIVOT_TOTALS_ATTR] == {
        "columns": ["Total"],
        "row": None,
        "label_column": "User",
    }


def test_max_columns(df):
    with pytest.raises(ConfigurationError, match=r"3 distinct keys.*max_columns=2"):
        pivot_dataframe(df, "User", "Result", max_columns=2)
    assert pivot_dataframe(df, "User", "Result", max_columns=3).shape[1] == 4
    assert pivot_dataframe(df, "User", "Result", max_columns=None).shape[1] == 4


@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "3"])
def test_max_columns_invalid(df, bad):
    with pytest.raises(ConfigurationError, match="max_columns"):
        pivot_dataframe(df, "User", "Result", max_columns=bad)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"index": ""}, "index"),
        ({"index": []}, "index must not be empty"),
        ({"index": ["User", "User"]}, "repeat"),
        ({"index": 3}, "index"),
        ({"columns": "User"}, "more than once"),
        ({"values": "User"}, "more than once"),
        ({"values": "Nope"}, "available columns"),
        ({"index": "Nope"}, "available columns"),
        ({"values": "Bytes", "agg_func": ""}, "agg_func"),
        ({"values": "Bytes", "agg_func": 3}, "agg_func"),
        ({"values": "Bytes", "agg_func": "nonsense"}, "'nonsense'"),
        ({"agg_func": "sum"}, "need values"),
        ({"fill_value": 0}, "need values"),
        ({"totals": "yes"}, "totals"),
        ({"debug": 1}, "debug must be a bool"),
    ],
)
def test_validation(df, kwargs, match):
    args = {"index": "User", "columns": "Result"} | kwargs
    with pytest.raises(ConfigurationError, match=match):
        pivot_dataframe(df, **args)


def test_aggregation_failure_wrapped(df):
    with pytest.raises(ConfigurationError, match="'mean'"):
        pivot_dataframe(df, "User", "Result", "App", agg_func="mean")
    with pytest.raises(ConfigurationError, match="<lambda>"):
        pivot_dataframe(df, "User", "Result", "App", agg_func=lambda s: 1 / 0)


def test_df_must_be_dataframe():
    with pytest.raises(ConfigurationError, match="DataFrame"):
        pivot_dataframe([1], "a", "b")


def test_input_not_mutated(df):
    before = df.copy()
    attrs = {k: dict(v) for k, v in df.attrs.items()}
    pivot_dataframe(df, "User", "Result", "Bytes", totals=True)
    pivot_dataframe(df, "User", "Result", totals=True)
    pd.testing.assert_frame_equal(df, before)
    assert df.attrs == attrs


def test_empty(df):
    empty = df.iloc[0:0]
    out = pivot_dataframe(empty, "User", "Result")
    assert list(out.columns) == ["User"]
    assert len(out) == 0
    out = pivot_dataframe(empty, "User", "Result", "Bytes", totals=True)
    assert list(out.columns) == ["User", "Total"]
    assert out.attrs[KQL_TYPES_ATTR]["User"] == "string"


def test_header_collision_with_index(df):
    df = df.rename(columns={"Result": "R"})
    df["R2"] = "User"
    with pytest.raises(ConfigurationError, match="collide"):
        pivot_dataframe(df, "User", "R2")


def test_header_collision_between_headers():
    df = pd.DataFrame({"u": [1, 1], "a": ["x_y", "x"], "b": ["z", "y_z"]})
    with pytest.raises(ConfigurationError, match="collide"):
        pivot_dataframe(df, "u", ["a", "b"])


def test_null_label_collides_with_text():
    df = pd.DataFrame({"u": [1, 1], "c": ["(null)", None]})
    with pytest.raises(ConfigurationError, match="collide"):
        pivot_dataframe(df, "u", "c")


def test_total_collides_with_key():
    df = pd.DataFrame({"u": [1, 1], "c": ["Total", "b"]})
    with pytest.raises(ConfigurationError, match="collide"):
        pivot_dataframe(df, "u", "c", totals=True)


@pytest.mark.parametrize("totals", [False, True])
@pytest.mark.parametrize("values", [None, "Bytes", ["Bytes"]])
def test_renders_through_display_dataframe(df, totals, values, displayed):
    out = pivot_dataframe(df, "User", "Result", values, totals=totals)
    display_dataframe(out)
    html = displayed[-1]._repr_html_()
    assert "<table" in html
    assert re.search(r"<td[^>]*>a</td>", html)
    assert ("border-top: 2px solid" in html) is totals  # the totals row styling
    assert ("border-left: 2px solid" in html) is totals  # the totals column styling


def test_pivot_keeps_the_partial_flags(df):
    df.attrs["partial"] = True
    df.attrs["partial_windows"] = [("s", "e")]
    out = pivot_dataframe(df, "User", columns="App")
    assert out.attrs["partial"] is True
    assert out.attrs["partial_windows"] == [("s", "e")]


def test_empty_pivot_does_not_inherit_source_attrs():
    df = pd.DataFrame({"i": ["a"], "c": ["x"]}).iloc[0:0]
    df.attrs.update(visualization={"v": 1}, profile={"p": 1}, partial=True)
    out = pivot_dataframe(df, "i", "c")
    assert out.attrs == {"partial": True}


def test_totals_keep_non_first_index_dtypes():
    df = pd.DataFrame({"i": ["a", "b"], "j": [1, 2], "c": ["x", "y"]})
    out = pivot_dataframe(df, ["i", "j"], "c", totals=True)
    assert out["j"].dtype == "Int64"
    assert out["j"].tolist()[:2] == [1, 2]
    assert pd.isna(out["j"].iloc[-1])


def test_integer_cells_stay_integers_when_combinations_are_missing(df):
    out = pivot_dataframe(df, "User", "App", "Bytes")
    assert out["x"].dtype == "Int64"
    assert out["y"].dtype == "Int64"
    assert out["y"].tolist()[:2] == [2, pd.NA] or out["y"].isna().tolist()[1]
    big = pd.DataFrame({"i": ["a", "b"], "c": ["x", "y"], "v": [2**60 + 1, 1]})
    assert pivot_dataframe(big, "i", "c", "v")["x"].iloc[0] == 2**60 + 1


def test_integer_cells_with_totals_and_fill_value(df):
    out = pivot_dataframe(df, "User", "App", "Bytes", totals=True)
    assert out["Total"].tolist() == [6, 9, 6, 21]
    filled = pivot_dataframe(df, "User", "App", "Bytes", fill_value=0)
    assert filled["y"].tolist() == [2, 0, 6]
    assert pivot_dataframe(df, "User", "App", "Bytes", fill_value=0.5)["y"].iloc[1] == 0.5


def test_float_cells_stay_float(df):
    out = pivot_dataframe(df, "User", "App", "Bytes", agg_func="mean")
    assert out["y"].dtype == "float64"


def test_size_agg_func_counts_rows(df):
    out = pivot_dataframe(df, "User", "App", ["Bytes"], agg_func="size")
    assert _rows(out) == [["a", 2, 1], ["b", 2, None], [None, None, 1]]
    assert out.attrs[KQL_TYPES_ATTR]["x"] == "long"


def test_size_agg_func_with_several_values(df):
    out = pivot_dataframe(df, "User", "App", ["Bytes", "Result"], agg_func="size")
    assert out["Bytes_x"].tolist() == out["Result_x"].tolist()


def test_repeated_dataframe_column_is_rejected():
    df = pd.DataFrame([["a", "x", 1]], columns=["i", "c", "i"])
    with pytest.raises(ConfigurationError, match="more than once in the DataFrame"):
        pivot_dataframe(df, "i", "c")


def test_unused_repeated_column_is_fine():
    df = pd.DataFrame([["a", "x", 1, 2]], columns=["i", "c", "o", "o"])
    assert _rows(pivot_dataframe(df, "i", "c")) == [["a", 1]]


def test_none_kql_types_attr_is_tolerated(df):
    df.attrs[KQL_TYPES_ATTR] = None
    assert _rows(pivot_dataframe(df, "User", "App")) == [["a", 2, 1], ["b", 2, 0], [None, 0, 1]]


def test_empty_pivot_total_dtypes(df):
    empty = df.iloc[0:0]
    counted = pivot_dataframe(empty, "User", "Result", totals=True)
    assert counted["Total"].dtype == "int64"
    summed = pivot_dataframe(empty, "User", "Result", "Bytes", totals=True)
    assert summed["Total"].dtype == "float64"
    several = pivot_dataframe(empty, "User", "Result", ["Bytes", "App"], totals=True)
    assert list(several.columns) == ["User", "Bytes_Total", "App_Total"]
    assert several.dtypes.iloc[1:].eq("float64").all()


def test_empty_pivot_totals_metadata_has_no_row(df):
    out = pivot_dataframe(df.iloc[0:0], "User", "Result", totals=True)
    assert out.attrs[PIVOT_TOTALS_ATTR]["row"] is None


@pytest.mark.parametrize(
    ("series", "fill_value", "dtype"),
    [
        (pd.Series([1, 2], dtype="int64"), None, "Int64"),
        (pd.Series([1, 2], dtype="uint8"), 0, "Int64"),
        (pd.Series([1, 2], dtype="int64"), 0.5, "int64"),
        (pd.Series([1, 2], dtype="int64"), True, "int64"),
        (pd.Series([1.0, 2.0]), None, "float64"),
        (pd.Series([True, False]), None, "bool"),
    ],
)
def test_nullable_ints(series, fill_value, dtype):
    assert _nullable_ints(series, fill_value).dtype == dtype


def test_nullable_ints_leaves_other_dtypes_alone():
    strings = pd.Series(["a", "b"])
    assert _nullable_ints(strings, None).dtype == strings.dtype


@pytest.mark.parametrize(
    ("dtype", "expected"),
    [
        (np.dtype("int8"), "Int8"),
        (np.dtype("int64"), "Int64"),
        (np.dtype("uint8"), "UInt8"),
        (np.dtype("uint32"), "UInt32"),
        (np.dtype("bool"), "boolean"),
        (np.dtype("float64"), np.dtype("float64")),
        (np.dtype("object"), np.dtype("object")),
        (pd.Int64Dtype(), pd.Int64Dtype()),
        (pd.BooleanDtype(), pd.BooleanDtype()),
    ],
)
def test_with_nulls(dtype, expected):
    assert _with_nulls(dtype) == expected


def test_totals_keep_uint_and_bool_index_dtypes():
    df = pd.DataFrame(
        {
            "i": ["a", "b"],
            "u": pd.Series([1, 2], dtype="uint8"),
            "f": [True, False],
            "c": ["x", "y"],
        }
    )
    out = pivot_dataframe(df, ["i", "u", "f"], "c", totals=True)
    assert out["u"].dtype == "UInt8"
    assert out["f"].dtype == "boolean"
    assert out["u"].tolist()[:2] == [1, 2]
    assert pd.isna(out["u"].iloc[-1])
    assert pd.isna(out["f"].iloc[-1])


def test_column_keys_that_cannot_be_sorted_are_a_configuration_error():
    df = pd.DataFrame({"a": [1, 2], "k": [1, "x"], "v": [1, 2]})
    with pytest.raises(ConfigurationError, match="Cannot pivot on"):
        pivot_dataframe(df, "a", "k", "v")
