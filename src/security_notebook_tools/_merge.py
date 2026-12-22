"""The public ``merge_dataframe`` function: combine rows by key without running a query."""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable, Sequence
from typing import Any

import pandas as pd

from ._agg import _DEFAULT_AGG, _aggregate, _check_agg_args, agg_log_name, agg_name
from ._batch import PARTIAL_ATTR, PARTIAL_WINDOWS_ATTR, _merge
from ._errors import public_call
from ._exceptions import ConfigurationError
from ._format import KQL_TYPES_ATTR
from ._profile import PROFILE_ATTR
from ._util import _check_bool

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

    Runs no query. Rows that are already aggregates can only be re-combined with functions that
    compose, such as ``"sum"`` of counts or sums; a mean of means or a sum of ``dcount`` is wrong.
    See docs/api.md for the arguments, return value and errors.
    """
    frames = [df] if isinstance(df, pd.DataFrame) else df
    with public_call(
        logger,
        "merge_dataframe",
        debug=debug,
        frames=len(frames) if isinstance(frames, Sequence) else None,
        merge_on=merge_on,
        agg_column=agg_column,
        agg_func=agg_log_name(agg_func),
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
