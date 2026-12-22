import os
from datetime import timedelta
from unittest import mock

import pytest

import security_notebook_tools as snt
from security_notebook_tools import _query, _sentinel
from security_notebook_tools._exceptions import ConfigurationError
from security_notebook_tools._tablepolicy import TablePolicy


@pytest.mark.parametrize("as_str", [False, True])
def test_runs_file_text_unchanged(sentinel, tmp_path, as_str):
    kql = "T\n| where X == 'é'\n| take 5\n"
    file = tmp_path / "q.kql"
    file.write_bytes(kql.encode())
    df = snt.exec_query_file(str(file) if as_str else file)
    assert list(df.columns) == ["a"]
    args = sentinel[0].return_value.query_tables.call_args.args
    assert args[0] == kql


def test_strips_utf8_bom(sentinel, tmp_path):
    file = tmp_path / "q.kql"
    file.write_bytes(b"\xef\xbb\xbfT | take 1")
    snt.exec_query_file(file)
    assert sentinel[0].return_value.query_tables.call_args.args[0] == "T | take 1"


def test_uppercase_suffix_accepted(sentinel, tmp_path):
    file = tmp_path / "q.KQL"
    file.write_text("T")
    snt.exec_query_file(file)
    sentinel[0].return_value.query_tables.assert_called_once()


def test_forwards_arguments(tmp_path):
    file = tmp_path / "q.kql"
    file.write_text("T | take 1")
    span = timedelta(days=3)
    with mock.patch("security_notebook_tools._query.exec_query") as eq:
        result = snt.exec_query_file(
            file,
            span,
            append="| take 1",
            target="adx",
            timeout=60,
            cache=False,
            raise_on_partial=True,
            debug=True,
            profile=True,
            parse_dynamic=True,
        )
    assert result is eq.return_value
    eq.assert_called_once_with(
        "T | take 1",
        span,
        append="| take 1",
        target="adx",
        timeout=60,
        cache=False,
        raise_on_partial=True,
        debug=True,
        profile=True,
        parse_dynamic=True,
    )
    with mock.patch("security_notebook_tools._query.exec_query") as eq:
        snt.exec_query_file(file)
    eq.assert_called_once_with(
        "T | take 1",
        None,
        append=None,
        target="sentinel",
        timeout=300,
        cache=True,
        raise_on_partial=False,
        debug=False,
        profile=False,
        parse_dynamic=False,
    )


@pytest.mark.parametrize("name", ["q.txt", "q", "q.kql.txt", "q.kqlx"])
def test_wrong_suffix(sentinel, tmp_path, name):
    file = tmp_path / name
    file.write_text("T")
    with pytest.raises(ConfigurationError, match=r"\.kql"):
        snt.exec_query_file(file)
    sentinel[0].return_value.query_tables.assert_not_called()


@pytest.mark.parametrize("bad", [1, None, b"q.kql"])
def test_non_path_type(sentinel, bad):
    with pytest.raises(ConfigurationError, match="str or os.PathLike"):
        snt.exec_query_file(bad)
    sentinel[0].return_value.query_tables.assert_not_called()


def test_missing_file(sentinel, tmp_path):
    with pytest.raises(ConfigurationError, match="Could not read") as info:
        snt.exec_query_file(tmp_path / "missing.kql")
    assert isinstance(info.value.__cause__, OSError)
    assert isinstance(info.value, ValueError)
    sentinel[0].return_value.query_tables.assert_not_called()


def test_directory(sentinel, tmp_path):
    (tmp_path / "x.kql").mkdir()
    with pytest.raises(ConfigurationError, match="Could not read.*not a regular file"):
        snt.exec_query_file(tmp_path / "x.kql")
    sentinel[0].return_value.query_tables.assert_not_called()


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root ignores file permissions"
)
def test_unreadable_file(sentinel, tmp_path):
    file = tmp_path / "q.kql"
    file.write_text("T")
    file.chmod(0)
    try:
        with pytest.raises(ConfigurationError, match="Could not read") as info:
            snt.exec_query_file(file)
    finally:
        file.chmod(0o600)
    assert isinstance(info.value.__cause__, PermissionError)
    sentinel[0].return_value.query_tables.assert_not_called()


def test_file_over_size_cap_is_refused(sentinel, tmp_path):
    file = tmp_path / "q.kql"
    file.write_bytes(b"T" * (_query.MAX_FILE_BYTES + 1))
    with pytest.raises(ConfigurationError, match="at most"):
        snt.exec_query_file(file)
    sentinel[0].return_value.query_tables.assert_not_called()


def test_file_at_size_cap_is_read(sentinel, tmp_path):
    file = tmp_path / "q.kql"
    file.write_bytes(b"T" * _query.MAX_FILE_BYTES)
    snt.exec_query_file(file)
    assert len(sentinel[0].return_value.query_tables.call_args.args[0]) == _query.MAX_FILE_BYTES


def test_cost_guard_applies_to_file_text(sentinel_env, tmp_path):
    policy = TablePolicy(
        customer_id="11111111-1111-1111-1111-111111111111",
        tables={"signinlogs": ("SigninLogs", "Analytics"), "basic_cl": ("Basic_CL", "Basic")},
    )
    file = tmp_path / "q.kql"
    file.write_text("SigninLogs | union Basic_CL")
    with (
        mock.patch("security_notebook_tools._query.get_credential"),
        mock.patch.object(_sentinel, "LogsQueryClient") as sdk,
        mock.patch.object(_sentinel, "get_policy", return_value=policy),
        pytest.raises(ConfigurationError, match="Basic_CL"),
    ):
        snt.exec_query_file(file)
    sdk.return_value.query_workspace.assert_not_called()


def test_null_byte_in_path(sentinel):
    with pytest.raises(ConfigurationError, match="Could not read") as info:
        snt.exec_query_file("a\x00b.kql")
    assert isinstance(info.value.__cause__, ValueError)
    sentinel[0].return_value.query_tables.assert_not_called()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_named_pipe_is_refused_without_opening_it(sentinel, tmp_path):
    os.mkfifo(tmp_path / "x.kql")  # opening it for reading would block forever
    with pytest.raises(ConfigurationError, match="not a regular file"):
        snt.exec_query_file(tmp_path / "x.kql")
    sentinel[0].return_value.query_tables.assert_not_called()


def test_invalid_utf8(sentinel, tmp_path):
    file = tmp_path / "q.kql"
    file.write_bytes(b"T | where x == '\xff\xfe'")
    with pytest.raises(ConfigurationError, match="not valid UTF-8") as info:
        snt.exec_query_file(file)
    assert isinstance(info.value.__cause__, UnicodeDecodeError)
    sentinel[0].return_value.query_tables.assert_not_called()


@pytest.mark.parametrize("content", ["", "  \n\t\n", "\ufeff"])
def test_blank_file(sentinel, tmp_path, content):
    file = tmp_path / "q.kql"
    file.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigurationError):
        snt.exec_query_file(file)
    sentinel[0].return_value.query_tables.assert_not_called()


def test_crlf_normalised_to_lf(sentinel, tmp_path):
    file = tmp_path / "q.kql"
    file.write_bytes(b"T\r\n| take 1\r\n")
    snt.exec_query_file(file)
    assert sentinel[0].return_value.query_tables.call_args.args[0] == "T\n| take 1\n"


def test_file_replace_runs_once_per_value(sentinel, tmp_path):
    file = tmp_path / "q.kql"
    file.write_text("T | where a == 'X'\n")
    frames = snt.exec_query_file_replace(file, "X", ["a", "b"])
    assert len(frames) == 2
    sent = [c.args[0] for c in sentinel[0].return_value.query_tables.call_args_list]
    assert sent == ["T | where a == 'a'\n", "T | where a == 'b'\n"]


def test_file_replace_applies_append_and_leaves_file_unchanged(sentinel, tmp_path):
    file = tmp_path / "q.kql"
    file.write_text("T")
    snt.exec_query_file_replace(file, "N", "5", append="| take N")
    assert sentinel[0].return_value.query_tables.call_args.args[0] == "T\n| take 5"
    assert file.read_text() == "T"


@pytest.mark.parametrize("name", ["missing.kql", "q.txt"])
def test_file_replace_file_errors(sentinel, tmp_path, name):
    (tmp_path / "q.txt").write_text("T X")
    with pytest.raises(ConfigurationError):
        snt.exec_query_file_replace(tmp_path / name, "X", "a")
    sentinel[0].return_value.query_tables.assert_not_called()


def test_file_replace_missing_placeholder(sentinel, tmp_path):
    file = tmp_path / "q.kql"
    file.write_text("T | take 1")
    with pytest.raises(ConfigurationError):
        snt.exec_query_file_replace(file, "X", "a")
    sentinel[0].return_value.query_tables.assert_not_called()


def test_file_replace_ignore_empty(sentinel, tmp_path):
    file = tmp_path / "q.kql"
    file.write_text("T X")
    assert snt.exec_query_file_replace(file, "X", [], ignore_empty=True) == []
    sentinel[0].return_value.query_tables.assert_not_called()


def test_file_replace_forwards_arguments(tmp_path):
    file = tmp_path / "q.kql"
    file.write_text("T | where a == 'X'")
    span = timedelta(days=3)
    with mock.patch("security_notebook_tools._query.exec_query_replace") as eqr:
        result = snt.exec_query_file_replace(
            file,
            "X",
            ["a", "b"],
            span,
            append="| take 1",
            target="adx",
            timeout=60,
            cache=False,
            raise_on_partial=True,
            ignore_empty=True,
            debug=True,
            parse_dynamic=True,
        )
    assert result is eqr.return_value
    eqr.assert_called_once_with(
        "T | where a == 'X'",
        "X",
        ["a", "b"],
        span,
        append="| take 1",
        target="adx",
        timeout=60,
        cache=False,
        raise_on_partial=True,
        ignore_empty=True,
        debug=True,
        parse_dynamic=True,
    )
