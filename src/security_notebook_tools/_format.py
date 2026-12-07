"""Notebook display formatting for query results.

``exec_query`` records each column's KQL type in ``df.attrs["kql_types"]``;
:func:`display_dataframe` uses it to show values the way Kusto returns them, falling back to the
column's dtype and values for columns it has no type for.
"""

from __future__ import annotations

import contextlib
import html
import json
import logging
import math
import re
import sys
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from numbers import Integral, Real
from typing import Any
from uuid import uuid4

import numpy as np
import pandas as pd
from pandas.io.formats.style import Styler

from ._errors import public_call
from ._exceptions import ConfigurationError
from ._log import dependency_call
from ._profile import _in_ipython

logger = logging.getLogger("security_notebook_tools.format")

KQL_TYPES_ATTR = "kql_types"
PIVOT_TOTALS_ATTR = "pivot_totals"
_TOTAL_LABEL = "Total"
_NULL_HEADING = "(null)"
_EMPTY_HEADING = "(empty)"
DEFAULT_MAX_ROWS = 1000

_INTEGER_TYPES = {"int", "int32", "int64", "long"}
_REAL_TYPES = {"real", "double", "decimal"}
_NUMERIC_TYPES = _INTEGER_TYPES | _REAL_TYPES
_TICKS_PER_SECOND = 10_000_000  # Kusto datetimes and timespans have 100 ns resolution.
_PLAIN_NUMBER = re.compile(r"(-?)(\d+)(\.\d+)?")

_TABLE_STYLES = [
    {
        "selector": "",
        "props": "border-collapse: collapse; font-variant-numeric: tabular-nums;",
    },
    {
        "selector": "th, td",
        "props": "white-space: nowrap; text-align: left; vertical-align: top; padding: 4px 10px;",
    },
    {"selector": "thead th", "props": "border-bottom: 1px solid; font-weight: 600;"},
    {"selector": "tbody tr:nth-child(even)", "props": "background: rgba(127, 127, 127, 0.08);"},
    {"selector": "tbody tr:hover", "props": "background: rgba(127, 127, 127, 0.18);"},
    {"selector": "caption", "props": "caption-side: top; text-align: left; padding: 4px 0;"},
]
_TOTAL_COLUMN_CSS = "font-weight: 600; border-left: 2px solid;"
_TOTAL_ROW_CSS = "font-weight: 600; border-top: 2px solid; background: rgba(127, 127, 127, 0.14);"


def _is_null(value: Any) -> bool:
    """True for ``None``, ``NA``, ``NaT`` and NaN (how missing values reach a DataFrame)."""
    if value is None or value is pd.NA or value is pd.NaT:
        return True
    return isinstance(value, float) and math.isnan(value)


def _fraction(ticks: int) -> str:
    """Render sub-second 100 ns ticks as ``.fffffff`` with trailing zeros dropped."""
    return f".{ticks:07d}".rstrip("0") if ticks else ""


def _fmt_bool(value: Any) -> str:
    """Render a bool as Kusto does (``true`` / ``false``)."""
    if isinstance(value, bool | np.bool_) or (isinstance(value, Integral) and value in (0, 1)):
        return "true" if value else "false"
    return str(value)


def _fmt_int(value: Any) -> str:
    """Render an integer, including one stored as a float because its column has nulls."""
    if isinstance(value, Integral) and not isinstance(value, bool):
        return str(int(value))
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _fmt_real(value: Any) -> str:
    """Render a float with the shortest repr that round-trips (``1.5``, ``1e-05``)."""
    if isinstance(value, Real) and not isinstance(value, bool):
        number = float(value)
        if math.isinf(number):
            return "Infinity" if number > 0 else "-Infinity"
        return repr(number)
    return str(value)  # decimals from Log Analytics arrive as exact strings; keep them as-is


def _fmt_datetime(value: Any) -> str:
    """Render a datetime in Kusto's ISO 8601 form, ``Z`` marking UTC."""
    if not isinstance(value, datetime):
        return str(value)
    ts = pd.Timestamp(value)
    suffix = ""
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC")
        suffix = "Z"
    ticks = (ts.microsecond * 1000 + ts.nanosecond) // 100
    return f"{ts:%Y-%m-%dT%H:%M:%S}{_fraction(ticks)}{suffix}"


def _fmt_timespan(value: Any) -> str:
    """Render a duration in Kusto's ``[-][d.]hh:mm:ss[.fffffff]`` form."""
    if not isinstance(value, timedelta):
        return str(value)  # Log Analytics already returns timespans as Kusto-formatted strings
    if isinstance(value, pd.Timedelta):
        total = value.value // 100  # 100 ns ticks
    else:  # integer arithmetic, so spans beyond pandas' +-292 years still work
        total = ((value.days * 86_400 + value.seconds) * 1_000_000 + value.microseconds) * 10
    sign = "-" if total < 0 else ""
    seconds, ticks = divmod(abs(total), _TICKS_PER_SECOND)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    day_part = f"{days}." if days else ""
    return f"{sign}{day_part}{hours:02d}:{minutes:02d}:{seconds:02d}{_fraction(ticks)}"


def _fmt_dynamic(value: Any) -> str:
    """Render a dynamic value as single-line JSON (Log Analytics returns it as JSON text)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError, RecursionError:
            return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except ValueError, RecursionError:  # a circular structure
        return str(value)


_FORMATTERS: dict[str, Callable[[Any], str]] = {
    "bool": _fmt_bool,
    "boolean": _fmt_bool,
    "datetime": _fmt_datetime,
    "date": _fmt_datetime,
    "timespan": _fmt_timespan,
    "time": _fmt_timespan,
    "dynamic": _fmt_dynamic,
    **dict.fromkeys(_INTEGER_TYPES, _fmt_int),
    **dict.fromkeys(_REAL_TYPES, _fmt_real),
}


def _group_digits(text: str) -> str:
    """Split the integer part of a plain decimal number into groups of three with spaces.

    ``1000000000.00000`` becomes ``1 000 000 000.00000``; the fraction is left alone. Anything
    else (exponent form such as ``1e+20``, ``Infinity``, text) is returned unchanged.
    """
    match = _PLAIN_NUMBER.fullmatch(text)
    if match is None:
        return text
    sign, whole, fraction = match.groups()
    head = len(whole) % 3 or 3
    groups = [whole[:head], *(whole[i : i + 3] for i in range(head, len(whole), 3))]
    return sign + " ".join(groups) + (fraction or "")


def _infer_type(column: pd.Series) -> str:
    """Guess the KQL type of a column with no recorded type from its dtype and values."""
    dtype = column.dtype
    if pd.api.types.is_bool_dtype(dtype):
        return "bool"
    if pd.api.types.is_integer_dtype(dtype):
        return "long"
    if pd.api.types.is_float_dtype(dtype):
        return "real"
    if pd.api.types.is_datetime64_any_dtype(dtype):
        return "datetime"
    if pd.api.types.is_timedelta64_dtype(dtype):
        return "timespan"
    values = [v for v in column if not _is_null(v)]
    if not values:
        return "string"
    if all(isinstance(v, bool | np.bool_) for v in values):
        return "bool"
    if all(isinstance(v, Integral) and not isinstance(v, bool) for v in values):
        return "long"
    if all(isinstance(v, Real) and not isinstance(v, bool) for v in values):
        return "real"
    if all(isinstance(v, datetime) for v in values):
        return "datetime"
    if all(isinstance(v, timedelta) for v in values):
        return "timespan"
    if all(isinstance(v, dict | list) for v in values):
        return "dynamic"
    return "string"


def _cell_formatter(kql_type: str) -> Callable[[Any], str]:
    """Return a formatter that renders one cell as escaped HTML, nulls as empty."""
    fmt = _FORMATTERS.get(kql_type, str)
    group = kql_type in _NUMERIC_TYPES

    def format_cell(value: Any) -> str:
        if _is_null(value):
            return ""
        text = fmt(value)
        if group:
            text = _group_digits(text)
        # Escape the final text: query results are untrusted and must not inject HTML.
        return html.escape(text)

    return format_cell


def _pivot_totals(df: pd.DataFrame, view: pd.DataFrame) -> tuple[list[Any], Any]:
    """Return the total columns and total row label of ``view`` recorded by ``pivot_dataframe``.

    Only what ``df.attrs["pivot_totals"]`` names is returned, never a row or column just because
    it holds ``"Total"``. Columns no longer in ``view`` are dropped, and the row only counts if its
    label is in ``view`` once and its ``label_column`` still reads ``"Total"`` (so a stale label
    left by, say, ``reset_index`` is ignored). The row is ``None`` when there is none.
    """
    meta = df.attrs.get(PIVOT_TOTALS_ATTR)
    if not isinstance(meta, dict):
        return [], None
    columns = meta.get("columns")
    columns = [c for c in columns if c in view.columns] if isinstance(columns, list) else []
    row, label_column = meta.get("row"), meta.get("label_column")
    try:
        found = (
            row is not None
            and label_column in view.columns
            and view.columns.is_unique
            and (view.index == row).sum() == 1
            and view.at[row, label_column] == _TOTAL_LABEL
        )
    except TypeError, ValueError:
        found = False
    return columns, row if found else None


def _kql_type(frame: pd.DataFrame, position: int, name: Any, recorded: dict[Any, Any]) -> str:
    """Return a column's lowercase KQL type: the recorded one, else inferred from its values."""
    kql_type = recorded.get(name)
    if not isinstance(kql_type, str):
        kql_type = _infer_type(frame.iloc[:, position])
    return kql_type.lower()


def _check_row_limit(name: str, value: Any) -> None:
    """Raise ``ValueError`` unless ``value`` is a positive integer or ``None``."""
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
        raise ValueError(f"{name} must be a positive integer or None, got {value!r}.")


def _check_format_args(df: Any, max_rows: Any, debug: Any) -> None:
    """Raise ``ValueError`` for an invalid ``df``, ``max_rows`` or ``debug``."""
    if not isinstance(df, pd.DataFrame):
        raise ValueError(f"df must be a pandas DataFrame, got {type(df).__name__}.")
    if not isinstance(debug, bool):
        raise ValueError(f"debug must be a bool, got {debug!r}.")
    _check_row_limit("max_rows", max_rows)


def _display(name: str, item: Any) -> None:
    """Show ``item`` in the cell output, or raise ``ConfigurationError`` outside IPython."""
    if not _in_ipython():
        raise ConfigurationError(
            f"{name} needs a running IPython kernel, such as a Jupyter notebook."
        )
    from IPython.display import display

    display(item)


def _row_count(rows: int) -> str:
    """Return the row count as shown above a table, such as ``1,234 rows``."""
    return f"{rows:,} row{'' if rows == 1 else 's'}"


class _FullStyler(Styler):
    """A ``Styler`` that renders every cell, not just pandas' ``styler.render.max_elements``."""

    def _render_html(self, *args: Any, **kwargs: Any) -> str:
        rows, columns = self.data.shape
        cells = (rows + 1) * (columns + self.data.index.nlevels + 1)
        limit = max(cells, pd.get_option("styler.render.max_elements"))
        with pd.option_context("styler.render.max_elements", limit):
            return super()._render_html(*args, **kwargs)


def _style_dataframe(
    df: pd.DataFrame,
    max_rows: int | None,
    *,
    from_end: bool = False,
    log_level: int = logging.INFO,
) -> Styler:
    """Build the ``Styler`` for validated arguments; see :func:`display_dataframe`.

    ``from_end`` shows the last ``max_rows`` rows instead of the first.
    """
    if max_rows is None or len(df) <= max_rows:
        view = df
    else:
        view = df.tail(max_rows) if from_end else df.head(max_rows)
    recorded = df.attrs.get(KQL_TYPES_ATTR) or {}

    kql_types: list[str] = []
    for position, name in enumerate(view.columns):
        kql_types.append(_kql_type(view, position, name, recorded))

    with dependency_call(
        logger, "pandas Styler", level=log_level, rows=len(view), columns=len(view.columns)
    ):
        styler = _FullStyler(view)
        numeric: list[Any] = []
        for name, kql_type in zip(view.columns, kql_types, strict=True):
            styler = styler.format(_cell_formatter(kql_type), subset=[name])
            if kql_type in _NUMERIC_TYPES:
                numeric.append(name)

        # Headers and index names come from untrusted data (pivoted cell values, dynamic
        # keys); Styler renders them raw unless told to escape.
        styler = (
            styler.format_index(escape="html", axis=0)
            .format_index(escape="html", axis=1)
            .format_index_names(escape="html", axis=0)
            .format_index_names(escape="html", axis=1)
        )

        styler = styler.set_table_styles(_TABLE_STYLES).set_table_styles(
            {
                name: [{"selector": sel, "props": "text-align: right;"} for sel in ("th", "td")]
                for name in numeric
            },
            overwrite=False,
        )
        total_columns, total_row = _pivot_totals(df, view)
        if total_columns:
            styler = styler.set_table_styles(
                {
                    name: [{"selector": sel, "props": _TOTAL_COLUMN_CSS} for sel in ("th", "td")]
                    for name in total_columns
                },
                overwrite=False,
            )
        if total_row is not None:
            styler = styler.set_table_styles(
                {total_row: [{"selector": "td", "props": _TOTAL_ROW_CSS}]},
                axis=1,
                overwrite=False,
            )
        if all(name is None for name in df.index.names):
            styler = styler.hide(axis="index")
        if len(view) < len(df):
            which = "last" if from_end else "first"
            styler = styler.set_caption(f"Showing the {which} {len(view):,} of {len(df):,} rows.")
        else:
            styler = styler.set_caption(_row_count(len(df)))
    return styler


def display_dataframe(
    df: pd.DataFrame,
    *,
    title: str | None = None,
    max_rows: int | None = DEFAULT_MAX_ROWS,
    debug: bool = False,
) -> None:
    """Show a query result as a formatted table in the notebook cell's output.

    The table is shown wherever the call is in the cell, so there is no need to wrap it in
    ``display``; call it several times or in a loop to show several tables.

    Values are shown the way Kusto returns them, by each column's KQL type: ``long`` and
    ``int`` as integers (also when nulls made pandas store them as floats), ``real`` as the
    shortest float that round-trips, ``bool`` as ``true``/``false``, ``datetime`` as ISO 8601
    with ``Z`` for UTC, ``timespan`` as ``[d.]hh:mm:ss[.fffffff]`` and ``dynamic`` as
    single-line JSON (a list stays a list, an object an object). Nulls are shown as empty
    cells. The types come from ``df.attrs["kql_types"]``, which :func:`exec_query` sets;
    columns without a recorded type (for example ones you added) are typed from their dtype
    and values. A caption above the table gives the row count.

    Numbers (``int``, ``long``, ``real``, ``decimal``) have the integer part split into groups of
    three digits with spaces, so ``1000000000.00000`` is shown as ``1 000 000 000.00000``. The
    fraction is not grouped, and a ``real`` that Kusto shows in exponent form (``1e+20``) is left
    as it is.

    Text is left-aligned and numbers right-aligned, headers included. Cells never wrap and columns
    have no maximum width; wide tables scroll horizontally. All text is HTML-escaped. An unnamed
    index is hidden.

    The total row and columns of a :func:`pivot_dataframe` result with ``totals=True`` are shown
    bold and set off by a rule (and the row by a shaded background). They are found from
    ``df.attrs["pivot_totals"]``, not by name, so an ordinary row or column that happens to be
    called or contain ``"Total"`` is formatted like any other. The marking survives filtering and
    sorting; the row is no longer marked once its index label changes (for example after
    ``reset_index``) or it is cut off by ``max_rows``.

    Args:
        df: The DataFrame to show, usually the result of :func:`exec_query`. It is not
            modified.
        title: A heading shown above the table, like those of :func:`display_dataframe_by`. It
            is HTML-escaped. Default none; ``""`` also shows no heading.
        max_rows: Show at most this many rows (default 1000), with the caption giving the total;
            ``None`` shows every row. Rendering very large tables can make a notebook slow:
            pandas' cap of 262,144 cells (``styler.render.max_elements``) is lifted for the
            table, so every cell is written to the page.
        debug: If true, also print this call's log records, at DEBUG and above, to the
            notebook cell's output while it runs. Default false. The lines are printed unredacted
            (debug output is not written to the file; be careful when sharing a notebook saved
            with debug output). See the
            logging section of the README.

    Raises:
        ValueError: ``df`` is not a DataFrame, ``title`` is not a string, ``debug`` is not a bool,
            or ``max_rows`` is not a positive integer or ``None``.
        ConfigurationError: No IPython kernel (such as a Jupyter notebook) is running.

    Example:
        >>> from security_notebook_tools import display_dataframe, exec_query
        >>> df = exec_query("SigninLogs | take 100")
        >>> display_dataframe(df)
        >>> display_dataframe(df, title="Recent sign-ins")
        >>> display_dataframe(df, max_rows=None)  # every row
    """
    shape = getattr(df, "shape", None)
    with public_call(
        logger,
        "display_dataframe",
        rejected=(ValueError, ConfigurationError),
        debug=debug,
        rows=shape[0] if shape else None,
        columns=shape[1] if shape else None,
        max_rows=max_rows,
    ) as call:
        _check_format_args(df, max_rows, debug)
        if title is not None and not isinstance(title, str):
            raise ValueError(f"title must be a string, got {type(title).__name__}.")
        styler = _style_dataframe(df, max_rows)
        call.update(shown_rows=len(styler.data))
        if title:
            with dependency_call(logger, "pandas Styler to_html", level=logging.DEBUG):
                table = styler.to_html()
            _display("display_dataframe", SplitTables(f"<h3>{html.escape(title)}</h3>{table}", 1))
        else:
            _display("display_dataframe", styler)


def frames_and_per_table(dfs: Any, **per_table: Any) -> tuple[list[Any], dict[str, list[Any]]]:
    """Check ``dfs`` is a list or tuple and each ``per_table`` value is None or one entry per frame.

    Returns the frames as a list and each ``per_table`` value as a list (None becomes all None).
    """
    if not isinstance(dfs, (list, tuple)):
        raise ValueError(f"dfs must be a list or tuple of DataFrames, got {type(dfs).__name__}.")
    lists = {}
    for name, value in per_table.items():
        if value is None:
            value = [None] * len(dfs)
        elif not isinstance(value, (list, tuple)) or len(value) != len(dfs):
            raise ValueError(f"{name} must be a list with one entry per DataFrame ({len(dfs)}).")
        lists[name] = list(value)
    return list(dfs), lists


def display_dataframes(
    dfs: Sequence[pd.DataFrame],
    *,
    titles: Sequence[str | None] | None = None,
    max_rows: int | None = DEFAULT_MAX_ROWS,
    debug: bool = False,
) -> None:
    """Show each DataFrame of a list with :func:`display_dataframe`, in order.

    Use it on the list :func:`exec_query_replace` or :func:`exec_query_runs` returns. Each frame is
    shown as :func:`display_dataframe` shows it; the arguments are checked before any is shown.

    Args:
        dfs: A list or tuple of DataFrames. An empty one shows nothing.
        titles: One heading per frame, in the same order, each a string or None (no heading).
            Default none: no headings.
        max_rows: As for :func:`display_dataframe`, applied to every frame.
        debug: As for :func:`display_dataframe`.

    Raises:
        ValueError: ``dfs`` is not a list or tuple, ``titles`` is not a list or tuple with one
            entry per frame, or :func:`display_dataframe` raises it for a frame.
        ConfigurationError: No IPython kernel (such as a Jupyter notebook) is running.

    Example:
        >>> from security_notebook_tools import display_dataframes, exec_query_replace
        >>> users = ["alice@contoso.com", "bob@contoso.com"]
        >>> frames = exec_query_replace("SigninLogs | where UserPrincipalName == 'U'", "U", users)
        >>> display_dataframes(frames, titles=users)
    """
    with public_call(
        logger,
        "display_dataframes",
        rejected=(ValueError, ConfigurationError),
        debug=debug,
        frames=len(dfs) if isinstance(dfs, (list, tuple)) else None,
    ):
        frames, lists = frames_and_per_table(dfs, titles=titles)
        for df, title in zip(frames, lists["titles"], strict=True):
            _check_format_args(df, max_rows, debug)
            if title is not None and not isinstance(title, str):
                raise ValueError(f"titles must hold strings or None, got {type(title).__name__}.")
        for df, title in zip(frames, lists["titles"], strict=True):
            display_dataframe(df, title=title, max_rows=max_rows, debug=debug)


class SplitTables:
    """The tables of :func:`display_dataframe_by`, rendered by Jupyter as one cell output."""

    def __init__(self, html_text: str, tables: int = 0) -> None:
        """Hold the already escaped HTML of the headings and ``tables`` tables."""
        self._html = html_text
        self._tables = tables

    def __repr__(self) -> str:
        return f"SplitTables({self._tables} table{'' if self._tables == 1 else 's'})"

    def to_html(self) -> str:
        """Return the headings and tables as HTML."""
        return self._html

    def _repr_html_(self) -> str:
        return self._html


def _named_columns(names: list[Any], argument: str, value: Any) -> list[Any]:
    """Return ``value`` as a list of column names, each naming one column of ``names``, once."""
    try:
        requested = [value] if isinstance(value, str) else list(value)
    except TypeError:
        raise ValueError(
            f"{argument} must be a column name or a list of them, got {value!r}."
        ) from None
    invalid = [n for n in requested if names.count(n) != 1 or requested.count(n) != 1]
    if invalid:
        raise ValueError(f"{argument} must each name one column of df, once; not {invalid!r}.")
    return requested


def _shown_positions(names: list[Any], key: Any, columns: Any) -> list[int]:
    """Return the positions of the columns to show, by default all but ``key``."""
    if columns is None:
        return [position for position, name in enumerate(names) if name != key]
    return [names.index(name) for name in _named_columns(names, "columns", columns)]


def display_dataframe_by(
    df: pd.DataFrame,
    key: Any,
    *,
    columns: str | Sequence[str] | None = None,
    sort_by: str | Sequence[str] | None = None,
    ascending: bool | Sequence[bool] = True,
    head: int | None = None,
    tail: int | None = None,
    max_rows: int | None = DEFAULT_MAX_ROWS,
    debug: bool = False,
) -> None:
    """Show one headed, formatted table per distinct value of a column, in one cell output.

    The tables are shown wherever the call is in the cell, as by :func:`display_dataframe`.

    Each heading is the value, rendered like a cell of its KQL type. Each table holds that value's
    rows without the ``key`` column, formatted as by :func:`display_dataframe`. Values appear in
    order of first appearance, so a query's ``order by`` decides the order; row order is kept
    unless ``sort_by`` is given. Rows with a null ``key`` are grouped under ``(null)`` and empty
    strings under ``(empty)``, so no row is dropped; a value that is literally the text ``(null)``
    or ``(empty)`` is a group of its own with the same heading. Headings are HTML-escaped. With
    ``columns=[]`` each table has no columns, only its row count. A ``df`` with no rows shows
    ``No rows.``.

    Args:
        df: The DataFrame to split, usually the result of :func:`exec_query`. It is not modified.
        key: The column to split on.
        columns: The column name(s) to show in each table, in this order. ``None`` (default) shows
            every column but ``key``.
        sort_by: The column name(s) to sort each table's rows by, which need not be shown. Ties
            keep their order and nulls go last. ``None`` (default) keeps the rows' order.
        ascending: Sort ascending (default) or, if false, descending; or a list with one bool per
            ``sort_by`` column.
        head: Show only the first this many rows of each table, after sorting, with a caption
            giving that table's total. ``None`` (default) shows up to ``max_rows``.
        tail: As ``head``, but the last rows.
        max_rows: Show at most this many rows per table (default 1000), with a caption giving that
            table's total; ``None`` shows every row.
        debug: If true, also print this call's log records, at DEBUG and above, to the
            notebook cell's output while it runs. Default false. The lines are printed unredacted
            (debug output is not written to the file; be careful when sharing a notebook saved
            with debug output). See the
            logging section of the README.

    Raises:
        ValueError: ``df`` is not a DataFrame, ``key`` or a name in ``columns`` or ``sort_by``
            does not name exactly one column, a name in ``columns`` or ``sort_by`` is repeated,
            the ``sort_by`` values cannot be compared, ``ascending`` is not a bool or one bool
            per ``sort_by`` column, ``debug`` is not a bool, ``head``, ``tail`` or ``max_rows``
            is not a positive integer or ``None``, or both ``head`` and ``tail`` are given.
        ConfigurationError: No IPython kernel (such as a Jupyter notebook) is running.

    Example:
        >>> df = exec_query(
        ...     "SigninLogs | summarize n = count() by ResultType, UserPrincipalName"
        ... )
        >>> display_dataframe_by(df, "ResultType")
        >>> display_dataframe_by(df, "ResultType", columns=["UserPrincipalName"])
        >>> display_dataframe_by(df, "ResultType", sort_by="n", ascending=False, head=10)
    """
    shape = getattr(df, "shape", None)
    with public_call(
        logger,
        "display_dataframe_by",
        rejected=(ValueError, ConfigurationError),
        debug=debug,
        rows=shape[0] if shape else None,
        columns=shape[1] if shape else None,
        key=key,
        sort_by=sort_by,
        ascending=ascending,
        head=head,
        tail=tail,
        max_rows=max_rows,
    ) as call:
        _check_format_args(df, max_rows, debug)
        _check_row_limit("head", head)
        _check_row_limit("tail", tail)
        if head is not None and tail is not None:
            raise ValueError("Give head or tail, not both.")
        limit = min((n for n in (head, tail, max_rows) if n is not None), default=None)
        names = df.columns.tolist()
        if names.count(key) != 1:
            raise ValueError(f"key must name exactly one column of df, got {key!r}.")
        shown = _shown_positions(names, key, columns)
        sort_names = [] if sort_by is None else _named_columns(names, "sort_by", sort_by)
        if not isinstance(ascending, bool):
            try:
                directions = list(ascending)
            except TypeError:
                directions = None
            if (
                directions is None
                or len(directions) != len(sort_names)
                or not all(isinstance(d, bool) for d in directions)
            ):
                raise ValueError(
                    f"ascending must be a bool or one bool per sort_by column, got {ascending!r}."
                )
            ascending = directions
        key_position = names.index(key)
        recorded = df.attrs.get(KQL_TYPES_ATTR) or {}
        render_cell = _cell_formatter(_kql_type(df, key_position, key, recorded))

        groups: dict[tuple[bool, bool, str], list[int]] = {}
        for row, value in enumerate(df.iloc[:, key_position]):
            text = render_cell(value)
            groups.setdefault((_is_null(value), text == "", text), []).append(row)

        parts: list[str] = []
        for (is_null, is_empty, text), rows in groups.items():
            heading = _NULL_HEADING if is_null else _EMPTY_HEADING if is_empty else text
            table = df.iloc[rows]
            if sort_names:
                try:
                    table = table.sort_values(sort_names, ascending=ascending, kind="stable")
                except TypeError:
                    raise ValueError(
                        f"sort_by {sort_names!r} has values that cannot be compared."
                    ) from None
            styler = _style_dataframe(
                table.iloc[:, shown], limit, from_end=tail is not None, log_level=logging.DEBUG
            )
            # Styler's default 5-hex-digit ids could collide within one output and mix tables' CSS.
            styler = styler.set_uuid(uuid4().hex)
            with dependency_call(
                logger, "pandas Styler to_html", level=logging.DEBUG, rows=len(rows)
            ):
                parts.append(f"<h3>{heading}</h3>{styler.to_html()}")
        call.update(tables=len(groups))
        _display(
            "display_dataframe_by", SplitTables("".join(parts) or "<p>No rows.</p>", len(groups))
        )


def _html_with_row_count(df: pd.DataFrame) -> str | None:
    """Return the notebook HTML of ``df`` with its row count above the table."""
    table = df._repr_html_()
    if table is None:
        return None
    return f"<p>{_row_count(len(df))}</p>{table}"


def show_row_counts() -> None:
    """Make a running IPython shell show the row count above every displayed DataFrame."""
    with contextlib.suppress(Exception):
        shell = sys.modules["IPython"].get_ipython()
        shell.display_formatter.formatters["text/html"].for_type(pd.DataFrame, _html_with_row_count)
