"""The public ``transpose_dataframe`` function: swap the rows and columns of a result."""

from __future__ import annotations

import copy
import logging

import pandas as pd

from ._agg import df_shape
from ._batch import PARTIAL_ATTR, PARTIAL_WINDOWS_ATTR
from ._errors import public_call
from ._exceptions import ConfigurationError
from ._format import DEFAULT_MAX_ROWS, KQL_TYPES_ATTR
from ._log import dependency_call
from ._util import _check_bool, warn_user

logger = logging.getLogger("security_notebook_tools.transpose")

_NAMES_COLUMN = "Column"


def transpose_dataframe(df: pd.DataFrame, *, debug: bool = False) -> pd.DataFrame:
    """Rotate a table: every column becomes a row and every row becomes a column.

    See docs/api.md for the arguments, return value and errors.
    """
    rows, columns = df_shape(df)
    with public_call(
        logger, "transpose_dataframe", debug=debug, rows=rows, columns=columns
    ) as call:
        if not isinstance(df, pd.DataFrame):
            raise ConfigurationError(f"df must be a pandas DataFrame, got {type(df).__name__}.")
        _check_bool("debug", debug)
        if len(df) > DEFAULT_MAX_ROWS:
            warn_user(
                logger,
                f"transpose_dataframe would make {len(df):,} columns; using only the first "
                f"{DEFAULT_MAX_ROWS:,} rows.",
            )
            df = df.head(DEFAULT_MAX_ROWS)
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
    """Return the result's KQL types; the cells have one only if all columns share it."""
    recorded = df.attrs.get(KQL_TYPES_ATTR) or {}
    types = {_NAMES_COLUMN: "string"}
    shared = {recorded.get(name) for name in df.columns}
    if len(shared) == 1 and (kql_type := shared.pop()) is not None:
        types.update(dict.fromkeys(headers[1:], kql_type))
    return types
