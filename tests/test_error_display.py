import logging
import sys
import types

import pytest

import security_notebook_tools as snt
from security_notebook_tools import _error_display as display_mod
from security_notebook_tools._error_display import attach_cell_display, error_html
from security_notebook_tools._errors import unexpected
from security_notebook_tools._exceptions import QueryError, QueryTimeoutError

LOGGER = logging.getLogger("security_notebook_tools.test")


def _raised(exc):
    try:
        raise exc
    except Exception as caught:
        return caught


class ZMQInteractiveShell:
    pass


class TerminalInteractiveShell:
    pass


def _fake_ipython(monkeypatch, shown):
    ipython = types.ModuleType("IPython")
    ipython.get_ipython = lambda: ZMQInteractiveShell()
    ipython_display = types.ModuleType("IPython.display")
    ipython_display.display = shown.append
    monkeypatch.setitem(sys.modules, "IPython", ipython)
    monkeypatch.setitem(sys.modules, "IPython.display", ipython_display)


def test_known_error_card():
    html = error_html(_raised(QueryError("bad thing")))
    assert "Query failed" in html
    assert "bad thing" in html
    assert "QueryError" in html
    assert "Unknown error" not in html


def test_timeout_title():
    assert "Query timed out" in error_html(_raised(QueryTimeoutError("slow")))


def test_unexpected_error_is_unknown():
    original = ValueError("boom")
    error = unexpected(LOGGER, "op", original)
    html = error_html(_raised(error))
    assert "Unknown error" in html
    assert "Please report it with the traceback below" in html


def test_plain_exception_is_unknown():
    html = error_html(_raised(RuntimeError("oops")))
    assert "Unknown error" in html
    assert "not handled yet" in html


def test_notes_rendered_in_pre():
    exc = QueryError("m")
    exc.add_note("1 | T | bad\n      ^")
    assert "<pre" in error_html(_raised(exc))
    assert "1 | T | bad\n      ^" in error_html(_raised(exc))


def test_traceback_collapsed_with_cause():
    try:
        try:
            raise KeyError("inner cause")
        except KeyError as inner:
            raise QueryError("outer") from inner
    except QueryError as exc:
        html = error_html(exc)
    assert "<details>" in html
    assert "<details open" not in html
    assert "inner cause" in html
    assert html.index("<details>") < html.index("inner cause")


def test_html_is_escaped():
    html = error_html(_raised(QueryError('<script>alert("x")</script>')))
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "&quot;x&quot;" in html


def test_control_and_bidi_chars_are_escaped():
    html = error_html(_raised(QueryError("a\x1bb‮c")))
    assert "\x1b" not in html
    assert "‮" not in html
    assert "\\x1b" in html
    assert "\\u202e" in html


def test_public_function_attaches_display_and_reraises_same_instance():
    with pytest.raises(snt.exec_query.__globals__["ConfigurationError"]) as info:
        snt.exec_query("   ")
    exc = info.value
    assert callable(exc._render_traceback_)
    assert type(exc).__name__ == "ConfigurationError"


def test_ipython_path_displays_once_and_returns_one_line(monkeypatch):
    shown = []
    _fake_ipython(monkeypatch, shown)
    exc = _raised(QueryError("first line\nsecond line"))
    attach_cell_display(exc)
    assert exc._render_traceback_() == ["QueryError: first line"]
    assert len(shown) == 1
    assert "Query failed" in shown[0]._repr_html_()


def test_card_displayed_once_per_cell(monkeypatch):
    shown = []
    _fake_ipython(monkeypatch, shown)
    shell = ZMQInteractiveShell()
    shell.execution_count = 5
    sys.modules["IPython"].get_ipython = lambda: shell
    exc = _raised(QueryError("plain"))
    attach_cell_display(exc)
    assert exc._render_traceback_() == exc._render_traceback_() == ["QueryError: plain"]
    assert len(shown) == 1
    shell.execution_count = 6
    exc._render_traceback_()
    assert len(shown) == 2


def test_non_ipython_path_returns_traceback_lines(monkeypatch):
    monkeypatch.setattr(display_mod, "_in_ipython", lambda: False)
    exc = _raised(QueryError("plain"))
    attach_cell_display(exc)
    lines = exc._render_traceback_()
    assert isinstance(lines, list)
    assert len(lines) > 1
    assert lines[-1] == "security_notebook_tools._exceptions.QueryError: plain"


def test_card_failure_falls_back_to_traceback(monkeypatch):
    shown = []
    _fake_ipython(monkeypatch, shown)

    def broken(_):
        raise RuntimeError("card failed")

    monkeypatch.setattr(display_mod, "error_html", broken)
    exc = _raised(QueryError("plain"))
    attach_cell_display(exc)
    lines = exc._render_traceback_()
    assert len(lines) > 1
    assert not shown


def test_attach_is_idempotent():
    exc = _raised(QueryError("x"))
    attach_cell_display(exc)
    first = exc._render_traceback_
    attach_cell_display(exc)
    assert exc._render_traceback_ is first


def test_terminal_ipython_returns_full_traceback_without_card(monkeypatch):
    shown = []
    _fake_ipython(monkeypatch, shown)
    sys.modules["IPython"].get_ipython = lambda: TerminalInteractiveShell()
    exc = _raised(QueryError("plain"))
    attach_cell_display(exc)
    assert len(exc._render_traceback_()) > 1
    assert not shown


def test_returned_lines_escape_control_characters(monkeypatch):
    shown = []
    _fake_ipython(monkeypatch, shown)
    exc = _raised(QueryError("a\x1b]0;evil\x07b"))
    attach_cell_display(exc)
    (line,) = exc._render_traceback_()
    assert "\x1b" not in line
    assert "\\x1b" in line
    monkeypatch.setattr(display_mod, "_in_ipython", lambda: False)
    assert not any("\x1b" in ln for ln in exc._render_traceback_())


def test_mark_unhandled_never_raises():
    class Frozen(Exception):
        def __setattr__(self, name, value):
            raise AttributeError(name)

    display_mod.mark_unhandled(Frozen())


def test_type_error_card_points_at_argument_types_first():
    html = error_html(_raised(TypeError("expected str, got int")))
    assert "Check the types of the arguments" in html
    assert "not handled yet" not in html


def test_traceback_in_the_card_is_redacted():
    html = error_html(_raised(RuntimeError("failed for bob.smith@contoso.com from 203.0.113.77")))
    _, details = html.split("<details>")
    assert "bob.smith" not in details
    assert "203.0.113.77" not in details
    assert "RuntimeError" in details


def test_long_traceback_is_redacted_to_the_end():
    def deep(n):
        if n:
            return deep(n - 1)
        raise RuntimeError("tail bob.smith@contoso.com")

    try:
        deep(30)
    except RuntimeError as exc:
        html = error_html(exc)
    assert "bob.smith" not in html.split("<details>")[1]
    assert "tail" in html


def test_standard_lines_are_redacted(monkeypatch):
    monkeypatch.setattr(display_mod, "_in_ipython", lambda: False)
    exc = _raised(RuntimeError("bob.smith@contoso.com"))
    attach_cell_display(exc)
    assert "bob.smith" not in "\n".join(exc._render_traceback_())
