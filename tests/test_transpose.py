import pandas as pd
import pytest

from security_notebook_tools import display_dataframe, transpose_dataframe
from security_notebook_tools._exceptions import ConfigurationError
from security_notebook_tools._format import DEFAULT_MAX_ROWS, KQL_TYPES_ATTR


def test_columns_become_rows_and_rows_become_columns():
    df = pd.DataFrame({"User": ["b", "a"], "n": [1, 2]})
    out = transpose_dataframe(df)
    assert list(out.columns) == ["Column", "0", "1"]
    assert out.to_numpy().tolist() == [["User", "b", "a"], ["n", 1, 2]]
    assert isinstance(out.index, pd.RangeIndex)
    assert list(df.columns) == ["User", "n"]


def test_index_labels_become_headers():
    df = pd.DataFrame({"User": ["a", "b"], "n": [1, 2]}).set_index("User")
    out = transpose_dataframe(df)
    assert list(out.columns) == ["Column", "a", "b"]
    assert out.to_numpy().tolist() == [["n", 1, 2]]


def test_cells_keep_their_values():
    when = pd.Timestamp("2026-01-01", tz="UTC")
    big = 2**53 + 1
    df = pd.DataFrame({"i": [big], "r": [1.5], "b": [True], "t": [when], "s": [None]})
    cells = transpose_dataframe(df)["0"].tolist()
    assert cells[:4] == [big, 1.5, True, when]
    assert isinstance(cells[0], int)
    assert cells[2] is True
    assert pd.isna(cells[4])


def test_shared_kql_type_is_kept_and_mixed_types_are_not():
    df = pd.DataFrame({"a": [1], "b": [2]})
    df.attrs[KQL_TYPES_ATTR] = {"a": "long", "b": "long"}
    assert transpose_dataframe(df).attrs[KQL_TYPES_ATTR] == {"Column": "string", "0": "long"}
    df.attrs[KQL_TYPES_ATTR] = {"a": "long", "b": "real"}
    assert transpose_dataframe(df).attrs[KQL_TYPES_ATTR] == {"Column": "string"}


def test_only_partial_flags_are_carried_over():
    df = pd.DataFrame({"a": [1]})
    df.attrs.update(
        visualization={"v": 1}, profile={"p": 1}, partial=True, partial_windows=[("s", "e")]
    )
    assert transpose_dataframe(df).attrs == {
        KQL_TYPES_ATTR: {"Column": "string"},
        "partial": True,
        "partial_windows": [("s", "e")],
    }


def test_no_rows_and_no_columns():
    out = transpose_dataframe(pd.DataFrame({"a": [], "b": []}))
    assert out.to_numpy().tolist() == [["a"], ["b"]]
    out = transpose_dataframe(pd.DataFrame(index=[0, 1]))
    assert list(out.columns) == ["Column", "0", "1"]
    assert out.empty


def test_repeated_source_column_names():
    df = pd.DataFrame([[1, 2]], columns=["a", "a"])
    assert transpose_dataframe(df).to_numpy().tolist() == [["a", 1], ["a", 2]]


def test_result_formats(displayed):
    df = pd.DataFrame({"a<b>": ["x"], "n": [None]})
    display_dataframe(transpose_dataframe(df))
    html = displayed[-1]._repr_html_()
    assert "a&lt;b&gt;" in html


@pytest.mark.parametrize("index", [[0, 0], [1, "1"], ["Column", "x"]])
def test_colliding_headers_are_rejected(index):
    with pytest.raises(ConfigurationError, match="reset_index"):
        transpose_dataframe(pd.DataFrame({"a": [1, 2]}, index=index))


def test_invalid_arguments():
    with pytest.raises(ConfigurationError, match="DataFrame"):
        transpose_dataframe([1])
    with pytest.raises(ConfigurationError, match="debug"):
        transpose_dataframe(pd.DataFrame(), debug=1)


def test_debug_prints_the_call(capsys):
    df = pd.DataFrame({"a": [1]})
    transpose_dataframe(df)
    assert capsys.readouterr().out == ""
    transpose_dataframe(df, debug=True)
    out = capsys.readouterr().out
    assert " INFO security_notebook_tools.transpose: transpose_dataframe: started " in out


def test_rows_beyond_the_cap_are_dropped_with_a_warning():
    df = pd.DataFrame({"n": range(DEFAULT_MAX_ROWS + 2)})
    with pytest.warns(UserWarning, match=f"{DEFAULT_MAX_ROWS + 2:,} columns"):
        out = transpose_dataframe(df)
    assert len(out.columns) == DEFAULT_MAX_ROWS + 1
    assert len(df) == DEFAULT_MAX_ROWS + 2  # not modified


def test_rows_at_the_cap_do_not_warn(recwarn):
    transpose_dataframe(pd.DataFrame({"n": range(DEFAULT_MAX_ROWS)}))
    assert not recwarn.list
