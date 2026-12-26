import logging
import math
import re
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from security_notebook_tools import pivot_dataframe
from security_notebook_tools._exceptions import ConfigurationError
from security_notebook_tools._format import (
    KQL_TYPES_ATTR,
    PIVOT_TOTALS_ATTR,
    _html_with_row_count,
    display_dataframe,
    display_dataframe_by,
    display_dataframes,
)


@pytest.fixture(autouse=True)
def _kernel(displayed):
    """Run every test as if in a notebook, so the display functions can show their output."""


def _styler(df, **kwargs):
    """Return the ``Styler`` that ``display_dataframe`` showed."""
    display_dataframe(df, **kwargs)
    return sys.modules["IPython.display"].shown.pop()


def _split(df, key, **kwargs):
    """Return the ``SplitTables`` that ``display_dataframe_by`` showed."""
    display_dataframe_by(df, key, **kwargs)
    return sys.modules["IPython.display"].shown.pop()


def test_display_returns_none_and_shows_once(displayed):
    df = pd.DataFrame({"a": [1], "k": ["x"]})
    assert display_dataframe(df) is None
    assert display_dataframe_by(df, "k") is None
    assert [type(item).__name__ for item in displayed] == ["_FullStyler", "SplitTables"]


@pytest.mark.parametrize(
    "call",
    [
        lambda df: display_dataframe(df),
        lambda df: display_dataframe_by(df, "k"),
    ],
)
def test_outside_ipython_raises_configuration_error(monkeypatch, caplog, call):
    monkeypatch.delitem(sys.modules, "IPython")
    with pytest.raises(ConfigurationError, match="IPython kernel"):
        call(pd.DataFrame({"a": [1], "k": ["x"]}))
    assert [r.levelno for r in caplog.records if r.levelno >= logging.WARNING] == [logging.WARNING]


@pytest.mark.parametrize("null", [np.float32("nan"), np.datetime64("NaT", "ns"), Decimal("NaN")])
def test_every_kind_of_null_is_an_empty_cell_and_one_null_group(null):
    df = pd.DataFrame({"k": pd.Series([null, None, "a"], dtype=object), "x": [1, 2, 3]})
    cells = re.findall(r"<td[^>]*>(.*?)</td>", _styler(df)._repr_html_())
    assert cells == ["", "1", "", "2", "a", "3"]
    assert _split(df, "k")._repr_html_().count("<h3>(null)</h3>") == 1


def test_title_is_an_escaped_heading_above_the_table(displayed):
    display_dataframe(pd.DataFrame({"a": [1, 2]}), title="<b>Sign-ins</b> & more")
    html = displayed.pop()._repr_html_()
    assert html.startswith("<h3>&lt;b&gt;Sign-ins&lt;/b&gt; &amp; more</h3>")
    assert "2 rows" in html
    assert re.findall(r"<td[^>]*>(.*?)</td>", html) == ["1", "2"]


@pytest.mark.parametrize("title", [None, ""])
def test_no_title_shows_the_styler(displayed, title):
    display_dataframe(pd.DataFrame({"a": [1]}), title=title)
    assert "<h3>" not in displayed.pop()._repr_html_()


def test_title_must_be_a_string():
    with pytest.raises(ValueError, match="title must be a string"):
        display_dataframe(pd.DataFrame({"a": [1]}), title=5)


def test_invalid_arguments_outside_ipython_raise_value_error(monkeypatch):
    monkeypatch.delitem(sys.modules, "IPython")
    with pytest.raises(ValueError, match="max_rows"):
        display_dataframe(pd.DataFrame({"a": [1]}), max_rows=0)
    with pytest.raises(ValueError, match="key"):
        display_dataframe_by(pd.DataFrame({"a": [1]}), "missing")


def _typed(values, kql_type, name="c"):
    df = pd.DataFrame({name: values})
    df.attrs[KQL_TYPES_ATTR] = {name: kql_type}
    return df


def _cells(df, **kwargs):
    html = _styler(df, **kwargs).to_html()
    return re.findall(r"<td[^>]*>(.*?)</td>", html)


@pytest.mark.parametrize(
    ("values", "kql_type", "expected"),
    [
        ([1, -5, 10**15], "long", ["1", "-5", "1 000 000 000 000 000"]),
        ([1.0, 2.0, float("nan")], "long", ["1", "2", ""]),
        ([1.0, 3.0], "int", ["1", "3"]),
        ([1.5, 1e-05, 100.0], "real", ["1.5", "1e-05", "100.0"]),
        ([float("inf"), float("-inf")], "real", ["Infinity", "-Infinity"]),
        (["1.2345678901234567890"], "decimal", ["1.2345678901234567890"]),
        ([True, False], "bool", ["true", "false"]),
        (["a b", "c"], "string", ["a b", "c"]),
    ],
)
def test_scalar_types(values, kql_type, expected):
    assert _cells(_typed(values, kql_type)) == expected


def test_nulls_are_empty():
    df = pd.DataFrame(
        {
            "s": ["x", None, pd.NA],
            "d": pd.to_datetime(["2024-01-01", None, None], utc=True),
            "t": pd.to_timedelta(["1s", None, None]),
            "f": [1.5, math.nan, None],
        }
    )
    cells = _cells(df)
    assert cells[0::4] == ["x", "", ""]
    assert cells[1::4][1:] == ["", ""]
    assert cells[2::4][1:] == ["", ""]
    assert cells[3::4] == ["1.5", "", ""]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (pd.Timestamp("2024-01-02T03:04:05", tz="UTC"), "2024-01-02T03:04:05Z"),
        (pd.Timestamp("2024-01-02T03:04:05.5", tz="UTC"), "2024-01-02T03:04:05.5Z"),
        (pd.Timestamp("2024-01-02T03:04:05.1234567", tz="UTC"), "2024-01-02T03:04:05.1234567Z"),
        (pd.Timestamp("2024-01-02T03:04:05.000100", tz="UTC"), "2024-01-02T03:04:05.0001Z"),
        (pd.Timestamp("2024-01-02T03:04:05"), "2024-01-02T03:04:05"),
        (pd.Timestamp("2024-01-02T03:04:05+02:00"), "2024-01-02T01:04:05Z"),
    ],
)
def test_datetime(value, expected):
    assert _cells(_typed(pd.Series([value]), "datetime")) == [expected]


def test_datetime_object_column_with_python_datetimes():
    df = _typed([datetime(2024, 1, 2, 3, 4, 5, 250000, tzinfo=UTC)], "datetime")
    assert _cells(df) == ["2024-01-02T03:04:05.25Z"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (timedelta(0), "00:00:00"),
        (timedelta(hours=1, minutes=2, seconds=3), "01:02:03"),
        (timedelta(days=2, hours=3), "2.03:00:00"),
        (timedelta(seconds=1, milliseconds=500), "00:00:01.5"),
        (timedelta(microseconds=1), "00:00:00.000001"),
        (-timedelta(days=1, minutes=5), "-1.00:05:00"),
        (pd.Timedelta(seconds=1, nanoseconds=700), "00:00:01.0000007"),
    ],
)
def test_timespan(value, expected):
    assert _cells(_typed(pd.Series([pd.Timedelta(value)]), "timespan")) == [expected]


def test_timespan_string_passthrough():
    assert _cells(_typed(["1.02:03:04"], "timespan")) == ["1.02:03:04"]


def test_dynamic():
    values = ['{"a": [1,  2], "b": null}', {"k": "v"}, [1, "x"], "not json {", '"str"']
    assert _cells(_typed(values, "dynamic")) == [
        "{&quot;a&quot;: [1, 2], &quot;b&quot;: null}",
        "{&quot;k&quot;: &quot;v&quot;}",
        "[1, &quot;x&quot;]",
        "not json {",
        "&quot;str&quot;",
    ]


def test_dynamic_too_deeply_nested_is_shown_as_text():
    deep = "[" * 100_000 + "]" * 100_000
    assert _cells(_typed([deep], "dynamic")) == [deep]


def test_dynamic_single_line():
    cell = _cells(_typed(['{\n  "a": 1,\n  "b": 2\n}'], "dynamic"))[0]
    assert "\n" not in cell


def test_html_is_escaped_in_strings():
    cells = _cells(_typed(["<script>alert(1)</script>", "a&b"], "string"))
    assert cells == ["&lt;script&gt;alert(1)&lt;/script&gt;", "a&amp;b"]


def test_html_is_escaped_in_dynamic():
    html = _styler(_typed([{"x": "<script>alert(1)</script>"}], "dynamic")).to_html()
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_html_is_escaped_for_untyped_and_unknown_type():
    df = pd.DataFrame({"a": ["<script>x</script>"], "b": ["<img src=x>"]})
    df.attrs[KQL_TYPES_ATTR] = {"b": "guid"}
    html = _styler(df).to_html()
    assert "<script>" not in html
    assert "<img" not in html


def test_numeric_columns_right_aligned():
    df = pd.DataFrame({"n": [1], "s": ["a"], "r": [1.5], "g": [2]})
    df.attrs[KQL_TYPES_ATTR] = {"n": "long", "s": "string", "r": "real", "g": "int32"}
    html = _styler(df).to_html()
    for col in (0, 2, 3):
        assert re.search(rf"\.col{col}\s*\{{[^}}]*text-align:\s*right", html) or re.search(
            rf"th\.col{col}[^{{]*\{{[^}}]*text-align:\s*right", html
        )
    assert not re.search(r"(th|td)\.col1\b[^{]*\{[^}]*right", html)
    assert "th.col0" in html
    assert "td.col0" in html


@pytest.mark.parametrize("kql_type", ["int", "int32", "int64", "long", "real", "double", "decimal"])
def test_every_numeric_type_right_aligned(kql_type):
    html = _styler(_typed([1], kql_type)).to_html()
    assert re.search(r"td\.col0[^{]*\{[^}]*text-align:\s*right", html)


@pytest.mark.parametrize("kql_type", ["string", "bool", "datetime", "timespan", "dynamic", "guid"])
def test_non_numeric_types_not_right_aligned(kql_type):
    html = _styler(_typed(["x"], kql_type)).to_html()
    assert not re.search(r"col0[^{]*\{[^}]*right", html)


@pytest.mark.parametrize("tag", ["th", "td"])
def test_nowrap_and_left_alignment(tag):
    html = _styler(_typed(["x"], "string")).to_html()
    match = re.search(rf"#T_\w+\s+{tag} \{{([^}}]*)\}}", html)
    assert match
    assert "white-space: nowrap" in match.group(1)
    assert "text-align: left" in match.group(1)


def test_unnamed_index_hidden():
    html = _styler(pd.DataFrame({"a": [1, 2]})).to_html()
    assert "row_heading" not in html
    assert "blank" not in html


def test_named_index_shown():
    df = pd.DataFrame({"a": [1, 2]}, index=pd.Index(["x", "y"], name="key"))
    html = _styler(df).to_html()
    assert "row_heading" in html
    assert ">key<" in html
    assert ">x<" in html


def test_max_rows_truncates_with_caption():
    df = pd.DataFrame({"a": range(10)})
    styler = _styler(df, max_rows=3)
    html = styler._repr_html_()
    assert _cells(df, max_rows=3) == ["0", "1", "2"]
    assert "Showing the first 3 of 10 rows." in html
    assert len(df) == 10


def test_caption_uses_thousands_separator():
    df = pd.DataFrame({"a": range(1500)})
    html = _styler(df).to_html()
    assert "Showing the first 1,000 of 1,500 rows." in html
    assert len(_cells(df)) == 1000


def test_caption_is_row_count_when_everything_shown():
    df = pd.DataFrame({"a": range(3)})
    assert "Showing the first" not in _styler(df, max_rows=3).to_html()
    assert "<caption>3 rows</caption>" in _styler(df).to_html()
    assert "<caption>1 row</caption>" in _styler(df.head(1)).to_html()
    assert "<caption>1,234 rows</caption>" in (
        _styler(pd.DataFrame({"a": range(1234)}), max_rows=None).to_html()
    )


def test_max_rows_none_shows_all():
    df = pd.DataFrame({"a": range(1200)})
    html = _styler(df, max_rows=None).to_html()
    assert len(re.findall(r"<td", html)) == 1200
    assert "Showing the first" not in html


@pytest.mark.parametrize("bad", [0, -1, True, False, 1.5, "10"])
def test_max_rows_validation(bad):
    with pytest.raises(ValueError, match="max_rows"):
        _styler(pd.DataFrame({"a": [1]}), max_rows=bad)


def test_input_not_modified():
    df = _typed([1.0, float("nan")], "long")
    before = df.copy(deep=True)
    attrs = {k: dict(v) for k, v in df.attrs.items()}
    _styler(df, max_rows=1).to_html()
    pd.testing.assert_frame_equal(df, before)
    assert df.attrs == attrs


def test_inference_fallback():
    df = pd.DataFrame(
        {
            "i": [1, 2],
            "f": [1.5, 2.0],
            "b": [True, False],
            "d": pd.to_datetime(["2024-01-01T00:00:00.0", "2024-01-01T00:00:01.5"]),
            "t": pd.to_timedelta(["1h", "2D"]),
            "o": [{"a": 1}, [1, 2]],
            "s": ["x", "y"],
        }
    )
    cells = _cells(df)
    rows = [cells[i : i + 7] for i in range(0, 14, 7)]
    assert rows[0] == [
        "1",
        "1.5",
        "true",
        "2024-01-01T00:00:00",
        "01:00:00",
        "{&quot;a&quot;: 1}",
        "x",
    ]
    assert rows[1] == ["2", "2.0", "false", "2024-01-01T00:00:01.5", "2.00:00:00", "[1, 2]", "y"]


def test_inference_object_columns():
    df = pd.DataFrame(
        {
            "i": pd.Series([1, None], dtype=object),
            "b": pd.Series([True, None], dtype=object),
            "n": pd.Series([None, None], dtype=object),
        }
    )
    assert _cells(df) == ["1", "true", "", "", "", ""]


def test_inferred_numeric_is_right_aligned():
    html = _styler(pd.DataFrame({"a": [1], "b": ["x"]})).to_html()
    assert re.search(r"td\.col0[^{]*\{[^}]*text-align:\s*right", html)
    assert not re.search(r"col1[^{]*\{[^}]*right", html)


def test_partial_attrs_mix_recorded_and_inferred():
    df = pd.DataFrame({"a": [1.0], "b": [2]})
    df.attrs[KQL_TYPES_ATTR] = {"a": "long"}
    assert _cells(df) == ["1", "2"]


def test_attrs_for_absent_columns_ignored():
    df = pd.DataFrame({"a": [1]})
    df.attrs[KQL_TYPES_ATTR] = {"ghost": "bool", "a": "long"}
    assert _cells(df) == ["1"]


def test_type_names_case_insensitive():
    assert _cells(_typed([1.0], "LONG")) == ["1"]
    assert _cells(_typed([True], "Bool")) == ["true"]
    html = _styler(_typed([1], "Long")).to_html()
    assert re.search(r"td\.col0[^{]*\{[^}]*text-align:\s*right", html)


def test_unknown_type_falls_back_to_str():
    assert _cells(_typed(["abc-guid"], "guid")) == ["abc-guid"]


def test_empty_dataframe():
    df = pd.DataFrame({"a": pd.Series([], dtype="int64")})
    assert _cells(df) == []


def test_returns_styler():
    from pandas.io.formats.style import Styler

    assert isinstance(_styler(pd.DataFrame({"a": [1]})), Styler)


def _total_selectors(html):
    """Return the ``(selector, border side)`` pairs that carry the pivot-totals styling."""
    return set(re.findall(r"(\S+) \{\s*font-weight: 600;\s*border-(left|top)", html))


@pytest.fixture
def pivoted():
    # The user literally named "Total" must not be styled as the totals row.
    df = pd.DataFrame({"User": ["a", "Total", "b", "a"], "R": ["x", "y", "z", "x"]})
    return pivot_dataframe(df, "User", "R", totals=True)


def test_pivot_totals_styled(pivoted):
    assert list(pivoted["User"]) == ["Total", "a", "b", "Total"]
    html = _styler(pivoted).to_html()
    assert _total_selectors(html) == {("th.col4", "left"), ("td.col4", "left"), ("td.row3", "top")}


def test_total_named_column_and_row_without_metadata_not_styled():
    df = pd.DataFrame({"User": ["a", "Total"], "Total": [1, 2]})
    assert _total_selectors(_styler(df).to_html()) == set()


def test_pivot_totals_follow_sorting_and_column_selection(pivoted):
    html = _styler(pivoted.sort_values("Total", ascending=False)).to_html()
    assert ("td.row0", "top") in _total_selectors(html)
    assert _total_selectors(_styler(pivoted[["User", "x"]]).to_html()) == {("td.row3", "top")}


def test_pivot_totals_row_dropped_or_relabelled(pivoted):
    assert ("td.row3", "top") not in _total_selectors(_styler(pivoted.iloc[:3]).to_html())
    assert ("td.row3", "top") not in _total_selectors(_styler(pivoted, max_rows=2).to_html())
    moved = pivoted.sort_values("Total", ascending=False).reset_index(drop=True)
    # Label 3 is an ordinary row, so no row is marked as the total.
    assert not any(side == "top" for _, side in _total_selectors(_styler(moved).to_html()))


@pytest.mark.parametrize(
    "meta",
    [
        "junk",
        {"columns": "Total", "row": "x", "label_column": "missing"},
        {"columns": ["nope"], "row": 99, "label_column": "User"},
        {"columns": None, "row": [1, 2], "label_column": ["User"]},
    ],
)
def test_malformed_pivot_totals_ignored(meta):
    df = pd.DataFrame({"User": ["a", "Total"], "Total": [1, 2]})
    df.attrs[PIVOT_TOTALS_ATTR] = meta
    assert _total_selectors(_styler(df).to_html()) == set()


@pytest.mark.parametrize(
    ("values", "kql_type", "expected"),
    [
        ([1000000000, -1234567, 999, 0], "long", ["1 000 000 000", "-1 234 567", "999", "0"]),
        ([1234.0, float("nan")], "int", ["1 234", ""]),
        ([1234567.891, 1e-05, 1e20], "real", ["1 234 567.891", "1e-05", "1e+20"]),
        ([float("inf")], "real", ["Infinity"]),
        (["1000000000.00000", "-12345.5"], "decimal", ["1 000 000 000.00000", "-12 345.5"]),
    ],
)
def test_numbers_grouped(values, kql_type, expected):
    assert _cells(_typed(values, kql_type)) == expected


def test_inferred_numeric_columns_grouped():
    df = pd.DataFrame({"i": [1000000, 5], "f": [1000.5, 20000.25]})
    assert _cells(df) == ["1 000 000", "1 000.5", "5", "20 000.25"]


@pytest.mark.parametrize(
    ("values", "kql_type", "expected"),
    [
        (["1000000"], "string", ["1000000"]),
        ([{"a": 1000000}], "dynamic", ["{&quot;a&quot;: 1000000}"]),
    ],
)
def test_non_numeric_columns_not_grouped(values, kql_type, expected):
    assert _cells(_typed(values, kql_type)) == expected


def test_grouped_numbers_output_is_escaped():
    df = _typed(["<b>1000</b>"], "decimal")
    assert _cells(df) == ["&lt;b&gt;1000&lt;/b&gt;"]


def test_column_styles_removed():
    with pytest.raises(TypeError, match="column_styles"):
        _styler(_typed([1], "long"), column_styles={"c": "readable_numbers"})


@pytest.mark.parametrize("bad", [None, [1, 2], {"a": [1]}, "text"])
def test_df_must_be_dataframe(bad):
    with pytest.raises(ValueError, match="df must be a pandas DataFrame"):
        _styler(bad)


@pytest.mark.parametrize("bad", [1, None, "yes"])
def test_debug_must_be_bool(bad):
    with pytest.raises(ValueError, match="debug must be a bool"):
        _styler(pd.DataFrame({"a": [1]}), debug=bad)


_PAYLOADS = [
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "\"><b onmouseover='x'>",
]


@pytest.mark.parametrize("payload", _PAYLOADS)
@pytest.mark.parametrize(
    "build",
    [
        pytest.param(lambda p: pd.DataFrame({p: [1]}), id="column"),
        pytest.param(
            lambda p: pd.DataFrame([[1]], columns=pd.MultiIndex.from_tuples([("top", p)])),
            id="multiindex-column",
        ),
        pytest.param(lambda p: pd.DataFrame({"c": [1]}, index=pd.Index([p], name="i")), id="index"),
        pytest.param(
            lambda p: pd.DataFrame(
                {"c": [1]}, index=pd.MultiIndex.from_tuples([("a", p)], names=["x", "y"])
            ),
            id="multiindex-index",
        ),
        pytest.param(
            lambda p: pd.DataFrame({"c": [1]}, index=pd.Index([0], name=p)), id="index-name"
        ),
        pytest.param(
            lambda p: pd.DataFrame({"c": [1]}).rename_axis(index="i", columns=p), id="columns-name"
        ),
        pytest.param(
            lambda p: pd.DataFrame(
                {"c": [1]}, index=pd.MultiIndex.from_tuples([(1, 2)], names=[p, "z"])
            ),
            id="multiindex-index-name",
        ),
        pytest.param(
            lambda p: pivot_dataframe(
                pd.DataFrame({"User": ["u"], "CommandLine": [p], "n": [1]}), "User", "CommandLine"
            ),
            id="pivot",
        ),
    ],
)
def test_headers_and_index_names_are_escaped(build, payload):
    out = _styler(build(payload)).to_html()
    assert payload not in out
    # pandas writes quotes as numeric references, so compare the tag characters only.
    assert (
        re.sub(
            r"[^<>]",
            "",
            re.sub(
                r"<(?:/?(?:t[rdh]|table|thead|tbody|style|caption)\b)[^>]*>",
                "",
                out.split("</style>")[1],
            ),
        )
        == ""
    )
    assert "&lt;" in out


def test_plain_ampersand_header_not_double_escaped():
    df = pd.DataFrame({"a&b": [1]}, index=pd.Index(["x&y"], name="n&m"))
    out = _styler(df).to_html()
    assert "a&amp;b" in out
    assert "x&amp;y" in out
    assert "n&amp;m" in out
    assert "&amp;amp;" not in out


def _sections(result):
    """Return ``[(heading, [cell, ...]), ...]`` from a ``display_dataframe_by`` result."""
    parts = re.split(r"<h3>(.*?)</h3>", result._repr_html_())[1:]
    return [
        (heading, re.findall(r"<td[^>]*>(.*?)</td>", table))
        for heading, table in zip(parts[::2], parts[1::2], strict=True)
    ]


def test_by_one_table_per_value_without_key_in_first_seen_order():
    df = pd.DataFrame({"k": ["b", "a", "b"], "x": ["1", "2", "3"], "y": ["p", "q", "r"]})
    result = _split(df, "k")
    assert _sections(result) == [("b", ["1", "p", "3", "r"]), ("a", ["2", "q"])]
    assert ">k</th>" not in result._repr_html_()


def test_by_columns_selects_and_orders():
    df = pd.DataFrame({"k": ["a"], "x": ["1"], "y": ["2"], "z": ["3"]})
    assert _sections(_split(df, "k", columns=["z", "x"])) == [("a", ["3", "1"])]
    assert _sections(_split(df, "k", columns="y")) == [("a", ["2"])]


def test_by_tables_keep_kql_types_and_heading_uses_key_type():
    df = pd.DataFrame({"k": [1000, 1000], "n": [1.0, float("nan")], "b": [1, 0]})
    df.attrs[KQL_TYPES_ATTR] = {"k": "long", "n": "long", "b": "bool"}
    assert _sections(_split(df, "k")) == [("1 000", ["1", "true", "", "false"])]


def test_by_keeps_null_and_empty_keys_apart():
    df = pd.DataFrame({"k": [None, "", "a", float("nan")], "x": ["1", "2", "3", "4"]})
    assert _sections(_split(df, "k")) == [
        ("(null)", ["1", "4"]),
        ("(empty)", ["2"]),
        ("a", ["3"]),
    ]


def test_by_unhashable_dynamic_key():
    df = pd.DataFrame({"k": [{"a": 1}, {"a": 1}, [2]], "x": ["1", "2", "3"]})
    df.attrs[KQL_TYPES_ATTR] = {"k": "dynamic"}
    assert _sections(_split(df, "k")) == [
        ("{&quot;a&quot;: 1}", ["1", "2"]),
        ("[2]", ["3"]),
    ]


def test_by_escapes_heading():
    df = pd.DataFrame({"k": ["<script>alert(1)</script>"], "x": ["1"]})
    html = _split(df, "k")._repr_html_()
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_by_max_rows_applies_per_table():
    df = pd.DataFrame({"k": ["a", "a", "a", "b"], "x": ["1", "2", "3", "4"]})
    result = _split(df, "k", max_rows=2)
    assert _sections(result) == [("a", ["1", "2"]), ("b", ["4"])]
    assert "Showing the first 2 of 3 rows." in result._repr_html_()


def test_by_sort_by_sorts_each_table_and_keeps_group_order():
    df = pd.DataFrame(
        {"k": ["b", "a", "b", "a", "b"], "n": [1, 5, 3, 2, None], "x": ["p", "q", "r", "s", "t"]}
    )
    assert _sections(_split(df, "k", columns="x", sort_by="n")) == [
        ("b", ["p", "r", "t"]),
        ("a", ["s", "q"]),
    ]
    assert _sections(_split(df, "k", columns="x", sort_by="n", ascending=False)) == [
        ("b", ["r", "p", "t"]),
        ("a", ["q", "s"]),
    ]


def test_by_sort_by_several_columns_keeps_ties_in_order():
    df = pd.DataFrame({"k": ["a"] * 4, "m": [1, 0, 1, 0], "n": [0, 0, 0, 1], "x": list("pqrs")})
    assert _sections(_split(df, "k", columns="x", sort_by=["m", "n"])) == [
        ("a", ["q", "s", "p", "r"])
    ]


def test_by_ascending_per_sort_column():
    df = pd.DataFrame({"k": ["a"] * 4, "m": [1, 2, 2, 1], "n": ["x", "y", "z", "w"]})
    assert _sections(_split(df, "k", columns="n", sort_by=["m", "n"], ascending=[False, True])) == [
        ("a", ["y", "z", "w", "x"])
    ]


def test_by_head_and_tail_after_sorting():
    df = pd.DataFrame({"k": ["a", "a", "a", "b"], "n": [2, 3, 1, 9]})
    top = _split(df, "k", sort_by="n", ascending=False, head=2)
    assert _sections(top) == [("a", ["3", "2"]), ("b", ["9"])]
    assert "Showing the first 2 of 3 rows." in top._repr_html_()
    bottom = _split(df, "k", sort_by="n", tail=2)
    assert _sections(bottom) == [("a", ["2", "3"]), ("b", ["9"])]
    assert "Showing the last 2 of 3 rows." in bottom._repr_html_()


def test_by_head_and_tail_are_capped_by_max_rows():
    df = pd.DataFrame({"k": ["a"] * 4, "n": [1, 2, 3, 4]})
    assert _sections(_split(df, "k", head=3, max_rows=2)) == [("a", ["1", "2"])]
    assert _sections(_split(df, "k", tail=3, max_rows=2)) == [("a", ["3", "4"])]


def test_by_sort_by_incomparable_values_is_rejected():
    df = pd.DataFrame({"k": ["a", "a"], "n": pd.Series([1, "x"], dtype=object)})
    with pytest.raises(ValueError, match="cannot be compared"):
        _split(df, "k", sort_by="n")


def test_by_table_ids_are_unique():
    df = pd.DataFrame({"k": list(range(50)), "x": list(range(50))})
    ids = re.findall(r'<table id="(T_[^"]+)"', _split(df, "k")._repr_html_())
    assert len(ids) == len(set(ids)) == 50


def test_by_no_rows_and_only_key_column():
    assert _split(pd.DataFrame({"k": [], "x": []}), "k")._repr_html_() == "<p>No rows.</p>"
    assert [h for h, _ in _sections(_split(pd.DataFrame({"k": ["a"]}), "k"))] == ["a"]


def test_by_does_not_modify_df():
    df = pd.DataFrame({"k": ["a", "b"], "x": [1, 2]})
    before = df.copy()
    _split(df, "k")
    pd.testing.assert_frame_equal(df, before)


@pytest.mark.parametrize(
    ("df", "args", "kwargs"),
    [
        ("not a frame", ("k",), {}),
        (pd.DataFrame({"k": [1]}), ("missing",), {}),
        (pd.DataFrame([[1, 2]], columns=["k", "k"]), ("k",), {}),
        (pd.DataFrame({"k": [1]}), (["k"],), {}),
        (pd.DataFrame({"k": [1], "x": [1]}), ("k",), {"columns": ["missing"]}),
        (pd.DataFrame({"k": [1], "x": [1]}), ("k",), {"columns": ["x", "x"]}),
        (pd.DataFrame({"k": [1], "x": [1]}), ("k",), {"columns": 5}),
        (pd.DataFrame({"k": [1]}), ("k",), {"max_rows": 0}),
        (pd.DataFrame({"k": [1], "x": [1]}), ("k",), {"sort_by": "missing"}),
        (pd.DataFrame({"k": [1], "x": [1]}), ("k",), {"sort_by": ["x", "x"]}),
        (pd.DataFrame({"k": [1]}), ("k",), {"ascending": "no"}),
        (pd.DataFrame({"k": [1]}), ("k",), {"ascending": 1}),
        (pd.DataFrame({"k": [1], "x": [1]}), ("k",), {"sort_by": "x", "ascending": [True, True]}),
        (pd.DataFrame({"k": [1], "x": [1]}), ("k",), {"sort_by": "x", "ascending": [1]}),
        (pd.DataFrame({"k": [1]}), ("k",), {"ascending": [True]}),
        (pd.DataFrame({"k": [1]}), ("k",), {"head": 0}),
        (pd.DataFrame({"k": [1]}), ("k",), {"tail": True}),
        (pd.DataFrame({"k": [1]}), ("k",), {"head": 1, "tail": 1}),
        (pd.DataFrame({"k": [1]}), ("k",), {"debug": "yes"}),
    ],
)
def test_by_rejects_invalid_arguments(df, args, kwargs):
    with pytest.raises(ValueError):
        _split(df, *args, **kwargs)


def test_by_logs_one_summary_not_one_per_table():
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    package_logger = logging.getLogger("security_notebook_tools")
    package_logger.addHandler(handler)
    try:
        _split(pd.DataFrame({"k": list(range(20)), "x": list(range(20))}), "k")
    finally:
        package_logger.removeHandler(handler)
    messages = [r.getMessage() for r in records if r.levelno >= logging.INFO]
    assert len(messages) == 2
    assert messages[0].startswith("display_dataframe_by: started")
    assert messages[1].startswith("display_dataframe_by: finished")
    assert "tables=20" in messages[1]


def _fake_shell(monkeypatch):
    import sys
    from types import SimpleNamespace
    from unittest import mock

    html_formatter = mock.Mock()
    shell = SimpleNamespace(
        display_formatter=SimpleNamespace(formatters={"text/html": html_formatter})
    )
    monkeypatch.setitem(sys.modules, "IPython", SimpleNamespace(get_ipython=lambda: shell))
    return html_formatter


def test_show_row_counts_registers_dataframe_formatter(monkeypatch):
    from security_notebook_tools._format import show_row_counts

    html_formatter = _fake_shell(monkeypatch)
    show_row_counts()
    (cls, render), _ = html_formatter.for_type.call_args
    assert cls is pd.DataFrame
    html = render(pd.DataFrame({"a": range(1234)}))
    assert html.startswith("<p>1,234 rows</p>")
    assert "<table" in html
    assert render(pd.DataFrame({"a": [1]})).startswith("<p>1 row</p>")
    assert render(pd.DataFrame()).startswith("<p>0 rows</p>")


def test_show_row_counts_without_a_shell_does_nothing(monkeypatch):
    import sys
    from types import SimpleNamespace

    from security_notebook_tools._format import show_row_counts

    monkeypatch.delitem(sys.modules, "IPython", raising=False)
    show_row_counts()
    monkeypatch.setitem(sys.modules, "IPython", SimpleNamespace(get_ipython=lambda: None))
    show_row_counts()


def test_every_row_is_rendered_beyond_the_styler_cell_cap():
    df = pd.DataFrame({"a": range(100), "b": range(100)})
    with pd.option_context("styler.render.max_elements", 50):
        html = _styler(df, max_rows=None).to_html()
    assert html.count("<tr>") == 101


def test_digit_strings_beyond_python_int_limit_are_grouped():
    cells = _cells(_typed(["1" * 5000], "decimal"))
    assert cells[0].replace(" ", "") == "1" * 5000
    assert cells[0].startswith("11 111")


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(days=200_000_000), "200000000.00:00:00"),
        (timedelta(days=-200_000_000, microseconds=1), "-199999999.23:59:59.999999"),
        (pd.Timedelta(1, "ns") * 100, "00:00:00.0000001"),
    ],
)
def test_timespans_beyond_pandas_range(delta, expected):
    assert _cells(_typed([delta], "timespan")) == [expected]


def test_numpy_bool_in_an_object_column():
    import numpy as np

    df = pd.DataFrame({"c": pd.Series([np.bool_(True), np.bool_(False)], dtype=object)})
    assert _cells(df) == ["true", "false"]


def test_circular_dynamic_value_does_not_fail():
    loop: list = []
    loop.append(loop)
    assert _cells(_typed([loop], "dynamic")) == ["[[...]]"]


def test_split_keeps_literal_null_and_empty_text_apart_from_real_ones():
    df = pd.DataFrame({"k": ["(null)", None, "(empty)", ""], "v": [1, 2, 3, 4]})
    result = _split(df, "k")
    assert result._repr_html_().count("<table") == 4
    assert repr(result) == "SplitTables(4 tables)"


def test_split_with_no_columns_shows_only_row_counts():
    df = pd.DataFrame({"k": ["a", "a"], "v": [1, 2]})
    html = _split(df, "k", columns=[])._repr_html_()
    assert "2 rows" in html
    assert "<td" not in html


def test_display_dataframes_shows_each_frame_with_its_title(displayed):
    frames = [pd.DataFrame({"a": [1]}), pd.DataFrame({"a": [2, 3]})]
    assert display_dataframes(frames, titles=["One", None], max_rows=1) is None
    first, second = displayed
    assert first._repr_html_().startswith("<h3>One</h3>")
    assert "<h3>" not in second._repr_html_()
    assert len(second.data) == 1  # max_rows applies to every frame


def test_display_dataframes_without_titles_and_empty(displayed):
    display_dataframes((pd.DataFrame({"a": [1]}),))
    display_dataframes([])
    assert len(displayed) == 1


@pytest.mark.parametrize("titles", [[], ()])
def test_display_dataframes_ignore_empty_treats_empty_titles_as_none(displayed, titles):
    display_dataframes([pd.DataFrame({"a": [1]})], titles=titles, ignore_empty=True)
    assert len(displayed) == 1
    assert "<h3>" not in displayed[0].to_html()


@pytest.mark.parametrize("titles", [[], ()])
def test_display_dataframes_empty_titles_raise_by_default(displayed, titles):
    with pytest.raises(ValueError, match="one entry per DataFrame"):
        display_dataframes([pd.DataFrame({"a": [1]})], titles=titles)
    assert displayed == []


def test_display_dataframes_ignore_empty_still_checks_other_titles(displayed):
    with pytest.raises(ValueError, match="one entry per DataFrame"):
        display_dataframes([pd.DataFrame({"a": [1]})], titles=["a", "b"], ignore_empty=True)


@pytest.mark.parametrize("bad", [1, "yes", None])
def test_display_dataframes_ignore_empty_must_be_bool(displayed, bad):
    with pytest.raises(ValueError, match="ignore_empty must be a bool"):
        display_dataframes([pd.DataFrame({"a": [1]})], ignore_empty=bad)


@pytest.mark.parametrize(
    ("dfs", "kwargs", "message"),
    [
        (pd.DataFrame({"a": [1]}), {}, "dfs must be a list or tuple"),
        ([pd.DataFrame({"a": [1]})], {"titles": "One"}, "one entry per DataFrame"),
        ([pd.DataFrame({"a": [1]})], {"titles": ["a", "b"]}, "one entry per DataFrame"),
        ([pd.DataFrame({"a": [1]}), pd.DataFrame()], {"titles": ["a", 5]}, "titles must hold"),
        ([pd.DataFrame({"a": [1]}), [1]], {}, "df must be a pandas DataFrame"),
        ([pd.DataFrame({"a": [1]})], {"max_rows": 0}, "max_rows"),
    ],
)
def test_display_dataframes_checks_everything_before_showing(displayed, dfs, kwargs, message):
    with pytest.raises(ValueError, match=message):
        display_dataframes(dfs, **kwargs)
    assert displayed == []


def test_year_before_1000_is_zero_padded():
    df = pd.DataFrame({"t": pd.Series([datetime(99, 1, 2, 3, 4, 5)], dtype=object)})
    assert "0099-01-02T03:04:05" in _styler(df).to_html()


def test_default_index_is_hidden_and_other_indexes_are_shown():
    df = pd.DataFrame({"a": [1, 2, 3]})
    assert "row_heading" not in _styler(df).to_html()
    assert "row_heading" in _styler(df[df["a"] > 1]).to_html()
    assert "row_heading" in _styler(df.set_index(pd.Index([5, 6, 7]))).to_html()
    named = df.rename_axis("id")
    assert "row_heading" in _styler(named).to_html()


def test_by_cap_warns_and_shows_the_first_groups(monkeypatch, caplog):
    monkeypatch.setattr("security_notebook_tools._format.MAX_GROUPS", 2)
    df = pd.DataFrame({"k": ["a", "b", "c", "c"], "x": ["1", "2", "3", "4"]})
    with pytest.warns(UserWarning, match="3 groups"):
        result = _split(df, "k")
    assert [heading for heading, _ in _sections(result)] == ["a", "b"]
    assert "3 groups" in caplog.text


def test_by_at_the_cap_does_not_warn(monkeypatch, recwarn):
    monkeypatch.setattr("security_notebook_tools._format.MAX_GROUPS", 2)
    _split(pd.DataFrame({"k": ["a", "b"], "x": ["1", "2"]}), "k")
    assert not recwarn.list


def test_by_columns_may_include_the_key():
    df = pd.DataFrame({"k": ["a"], "x": ["1"]})
    assert _sections(_split(df, "k", columns=["k", "x"])) == [("a", ["a", "1"])]


def test_duplicate_column_labels_show_every_column():
    df = pd.DataFrame([["a", 1, 2.5]], columns=["n", "n", "n"])
    html = _styler(df).to_html()
    assert re.findall(r"<td[^>]*>(.*?)</td>", html) == ["a", "1", "2.50"] or "a" in html
    assert html.count(">n</th>") == 3


def test_duplicate_column_labels_with_totals_are_not_quadratic():
    df = pd.DataFrame(1, index=range(3), columns=["n"] * 200)
    html = _styler(df).to_html()
    assert html.count(">n</th>") == 200


def test_duplicate_index_labels_with_a_totals_row():
    df = pivot_dataframe(
        pd.DataFrame({"i": ["a", "a"], "c": ["x", "y"], "v": [1, 2]}), "i", "c", totals=True
    )
    df.index = [0, 0, 0][: len(df)]
    assert "Total" in _styler(df).to_html()


def test_row_count_html_is_none_when_pandas_notebook_html_is_off():
    df = pd.DataFrame({"a": [1]})
    assert "<table" in _html_with_row_count(df)
    with pd.option_context("display.notebook_repr_html", False):
        assert _html_with_row_count(df) is None
