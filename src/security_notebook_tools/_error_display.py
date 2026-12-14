"""Show an exception that escapes a public function as an HTML card in the notebook cell.

The exception is raised unchanged: ``attach_cell_display`` only gives it a
``_render_traceback_`` method, and outside a notebook, or if the card fails, the standard
traceback is used. Nothing here raises.
"""

from __future__ import annotations

import contextlib
import html
import logging
import sys
import traceback
from typing import Any

from ._exceptions import (
    ConfigurationError,
    PartialResultError,
    QueryConnectionError,
    QueryThrottledError,
    QueryTimeoutError,
    SecurityNotebookToolsError,
)
from ._log import escape_controls, redact
from ._profile import _in_ipython

logger = logging.getLogger("security_notebook_tools.error_display")

UNHANDLED_ATTR = "_snt_unhandled"
_UNKNOWN_TITLE = "Unknown error"
_TITLES: tuple[tuple[type[BaseException], str], ...] = (
    (QueryTimeoutError, "Query timed out"),
    (QueryThrottledError, "Query throttled"),
    (QueryConnectionError, "Connection failed"),
    (PartialResultError, "Partial results"),
    (ConfigurationError, "Invalid configuration or arguments"),
)
_DEFAULT_TITLE = "Query failed"

_CARD_STYLE = (
    "border-left:4px solid #d32f2f;background:rgba(211,47,47,0.08);padding:8px 12px;margin:4px 0"
)
_PRE_STYLE = "font-family:monospace;white-space:pre-wrap;margin:4px 0;overflow-x:auto"


def mark_unhandled(exc: BaseException) -> None:
    """Mark ``exc`` as an error the package does not handle yet."""
    with contextlib.suppress(Exception):
        setattr(exc, UNHANDLED_ATTR, True)


def _redacted_traceback(exc: BaseException) -> str:
    """The standard traceback, redacted line by line (``redact`` cuts long input short)."""
    text = "".join(traceback.format_exception(exc))
    return "\n".join(redact(line) for line in text.split("\n"))


def _text(value: object) -> str:
    return html.escape(escape_controls(str(value)), quote=True)


def _title(exc: BaseException) -> str:
    if not isinstance(exc, SecurityNotebookToolsError) or getattr(exc, UNHANDLED_ATTR, False):
        return _UNKNOWN_TITLE
    return next((title for kind, title in _TITLES if isinstance(exc, kind)), _DEFAULT_TITLE)


def error_html(exc: BaseException) -> str:
    """The HTML card for ``exc``."""
    title = _title(exc)
    parts = [
        f'<div style="{_CARD_STYLE}">',
        f'<div style="font-weight:bold">{title} <span style="font-weight:normal;opacity:0.7">'
        f"({_text(type(exc).__name__)})</span></div>",
        f'<div style="white-space:pre-wrap;margin:4px 0">{_text(exc)}</div>',
    ]
    parts += [
        f'<pre style="{_PRE_STYLE}">{_text(note)}</pre>' for note in getattr(exc, "__notes__", [])
    ]
    if title == _UNKNOWN_TITLE and isinstance(exc, TypeError):
        # The package raises no TypeError itself: usually an argument of the wrong type.
        parts.append(
            "<div>Check the types of the arguments you passed. If they are right, please report"
            " it with the traceback below.</div>"
        )
    elif title == _UNKNOWN_TITLE:
        parts.append(
            "<div>This error is not handled yet. Please report it with the traceback below.</div>"
        )
    trace = _redacted_traceback(exc)
    parts.append(
        f'<details><summary style="cursor:pointer">Traceback</summary>'
        f'<pre style="{_PRE_STYLE}">{_text(trace)}</pre></details></div>'
    )
    return "".join(parts)


class _Html:
    def __init__(self, content: str) -> None:
        self._content = content

    def _repr_html_(self) -> str:
        return self._content


def _standard_lines(exc: BaseException) -> list[str]:
    return escape_controls(_redacted_traceback(exc)).splitlines()


def _notebook_shell() -> Any:
    """The running IPython shell if it is a notebook kernel, which can show an HTML card."""
    if not _in_ipython():
        return None
    shell = sys.modules["IPython"].get_ipython()
    return shell if type(shell).__name__ == "ZMQInteractiveShell" else None


def attach_cell_display(exc: BaseException) -> None:
    """Make IPython show ``exc`` as the HTML card, once per cell (it calls the hook twice)."""
    with contextlib.suppress(Exception):
        if "_render_traceback_" in vars(exc):
            return
        shown_in: list[object] = []

        def render_traceback(*_: Any) -> list[str]:
            try:
                shell = _notebook_shell()
                if shell is None:
                    return _standard_lines(exc)
                cell = getattr(shell, "execution_count", None)
                if shown_in != [cell]:
                    from IPython.display import display

                    display(_Html(error_html(exc)))
                    shown_in[:] = [cell]
                lines = escape_controls(str(exc)).splitlines()
                return [f"{type(exc).__name__}: {lines[0] if lines else ''}"]
            except Exception:
                logger.debug("Could not show the error card", exc_info=True)
                try:
                    return _standard_lines(exc)
                except Exception:
                    return [f"{type(exc).__name__}"]

        exc._render_traceback_ = render_traceback  # type: ignore[attr-defined]
