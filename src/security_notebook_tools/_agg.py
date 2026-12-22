"""Shared grouping and aggregation helpers of the batch, merge and pivot modules."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

import pandas as pd

from ._exceptions import ConfigurationError
from ._format import KQL_TYPES_ATTR
from ._log import dependency_call
from ._render import VISUALIZATION_ATTR

logger = logging.getLogger("security_notebook_tools.agg")


class _DefaultAgg(str):
    """A "sum" that is told apart from a passed ``"sum"`` by identity."""

    __slots__ = ()


_DEFAULT_AGG = _DefaultAgg("sum")
_SAME_TYPE = {"sum", "min", "max", "first", "last"}
_LONG_TYPE = {"count", "nunique", "size"}
_REAL_TYPE = {"mean", "median", "std", "var"}


def agg_name(func: str | Callable[..., Any]) -> str:
    return func if isinstance(func, str) else getattr(func, "__name__", repr(func))


def agg_log_name(func: Any) -> str | None:
    """The name of ``func`` for log records, or None."""
    return agg_name(func) if callable(func) or isinstance(func, str) else None


def df_shape(df: Any) -> tuple[int | None, int | None]:
    """The (rows, columns) of ``df`` for log records; Nones if it has no shape."""
    shape = getattr(df, "shape", None)
    return (shape[0], shape[1]) if shape else (None, None)


def _check_agg_func(agg_func: Any, expected: str) -> None:
    """Raise ``ConfigurationError`` unless ``agg_func`` is a non-empty name or a callable."""
    if not callable(agg_func) and not (isinstance(agg_func, str) and agg_func):
        raise ConfigurationError(f"agg_func must be {expected}, got {agg_func!r}.")


def _names(value: str | Sequence[str], label: str) -> list[str]:
    try:
        items = [value] if isinstance(value, str) else list(value)
    except TypeError:
        raise ConfigurationError(
            f"{label} must be a column name or a list of names, got {value!r}."
        ) from None
    if not items:
        raise ConfigurationError(f"{label} must not be empty.")
    for item in items:
        if not isinstance(item, str) or not item:
            raise ConfigurationError(f"{label} must be non-empty column names, got {item!r}.")
    if len(set(items)) != len(items):
        raise ConfigurationError(f"{label} must not repeat a column, got {items!r}.")
    return items


def _check_columns(df: pd.DataFrame, needed: list[str], where: str = "the query result") -> None:
    missing = [name for name in needed if name not in df.columns]
    if missing:
        raise ConfigurationError(
            f"Column(s) {missing} named in merge_on/agg_column are not in {where}; "
            f"available columns: {list(df.columns)}."
        )


def _check_agg_args(
    merge_on: str | Sequence[str], agg_column: str | Sequence[str], agg_func: Any
) -> tuple[list[str], list[str]]:
    keys = _names(merge_on, "merge_on")
    cols = _names(agg_column, "agg_column")
    both = [name for name in keys if name in cols]
    if both:
        raise ConfigurationError(f"{both} cannot be in both merge_on and agg_column.")
    _check_agg_func(agg_func, "a function name or a callable")
    return keys, cols


def _agg_type(func: str | Callable[..., Any], original: str | None) -> str | None:
    if not isinstance(func, str):
        return None
    if func in _SAME_TYPE:
        return original
    if func in _LONG_TYPE:
        return "long"
    if func in _REAL_TYPE:
        return "real"
    return None


def _aggregate(
    merged: pd.DataFrame,
    keys: list[str],
    cols: list[str],
    func: str | Callable[..., Any],
    *,
    log: logging.Logger = logger,
    where: str = "the query result",
) -> pd.DataFrame:
    """Group ``merged`` by ``keys`` and aggregate ``cols`` with ``func``; keep ``kql_types``."""
    _check_columns(merged, keys + cols, where)
    try:
        with dependency_call(log, "pandas groupby aggregation", keys=keys, columns=cols):
            out = merged.groupby(keys, as_index=False, dropna=False, sort=True)[cols].agg(func)
    except Exception as exc:
        raise ConfigurationError(
            f"Cannot aggregate {cols} with {agg_name(func)!r} grouped by {keys}: {exc}"
        ) from exc
    old = merged.attrs.get(KQL_TYPES_ATTR) or {}
    types = {k: old[k] for k in keys if k in old}
    for col in cols:
        kql_type = _agg_type(func, old.get(col))
        if kql_type is not None:
            types[col] = kql_type
    if types:
        out.attrs[KQL_TYPES_ATTR] = types
    out.attrs.pop(VISUALIZATION_ATTR, None)  # the columns changed
    return out
