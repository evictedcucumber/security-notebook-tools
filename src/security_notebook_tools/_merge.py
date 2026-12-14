"""The public ``merge_dataframe`` function: combine rows by key without running a query."""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable, Sequence
from typing import Any

import pandas as pd

from ._agg import _DEFAULT_AGG, _aggregate, _check_agg_args, _check_columns, agg_name
from ._batch import PARTIAL_ATTR, PARTIAL_WINDOWS_ATTR, _merge
from ._errors import public_call
from ._exceptions import ConfigurationError
from ._format import KQL_TYPES_ATTR
from ._profile import PROFILE_ATTR
from ._query import _check_bool

logger = logging.getLogger("security_notebook_tools.merge")


def merge_dataframe(
    df: pd.DataFrame | Sequence[pd.DataFrame],
    merge_on: str | Sequence[str],
    agg_column: str | Sequence[str],
    agg_func: str | Callable[..., Any] = _DEFAULT_AGG,
    *,
    ignore_empty: bool = False,
    debug: bool = False,
) -> pd.DataFrame:
    """Merge rows that share a key: group by ``merge_on`` and aggregate ``agg_column``.

    This is the ``merge_on``/``agg_column``/``agg_func`` step of ``exec_batch_query`` on data
    you already have, such as several ``exec_query`` results over different periods or
    workspaces. No query is run. A list of DataFrames is concatenated first. Null keys are kept
    as their own group, as in KQL. Other columns are dropped. ``df`` is not modified.

    Rows that are already aggregates can only be re-combined with functions that compose
    (``"sum"`` of counts or sums, ``"min"`` of mins, ``"max"`` of maxes). A mean of means, a sum
    of ``dcount`` or a ``nunique`` of per-period values is wrong; for an average, aggregate the
    sum and the count with ``"sum"`` and divide in pandas.

    Args:
        df: A DataFrame, or a list (any sequence) of DataFrames, usually ``exec_query`` or
            ``exec_batch_query`` results.
        merge_on: Column name or names to group the rows by. Must be non-empty and share no
            column with ``agg_column``.
        agg_column: Column name or names to aggregate.
        agg_func: How to aggregate every ``agg_column`` (default ``"sum"``): any pandas
            ``GroupBy.agg`` function name (``"sum"``, ``"min"``, ``"max"``, ``"mean"``,
            ``"count"``, ``"first"``, ``"last"`` ...) or a callable.
        ignore_empty: If true, an empty list or tuple for ``df`` is accepted and gives an empty
            DataFrame with the ``merge_on`` then ``agg_column`` columns. Default false: it raises.
        debug: If true, also print this call's DEBUG log records to the cell output, unredacted
            (they are never written to the log file). Default false. See docs/logging.md.

    Returns:
        A new DataFrame with one row per distinct key sorted by the keys, with the ``merge_on``
        columns then the ``agg_column`` columns and a fresh index (no rows for an empty ``df``).
        ``attrs["kql_types"]`` keeps the key types; an aggregated column keeps its type for
        ``sum``, ``min``, ``max``, ``first`` and ``last``, becomes ``long`` for
        ``count``, ``nunique`` and ``size``, ``real`` for ``mean``, ``median``, ``std`` and ``var``,
        and has no entry otherwise.
        ``attrs["partial"]`` is True if any input had it True.

    Raises:
        ConfigurationError: ``df`` is not a DataFrame or a non-empty sequence of DataFrames (an
            empty list or tuple is allowed with ``ignore_empty``); ``merge_on`` or ``agg_column``
            is empty, not column names, repeated or overlapping; ``agg_func`` is not a name or
            callable; ``debug`` or ``ignore_empty`` is not a bool; a named column is
            not in the DataFrame; or pandas cannot aggregate. It is also a ``ValueError``.

    Example:
        >>> from datetime import datetime
        >>> from security_notebook_tools import exec_query, merge_dataframe
        >>> kql = "SigninLogs | summarize n = count() by UserPrincipalName"
        >>> jan = exec_query(kql, timespan=(datetime(2026, 1, 1), datetime(2026, 2, 1)))
        >>> mar = exec_query(kql, timespan=(datetime(2026, 3, 1), datetime(2026, 4, 1)))
        >>> both = merge_dataframe([jan, mar], "UserPrincipalName", "n")  # one row per user
        >>> raw = exec_query("SigninLogs | project UserPrincipalName, AppDisplayName")
        >>> apps = merge_dataframe(raw, "UserPrincipalName", "AppDisplayName", "nunique")
    """
    frames = [df] if isinstance(df, pd.DataFrame) else df
    with public_call(
        logger,
        "merge_dataframe",
        debug=debug,
        frames=len(frames) if isinstance(frames, Sequence) else None,
        merge_on=merge_on,
        agg_column=agg_column,
        agg_func=agg_name(agg_func) if callable(agg_func) or isinstance(agg_func, str) else None,
    ) as call:
        _check_bool("ignore_empty", ignore_empty)
        if (
            isinstance(frames, str)
            or not isinstance(frames, Sequence)
            or not (frames or (ignore_empty and isinstance(frames, (list, tuple))))
            or not all(isinstance(item, pd.DataFrame) for item in frames)
        ):
            raise ConfigurationError(
                "df must be a pandas DataFrame or a non-empty list of DataFrames, "
                f"got {type(df).__name__}."
            )
        keys, cols = _check_agg_args(merge_on, agg_column, agg_func)
        _check_bool("debug", debug)
        if not frames:
            return pd.DataFrame(columns=[*keys, *cols])
        merged = _merge(list(frames)) if len(frames) > 1 else frames[0]
        _check_columns(merged, keys + cols, "the DataFrame")
        out = _aggregate(merged, keys, cols, agg_func, log=logger, where="the DataFrame")
        # groupby.agg keeps attrs for named functions but drops them for callables: restate the
        # ones that describe the result, and none of the others (such as a pivot's totals)
        types = out.attrs.get(KQL_TYPES_ATTR)
        out.attrs = {} if types is None else {KQL_TYPES_ATTR: types}
        if PROFILE_ATTR in merged.attrs:
            out.attrs[PROFILE_ATTR] = copy.deepcopy(merged.attrs[PROFILE_ATTR])
        out.attrs[PARTIAL_ATTR] = bool(merged.attrs.get(PARTIAL_ATTR))
        if PARTIAL_WINDOWS_ATTR in merged.attrs:
            out.attrs[PARTIAL_WINDOWS_ATTR] = list(merged.attrs[PARTIAL_WINDOWS_ATTR])
        logger.info(
            "Merged %d rows into %d by %d key column(s) (%s of %d column(s))",
            len(merged),
            len(out),
            len(keys),
            agg_name(agg_func),
            len(cols),
        )
        call.update(rows=len(out), columns=len(out.columns))
        return out
