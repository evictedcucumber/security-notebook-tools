"""Notebook display formatting for query results.

``exec_query`` records each column's KQL type in ``df.attrs["kql_types"]``;
``display_dataframe`` uses it to show values the way Kusto returns them, falling back to the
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
from itertools import islice
from numbers import Integral, Real
from typing import Any
from uuid import uuid4

import numpy as np
import pandas as pd
from pandas.io.formats.style import Styler

from ._errors import public_call
from ._exceptions import ConfigurationError
from ._log import dependency_call
from ._util import _in_ipython, warn_user

logger = logging.getLogger("security_notebook_tools.format")

KQL_TYPES_ATTR = "kql_types"
PIVOT_TOTALS_ATTR = "pivot_totals"
_TOTAL_LABEL = "Total"
_NULL_HEADING = "(null)"
_EMPTY_HEADING = "(empty)"
DEFAULT_MAX_ROWS = 1000
MAX_GROUPS = 100  # tables ``display_dataframe_by`` shows; more make one unreadable output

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
    return f".{ticks:07d}".rstrip("0") if ticks else ""


def _fmt_bool(value: Any) -> str:
    if isinstance(value, bool | np.bool_) or (isinstance(value, Integral) and value in (0, 1)):
        return "true" if value else "false"
    return str(value)


def _fmt_int(value: Any) -> str:
    if isinstance(value, Integral) and not isinstance(value, bool):
        return str(int(value))
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _fmt_real(value: Any) -> str:
    if isinstance(value, Real) and not isinstance(value, bool):
        number = float(value)
        if math.isinf(number):
            return "Infinity" if number > 0 else "-Infinity"
        return repr(number)
    return str(value)  # decimals from Log Analytics arrive as exact strings; keep them as-is


def _fmt_datetime(value: Any) -> str:
    if not isinstance(value, datetime):
        return str(value)
    ts = pd.Timestamp(value)
    suffix = ""
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC")
        suffix = "Z"
    ticks = (ts.microsecond * 1000 + ts.nanosecond) // 100
    # strftime("%Y") is not zero-padded for years before 1000 on Linux
    return f"{ts.year:04d}{ts:-%m-%dT%H:%M:%S}{_fraction(ticks)}{suffix}"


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
    """Group the integer part of a plain decimal in threes (``1 000.50``); leave anything else."""
    match = _PLAIN_NUMBER.fullmatch(text)
    if match is None:
        return text
    sign, whole, fraction = match.groups()
    head = len(whole) % 3 or 3
    groups = [whole[:head], *(whole[i : i + 3] for i in range(head, len(whole), 3))]
    return sign + " ".join(groups) + (fraction or "")


def _infer_type(column: pd.Series) -> str:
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
    """Return the total columns and row that ``pivot_totals`` records and ``view`` still has.

    The row must be in ``view`` once with ``"Total"`` in its ``label_column``, so a stale label
    (after ``reset_index``) is ignored.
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
    kql_type = recorded.get(name)
    if not isinstance(kql_type, str):
        kql_type = _infer_type(frame.iloc[:, position])
    return kql_type.lower()


def _check_row_limit(name: str, value: Any) -> None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
        raise ConfigurationError(f"{name} must be a positive integer or None, got {value!r}.")


def _check_display_args(df: Any, max_rows: Any, debug: Any) -> None:
    if not isinstance(df, pd.DataFrame):
        raise ConfigurationError(f"df must be a pandas DataFrame, got {type(df).__name__}.")
    if not isinstance(debug, bool):
        raise ConfigurationError(f"debug must be a bool, got {debug!r}.")
    _check_row_limit("max_rows", max_rows)


def _check_title(title: Any, requirement: str) -> None:
    if title is not None and not isinstance(title, str):
        raise ConfigurationError(f"{requirement}, got {type(title).__name__}.")


def _display(name: str, item: Any) -> None:
    if not _in_ipython():
        raise ConfigurationError(
            f"{name} needs a running IPython kernel, such as a Jupyter notebook."
        )
    from IPython.display import display

    display(item)


def _row_count(rows: int) -> str:
    return f"{rows:,} row{'' if rows == 1 else 's'}"


class _FullStyler(Styler):
    """A ``Styler`` that renders every cell, not just pandas' ``styler.render.max_elements``."""

    def _render_html(self, *args: Any, **kwargs: Any) -> str:
        rows, columns = self.data.shape
        cells = (rows + 1) * (columns + self.data.index.nlevels + 1)
        limit = max(cells, pd.get_option("styler.render.max_elements"))
        with pd.option_context("styler.render.max_elements", limit):
            return super()._render_html(*args, **kwargs)


def _has_default_index(df: pd.DataFrame) -> bool:
    """Whether the index is the unnamed ``0..n-1`` that pandas gives a new frame."""
    return df.index.name is None and df.index.equals(pd.RangeIndex(len(df)))


def _style_dataframe(
    df: pd.DataFrame,
    max_rows: int | None,
    *,
    hide_index: bool,
    from_end: bool = False,
    log_level: int = logging.INFO,
) -> Styler:
    if max_rows is None or len(df) <= max_rows:
        view = df
    else:
        view = df.tail(max_rows) if from_end else df.head(max_rows)
    recorded = df.attrs.get(KQL_TYPES_ATTR) or {}

    kql_types = [
        _kql_type(view, position, name, recorded) for position, name in enumerate(view.columns)
    ]

    with dependency_call(
        logger, "pandas Styler", level=log_level, rows=len(view), columns=len(view.columns)
    ):
        # Styler selects by label, so duplicate labels would format every duplicate each time
        # (slowly) and with the wrong formatter. Positional labels avoid that; the headers are
        # put back below.
        labels = list(view.columns)
        names = labels if view.columns.is_unique else list(range(len(labels)))
        styler = _FullStyler(view if names is labels else view.set_axis(names, axis=1))
        numeric: list[Any] = []
        for name, kql_type in zip(names, kql_types, strict=True):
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
        total_columns = [
            n for n, label in zip(names, labels, strict=True) if label in total_columns
        ]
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
        if names is not labels:
            styler = styler.relabel_index([html.escape(str(label)) for label in labels], axis=1)
        if hide_index:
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

    Values are shown the way Kusto returns them, by each column's KQL type. Needs a running IPython
    kernel. See docs/api.md for the arguments and errors.
    """
    shape = getattr(df, "shape", None)
    with public_call(
        logger,
        "display_dataframe",
        rejected=(ValueError,),
        debug=debug,
        rows=shape[0] if shape else None,
        columns=shape[1] if shape else None,
        max_rows=max_rows,
    ) as call:
        _check_display_args(df, max_rows, debug)
        _check_title(title, "title must be a string")
        styler = _style_dataframe(df, max_rows, hide_index=_has_default_index(df))
        call.update(shown_rows=len(styler.data))
        if title:
            with dependency_call(logger, "pandas Styler to_html", level=logging.DEBUG):
                table = styler.to_html()
            _display("display_dataframe", SplitTables(f"<h3>{html.escape(title)}</h3>{table}", 1))
        else:
            _display("display_dataframe", styler)


def frames_and_per_table(
    dfs: Any, *, ignore_empty: Any = False, **per_table: Any
) -> tuple[list[Any], dict[str, list[Any]]]:
    """Check ``dfs`` is a list or tuple and each ``per_table`` value is None or one per frame.

    Returns the frames and each ``per_table`` value as lists (None, and an empty one when
    ``ignore_empty`` is true, becomes all None).
    """
    if not isinstance(ignore_empty, bool):
        raise ConfigurationError(f"ignore_empty must be a bool, got {ignore_empty!r}.")
    if not isinstance(dfs, (list, tuple)):
        raise ConfigurationError(
            f"dfs must be a list or tuple of DataFrames, got {type(dfs).__name__}."
        )
    lists = {}
    for name, value in per_table.items():
        if value is None or (ignore_empty and isinstance(value, (list, tuple)) and not value):
            value = [None] * len(dfs)
        elif not isinstance(value, (list, tuple)) or len(value) != len(dfs):
            raise ConfigurationError(
                f"{name} must be a list with one entry per DataFrame ({len(dfs)})."
            )
        lists[name] = list(value)
    return list(dfs), lists


def display_dataframes(
    dfs: Sequence[pd.DataFrame],
    *,
    titles: Sequence[str | None] | None = None,
    max_rows: int | None = DEFAULT_MAX_ROWS,
    ignore_empty: bool = False,
    debug: bool = False,
) -> None:
    """Show each DataFrame of a list with ``display_dataframe``, in order.

    The arguments are checked before any frame is shown. See docs/api.md for the arguments and
    errors.
    """
    with public_call(
        logger,
        "display_dataframes",
        rejected=(ValueError,),
        debug=debug,
        frames=len(dfs) if isinstance(dfs, (list, tuple)) else None,
    ):
        frames, lists = frames_and_per_table(dfs, ignore_empty=ignore_empty, titles=titles)
        for df, title in zip(frames, lists["titles"], strict=True):
            _check_display_args(df, max_rows, debug)
            _check_title(title, "titles must hold strings or None")
        for df, title in zip(frames, lists["titles"], strict=True):
            display_dataframe(df, title=title, max_rows=max_rows, debug=debug)


class SplitTables:
    """The HTML of one or more headed tables, rendered by Jupyter as one cell output."""

    def __init__(self, html_text: str, tables: int) -> None:
        """Hold the already escaped HTML of the headings and ``tables`` tables."""
        self._html = html_text
        self._tables = tables

    def __repr__(self) -> str:
        return f"SplitTables({self._tables} table{'' if self._tables == 1 else 's'})"

    def _repr_html_(self) -> str:
        return self._html


def _named_columns(names: list[Any], argument: str, value: Any) -> list[Any]:
    try:
        requested = [value] if isinstance(value, str) else list(value)
    except TypeError:
        raise ConfigurationError(
            f"{argument} must be a column name or a list of them, got {value!r}."
        ) from None
    invalid = [n for n in requested if names.count(n) != 1 or requested.count(n) != 1]
    if invalid:
        raise ConfigurationError(
            f"{argument} must each name one column of df, once; not {invalid!r}."
        )
    return requested


def _shown_positions(names: list[Any], key: Any, columns: Any) -> list[int]:
    if columns is None:
        return [position for position, name in enumerate(names) if name != key]
    return [names.index(name) for name in _named_columns(names, "columns", columns)]


def _sort_directions(ascending: Any, columns: int) -> bool | list[bool]:
    """Return ``ascending`` if it is a bool, else it as a list with one bool per sort column."""
    if isinstance(ascending, bool):
        return ascending
    try:
        directions = list(ascending)
    except TypeError:
        directions = None
    if (
        directions is None
        or len(directions) != columns
        or not all(isinstance(d, bool) for d in directions)
    ):
        raise ConfigurationError(
            f"ascending must be a bool or one bool per sort_by column, got {ascending!r}."
        )
    return directions


def _group_rows(df: pd.DataFrame, key_position: int) -> dict[tuple[bool, bool, str], list[int]]:
    """Row positions of ``df`` by the rendered value of its key column, in order of appearance."""
    recorded = df.attrs.get(KQL_TYPES_ATTR) or {}
    key = df.columns[key_position]
    render_cell = _cell_formatter(_kql_type(df, key_position, key, recorded))
    groups: dict[tuple[bool, bool, str], list[int]] = {}
    for row, value in enumerate(df.iloc[:, key_position]):
        text = render_cell(value)
        groups.setdefault((_is_null(value), text == "", text), []).append(row)
    return groups


def _sorted_rows(table: pd.DataFrame, sort_names: list[Any], ascending: Any) -> pd.DataFrame:
    try:
        return table.sort_values(sort_names, ascending=ascending, kind="stable")
    except TypeError:
        raise ConfigurationError(
            f"sort_by {sort_names!r} has values that cannot be compared."
        ) from None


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

    Null and empty keys are grouped under ``(null)`` and ``(empty)``, so no row is dropped. See
    docs/api.md for the arguments and errors.
    """
    shape = getattr(df, "shape", None)
    with public_call(
        logger,
        "display_dataframe_by",
        rejected=(ValueError,),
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
        _check_display_args(df, max_rows, debug)
        _check_row_limit("head", head)
        _check_row_limit("tail", tail)
        if head is not None and tail is not None:
            raise ConfigurationError("Give head or tail, not both.")
        limit = min((n for n in (head, tail, max_rows) if n is not None), default=None)
        names = df.columns.tolist()
        if names.count(key) != 1:
            raise ConfigurationError(f"key must name exactly one column of df, got {key!r}.")
        shown = _shown_positions(names, key, columns)
        sort_names = [] if sort_by is None else _named_columns(names, "sort_by", sort_by)
        ascending = _sort_directions(ascending, len(sort_names))
        groups = _group_rows(df, names.index(key))

        if len(groups) > MAX_GROUPS:
            warn_user(
                logger,
                f"display_dataframe_by has {len(groups):,} groups; showing the first "
                f"{MAX_GROUPS:,}. Filter the data or choose a column with fewer values.",
            )
        hide_index = _has_default_index(df)
        parts: list[str] = []
        for (is_null, is_empty, text), rows in islice(groups.items(), MAX_GROUPS):
            heading = _NULL_HEADING if is_null else _EMPTY_HEADING if is_empty else text
            table = df.iloc[rows]
            if sort_names:
                table = _sorted_rows(table, sort_names, ascending)
            styler = _style_dataframe(
                table.iloc[:, shown],
                limit,
                hide_index=hide_index,
                from_end=tail is not None,
                log_level=logging.DEBUG,
            )
            # Styler's default 5-hex-digit ids could collide within one output and mix tables' CSS.
            styler = styler.set_uuid(uuid4().hex)
            with dependency_call(
                logger, "pandas Styler to_html", level=logging.DEBUG, rows=len(rows)
            ):
                parts.append(f"<h3>{heading}</h3>{styler.to_html()}")
        call.update(tables=len(parts))
        _display(
            "display_dataframe_by", SplitTables("".join(parts) or "<p>No rows.</p>", len(parts))
        )


def _html_with_row_count(df: pd.DataFrame) -> str | None:
    table = df._repr_html_()
    if table is None:
        return None
    return f"<p>{_row_count(len(df))}</p>{table}"


def show_row_counts() -> None:
    with contextlib.suppress(Exception):
        shell = sys.modules["IPython"].get_ipython()
        shell.display_formatter.formatters["text/html"].for_type(pd.DataFrame, _html_with_row_count)
