"""The public ``pivot_dataframe`` function: cross-tabulate a query result."""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable, Sequence
from numbers import Integral
from typing import Any

import numpy as np
import pandas as pd

from ._agg import _DEFAULT_AGG, _agg_type, _names, agg_name
from ._errors import public_call
from ._exceptions import ConfigurationError
from ._format import KQL_TYPES_ATTR, PIVOT_TOTALS_ATTR
from ._log import dependency_call
from ._query import _check_bool

logger = logging.getLogger("security_notebook_tools.pivot")

_NULL_LABEL = "(null)"
_TOTAL = "Total"
# Internal column names; NUL cannot appear in a name a user would type.
_COUNT = "\0count"
_ALL = "\0all"


def pivot_dataframe(
    df: pd.DataFrame,
    index: str | Sequence[str],
    columns: str | Sequence[str],
    values: str | Sequence[str] | None = None,
    *,
    agg_func: str | Callable[..., Any] = _DEFAULT_AGG,
    fill_value: Any = None,
    totals: bool = False,
    max_columns: int | None = 100,
    debug: bool = False,
) -> pd.DataFrame:
    """Pivot a query result: one row per ``index`` key, one column per ``columns`` key.

    Without ``values`` the cells count the rows of each combination (missing combinations are 0,
    typed ``long``). With ``values`` the cells aggregate those columns with ``agg_func`` (default
    ``"sum"``); missing combinations are null unless ``fill_value`` is given. Null keys are kept
    as their own group and rows and columns are sorted by key.

    The result is a flat DataFrame with a new ``RangeIndex``: the ``index`` columns, then one
    string-named column per distinct ``columns`` key (``"(null)"`` for a null key, several
    ``columns`` joined with ``"_"``, prefixed ``"<value>_"`` when several ``values`` are given).
    Integer cells stay integers (``Int64``, null where a combination is missing).
    ``kql_types`` keeps the ``index`` types and types the cells by ``agg_func`` as
    ``merge_dataframe`` does (unknown for a callable). With ``totals``, ``display_dataframe``
    marks the totals. ``df`` is not modified.

    Args:
        df: The DataFrame to pivot, usually the result of ``exec_query``.
        index: Column name(s) whose distinct values become the rows.
        columns: Column name(s) whose distinct values become the new columns.
        values: Column name(s) to aggregate into the cells. ``None`` counts rows.
        agg_func: A pandas aggregation name (``"sum"``, ``"mean"``, ``"max"``, ``"nunique"``, ...)
            or a callable, applied to ``values``. Not allowed without ``values``.
        fill_value: Cell value for combinations with no rows. Not allowed without ``values``
            (which fills with 0).
        totals: Add a ``"Total"`` column (per row) and a ``"Total"`` row (per column, shown in the
            first ``index`` column), aggregated with the same function over the underlying rows.
            With several ``values`` the total columns are named ``"<value>_Total"``.
        max_columns: Raise instead of building more than this many value columns (totals not
            counted), as a guard against a high-cardinality ``columns`` key. ``None`` disables.
        debug: If true, also print this call's DEBUG log records to the cell output, unredacted
            (they are never written to the log file). Default false. See docs/logging.md.

    Returns:
        A new DataFrame as described above. If ``df`` has no rows, only the ``index`` columns (and
        the ``"Total"`` column if requested). ``attrs["partial"]`` and ``attrs["partial_windows"]``
        are copied from ``df`` when it has them, so a pivot of a partial result stays marked.

    Raises:
        ConfigurationError: An argument is invalid: a name is empty, repeated, used in more than
            one of ``index``, ``columns`` and ``values``, missing from ``df`` or repeated in it;
            ``agg_func`` or ``fill_value`` is given without ``values``; ``max_columns`` is not a
            positive integer or ``None``; ``totals`` or ``debug`` is not a bool;
            there are more columns than ``max_columns``; a generated header equals an ``index``
            column or another header; or pandas cannot aggregate.

    Example:
        >>> from security_notebook_tools import display_dataframe, exec_query, pivot_dataframe
        >>> df = exec_query("SigninLogs | project UserPrincipalName, ResultType, Duration")
        >>> display_dataframe(pivot_dataframe(df, "UserPrincipalName", "ResultType"))
        >>> by_user = pivot_dataframe(
        ...     df, "UserPrincipalName", "ResultType", "Duration", agg_func="mean", totals=True
        ... )
        >>> display_dataframe(by_user)
    """
    shape = getattr(df, "shape", None)
    with public_call(
        logger,
        "pivot_dataframe",
        debug=debug,
        rows=shape[0] if shape else None,
        columns=shape[1] if shape else None,
        index=index,
        pivot_columns=columns,
        values=values,
        agg_func=agg_name(agg_func) if callable(agg_func) or isinstance(agg_func, str) else None,
        totals=totals,
        max_columns=max_columns,
    ) as call:
        if not isinstance(df, pd.DataFrame):
            raise ConfigurationError(f"df must be a pandas DataFrame, got {type(df).__name__}.")
        idx = _names(_listable(index, "index"), "index")
        cols = _names(_listable(columns, "columns"), "columns")
        vals = None if values is None else _names(_listable(values, "values"), "values")
        if vals is None and (agg_func is not _DEFAULT_AGG or fill_value is not None):
            raise ConfigurationError(
                "agg_func and fill_value need values; without values the rows are counted."
            )
        if not callable(agg_func) and not (isinstance(agg_func, str) and agg_func):
            raise ConfigurationError(
                f"agg_func must be a non-empty string or a callable, got {agg_func!r}."
            )
        if max_columns is not None and (
            isinstance(max_columns, bool) or not isinstance(max_columns, int) or max_columns < 1
        ):
            raise ConfigurationError(
                f"max_columns must be a positive integer or None, got {max_columns!r}."
            )
        if not isinstance(totals, bool):
            raise ConfigurationError(f"totals must be a bool, got {totals!r}.")
        _check_bool("debug", debug)
        named = idx + cols + (vals or [])
        if len(set(named)) != len(named):
            shared = sorted({n for n in named if named.count(n) > 1})
            raise ConfigurationError(
                f"Column(s) {shared} are used more than once across index, columns and values."
            )
        repeated = [n for n in named if (df.columns == n).sum() > 1]
        if repeated:
            raise ConfigurationError(
                f"Column(s) {repeated} appear more than once in the DataFrame; rename them first."
            )
        missing = [n for n in named if n not in df.columns]
        if missing:
            raise ConfigurationError(
                f"Column(s) {missing} are not in the DataFrame; "
                f"available columns: {list(df.columns)}."
            )

        old = df.attrs.get(KQL_TYPES_ATTR) or {}
        cell_names = vals or [None]
        prefixed = vals is not None and len(vals) > 1

        def header(value: str | None, key: tuple[Any, ...]) -> str:
            text = "_".join(_NULL_LABEL if pd.isna(k) else str(k) for k in key)
            return f"{value}_{text}" if prefixed else text

        def total_name(value: str | None) -> str:
            return f"{value}_{_TOTAL}" if prefixed else _TOTAL

        total_columns = [total_name(v) for v in cell_names] if totals else []

        if df.empty:
            out = df[idx].reset_index(drop=True)
            if totals:
                for value in cell_names:
                    out[total_name(value)] = pd.Series(dtype="int64" if vals is None else "float64")
            pairs = list(zip(total_columns, cell_names, strict=False))
            result = _finish(out, idx, pairs, old, agg_func, total_columns, df)
            call.update(rows=len(result), columns=len(result.columns))
            return result

        work = df[named].copy()
        work[_ALL] = 0
        try:
            with dependency_call(logger, "pandas distinct column keys", columns=cols):
                distinct = (
                    work[cols]
                    .drop_duplicates()
                    .sort_values(cols, na_position="last", kind="stable")
                )
        except Exception as exc:
            raise ConfigurationError(f"Cannot pivot on {cols}: {exc}") from exc
        keys = list(distinct.itertuples(index=False, name=None))
        if max_columns is not None and len(keys) * len(cell_names) > max_columns:
            raise ConfigurationError(
                f"{cols} has {len(keys)} distinct keys, which would create "
                f"{len(keys) * len(cell_names)} columns, more than max_columns={max_columns}. "
                "Filter the data or raise or disable (None) max_columns."
            )
        headers = {(v, k): header(v, k) for v in cell_names for k in keys}
        pairs = [(h, v) for (v, _), h in headers.items()]
        pairs += list(zip(total_columns, cell_names, strict=False))
        generated = [name for name, _ in pairs]
        clash = sorted({h for h in generated if generated.count(h) > 1 or h in idx})
        if clash:
            raise ConfigurationError(
                f"Generated column header(s) {clash} collide with an index column or each other; "
                "rename the index columns or filter the data."
            )

        def aggregate(by: list[str], level: int = logging.DEBUG) -> pd.DataFrame:
            try:
                with dependency_call(logger, "pandas groupby aggregation", level=level, by=by):
                    grouped = work.groupby(by, dropna=False, sort=True)
                    if vals is None:
                        out = grouped.size().rename(_COUNT).reset_index()
                    elif agg_func == "size":  # GroupBy[list].agg("size") returns a Series
                        out = grouped.size().reset_index(name=vals[0])
                        for extra in vals[1:]:
                            out[extra] = out[vals[0]]
                    else:
                        out = grouped[vals].agg(agg_func).reset_index()
            except Exception as exc:
                raise ConfigurationError(
                    f"Cannot aggregate {vals or 'row counts'} with {agg_name(agg_func)!r} "
                    f"grouped by {by}: {exc}"
                ) from exc
            return out

        cells = aggregate(idx + cols, logging.INFO)
        cell_cols = [_COUNT] if vals is None else vals
        with dependency_call(logger, "pandas pivot reshape", keys=len(keys)):
            row_ids = cells.groupby(idx, dropna=False, sort=False).ngroup()
            rows = cells[idx].drop_duplicates().reset_index(drop=True)
            labels = [tuple(k) for k in cells[cols].itertuples(index=False, name=None)]
            parts = []
            for value, col in zip(cell_names, cell_cols, strict=True):
                long = pd.DataFrame(
                    {
                        "r": row_ids.to_numpy(),
                        "h": [header(value, k) for k in labels],
                        "v": _nullable_ints(cells[col], fill_value),
                    }
                )
                wide = long.pivot(index="r", columns="h", values="v")
                parts.append(wide.reindex(columns=[headers[value, k] for k in keys]))
            body = pd.concat(parts, axis=1).reset_index(drop=True)
            if vals is None:
                body = body.fillna(0).astype("int64")
            elif fill_value is not None:
                body = body.fillna(fill_value)
            out = pd.concat([rows, body], axis=1)

        if totals:
            row_totals = aggregate(idx)  # same keys, same sort order as ``rows``
            col_totals = aggregate(cols)
            grand = aggregate([_ALL])
            extra = {}
            for value, col in zip(cell_names, cell_cols, strict=True):
                out[total_name(value)] = row_totals[col].to_numpy()
                for k, cell in zip(
                    col_totals[cols].itertuples(index=False, name=None),
                    col_totals[col],
                    strict=True,
                ):
                    extra[header(value, k)] = cell
                extra[total_name(value)] = grand[col].iloc[0]
            first = {n: (_TOTAL if n == idx[0] else None) for n in idx}
            total_row = pd.DataFrame([{**first, **extra}], columns=list(out.columns))
            index_dtypes = out[idx[1:]].dtypes
            out = pd.concat([out, total_row], ignore_index=True)
            for name, dtype in index_dtypes.items():  # the null in the total row made them object
                out[name] = out[name].astype(_with_nulls(dtype))
        result = _finish(out, idx, pairs, old, agg_func, total_columns, df)
        call.update(rows=len(result), columns=len(result.columns))
        return result


def _listable(value: Any, label: str) -> Any:
    """Return ``value`` if it is a string or a non-dict iterable, else raise."""
    if isinstance(value, str) or (hasattr(value, "__iter__") and not isinstance(value, dict)):
        return value
    raise ConfigurationError(f"{label} must be a column name or a list of names, got {value!r}.")


def _nullable_ints(cells: pd.Series, fill_value: Any) -> pd.Series:
    """``cells`` as ``Int64`` if they are integers, so missing cells do not turn them to float.

    A ``fill_value`` that is not an integer would not fit, so the cells are left as they are.
    """
    integral_fill = fill_value is None or (
        isinstance(fill_value, Integral) and not isinstance(fill_value, bool)
    )
    if integral_fill and pd.api.types.is_integer_dtype(cells.dtype):
        return cells.astype("Int64")
    return cells


def _with_nulls(dtype: Any) -> Any:
    """``dtype``, or its nullable form if it is a NumPy integer or bool that cannot hold a null."""
    if isinstance(dtype, np.dtype) and dtype.kind in "iu":
        return f"{'UInt' if dtype.kind == 'u' else 'Int'}{dtype.itemsize * 8}"
    if isinstance(dtype, np.dtype) and dtype.kind == "b":
        return "boolean"
    return dtype


def _finish(
    out: pd.DataFrame,
    idx: list[str],
    pairs: list[tuple[str, str | None]],
    old: dict[str, str],
    agg_func: str | Callable[..., Any],
    total_columns: list[str],
    source: pd.DataFrame,
) -> pd.DataFrame:
    """Reset ``out.attrs`` to the pivot's own: types, totals and ``source``'s partial flags.

    ``pairs`` maps each cell column to its source value. If ``total_columns`` is non-empty, the
    last row of ``out`` (if it has rows) is the total row.
    """
    out.attrs = {}  # nothing of ``df``'s (render spec, profile, ...) describes the pivot
    types = {n: old[n] for n in idx if n in old}
    for name, value in pairs:
        kql_type = "long" if value is None else _agg_type(agg_func, old.get(value))
        if kql_type is not None:
            types[name] = kql_type
    if types:
        out.attrs[KQL_TYPES_ATTR] = types
    for key in ("partial", "partial_windows"):
        if key in source.attrs:
            out.attrs[key] = copy.copy(source.attrs[key])
    if total_columns:
        out.attrs[PIVOT_TOTALS_ATTR] = {
            "columns": total_columns,
            "row": len(out) - 1 if len(out) else None,  # ``out`` has a RangeIndex
            "label_column": idx[0],
        }
    return out
