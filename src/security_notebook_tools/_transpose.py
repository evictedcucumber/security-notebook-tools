"""The public ``transpose_dataframe`` function: swap the rows and columns of a result."""

from __future__ import annotations

import copy
import logging

import pandas as pd

from ._batch import PARTIAL_ATTR, PARTIAL_WINDOWS_ATTR
from ._errors import public_call
from ._exceptions import ConfigurationError
from ._format import KQL_TYPES_ATTR
from ._log import dependency_call
from ._query import _check_bool

logger = logging.getLogger("security_notebook_tools.transpose")

_NAMES_COLUMN = "Column"


def transpose_dataframe(df: pd.DataFrame, *, debug: bool = False) -> pd.DataFrame:
    """Rotate a table: every column becomes a row and every row becomes a column.

    Nothing is grouped, aggregated or sorted, unlike :func:`pivot_dataframe`. The result has a new
    ``RangeIndex``. Its first column, ``"Column"``, holds the old column names as text; each
    further column is one old row, named by its index label as text (``"0"``, ``"1"``, ... for a
    query result). To name the new columns by a column's values, make it the index first with
    ``df.set_index(name)``. Cells keep their values, so a new column can hold mixed types. ``df``
    is not modified.

    Args:
        df: The DataFrame to rotate, usually the result of ``exec_query``.
        debug: If true, also print this call's log records, at DEBUG and above, to the
            notebook cell's output while it runs. Default false. The lines are printed unredacted
            (debug output is not written to the file; be careful when sharing a notebook saved
            with debug output). See the
            logging section of the README.

    Returns:
        A new DataFrame as described above. If ``df`` has no rows, only the ``"Column"`` column.
        If all columns of ``df`` have the same recorded KQL type, the cells keep it in
        ``kql_types``. ``attrs["partial"]`` and ``attrs["partial_windows"]`` are copied from
        ``df`` when it has them.

    Raises:
        ConfigurationError: ``df`` is not a DataFrame, ``debug`` is not a bool, or two index
            labels give the same column name or one gives ``"Column"``. It is also a
            ``ValueError``.

    Example:
        >>> df = exec_query("SigninLogs | take 2")
        >>> display_dataframe(transpose_dataframe(df))  # one row per field
        >>> counts = exec_query("SigninLogs | summarize n = count() by UserPrincipalName")
        >>> transpose_dataframe(counts.set_index("UserPrincipalName"))  # one column per user
    """
    shape = getattr(df, "shape", None)
    with public_call(
        logger,
        "transpose_dataframe",
        debug=debug,
        rows=shape[0] if shape else None,
        columns=shape[1] if shape else None,
    ) as call:
        if not isinstance(df, pd.DataFrame):
            raise ConfigurationError(f"df must be a pandas DataFrame, got {type(df).__name__}.")
        _check_bool("debug", debug)
        headers = pd.Index([_NAMES_COLUMN, *map(str, df.index)])
        if not headers.is_unique:
            raise ConfigurationError(
                f"Index label(s) {headers[headers.duplicated()].unique().tolist()} are repeated "
                f"or equal {_NAMES_COLUMN!r}; call df.reset_index(drop=True) first."
            )
        with dependency_call(logger, "pandas transpose"):
            # As object, so pandas does not convert the cells to a dtype common to all columns.
            out = df.astype(object).T.reset_index(drop=True)
            out.columns = headers[1:]
            out.insert(0, _NAMES_COLUMN, [str(name) for name in df.columns])
        out.attrs = {KQL_TYPES_ATTR: _transposed_types(df, headers)}
        for key in (PARTIAL_ATTR, PARTIAL_WINDOWS_ATTR):
            if key in df.attrs:
                out.attrs[key] = copy.copy(df.attrs[key])
        call.update(rows=len(out), columns=len(out.columns))
        return out


def _transposed_types(df: pd.DataFrame, headers: pd.Index) -> dict[str, str]:
    """The KQL types of the result: the cells have one only if all columns of ``df`` share it."""
    recorded = df.attrs.get(KQL_TYPES_ATTR) or {}
    types = {_NAMES_COLUMN: "string"}
    shared = {recorded.get(name) for name in df.columns}
    if len(shared) == 1 and (kql_type := shared.pop()) is not None:
        types.update(dict.fromkeys(headers[1:], kql_type))
    return types
