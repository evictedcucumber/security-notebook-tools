"""Public query entry points and the result cache."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import stat
import sys
import threading
import time
import warnings
from collections import OrderedDict
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import pandas as pd

from ._adx import ADXClient
from ._auth import account_key, clear_account_cache, clear_credential_cache, get_credential
from ._config import (
    resolve_adx_database,
    resolve_cluster_uri,
    resolve_tenant_id,
    resolve_workspace_id,
    resolve_workspace_resource_id,
)
from ._errors import public_call, unexpected_errors
from ._exceptions import ConfigurationError, PartialResultError
from ._format import KQL_TYPES_ATTR
from ._log import clear_root_cache, dependency_call, fingerprint
from ._profile import PROFILE_ATTR, STATISTICS_ATTR, profile_dict
from ._profile_render import show_profile
from ._render import set_visualization
from ._sentinel import SentinelClient, _table_to_df
from ._tablepolicy import clear_policy_cache
from ._timerange import Timespan, normalize_timespan, resolve_timespan, validate_timespan
from ._util import _append_kql, _check_bool, _check_kql, _check_timeout

logger = logging.getLogger("security_notebook_tools.query")
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep

Target = Literal["sentinel", "adx"]
DEFAULT_TIMEOUT = 300
RESULT_CACHE_SIZE = 32
# Cache memory bounds, by ``_nbytes``: a larger result is returned but not
# cached; past MAX_STORE_BYTES in one store, its oldest entries are dropped.
MAX_ENTRY_BYTES = 128 * 1024**2
MAX_STORE_BYTES = 512 * 1024**2
# Batch windows are stored apart from the result cache, for this many most recently used batch
# queries, so a long batch cannot evict its own windows. Keyed by batch query, then by account key
# and fetch arguments; each window holds its size in bytes.
BATCH_CACHE_SIZE = 4
_Tables = tuple[pd.DataFrame, ...]
_batch_results: OrderedDict[tuple, dict[tuple, tuple[_Tables, int]]] = OrderedDict()
_batch_lock = threading.Lock()
_results: OrderedDict[tuple, tuple[_Tables, int]] = OrderedDict()
_results_lock = threading.Lock()
# Bumped by clear_cache(), so a fetch that began before it is not stored after it.
_generation = 0

# ``fresh``: the fetch must not accept a result cached by the service (cache=False, no account).
_fetch = threading.local()

# Oldest result (seconds) the ADX query results cache may answer with. See _server_cache_age.
SERVER_CACHE_MAX_AGE = 300
# Most an ADX result may hold (the service default is 500,000 rows and 64 MB).
ADX_MAX_ROWS = 10_000_000
ADX_MAX_BYTES = 2 * 1024**3
_cleared_at: float | None = None  # time.monotonic() of the last clear_cache()


def _server_cache_age() -> int:
    """Seconds of age the ADX results cache may serve: never a result from before `clear_cache`."""
    if getattr(_fetch, "fresh", True):
        return 0
    if _cleared_at is None:
        return SERVER_CACHE_MAX_AGE
    return min(SERVER_CACHE_MAX_AGE, int(time.monotonic() - _cleared_at))


class _PartialResult(Exception):  # internal control flow, not an error
    """Carries a partial Sentinel result out of a cached fetch so it is returned but not cached."""

    def __init__(
        self, tables: tuple[pd.DataFrame, ...], message: str, error: object = None
    ) -> None:
        super().__init__(message)
        self.tables = tables
        self.message = message
        self.error = error


# Most clients kept at once (one per account, kind and settings). An evicted client is dropped,
# not closed, because a running query may still use it.
MAX_CLIENTS = 16
_clients: OrderedDict[tuple, Any] = OrderedDict()
_clients_lock = threading.Lock()


def _new_sentinel_client(
    workspace_id: str, resource_id: str, tenant_id: str | None
) -> SentinelClient:
    with unexpected_errors(logger, "Sentinel client setup"):
        credential = get_credential(tenant_id)
    return SentinelClient(workspace_id, credential, resource_id=resource_id, tenant_id=tenant_id)


def _new_adx_client(cluster_uri: str, tenant_id: str | None) -> ADXClient:
    """One ADX client serves every database on the cluster."""
    with unexpected_errors(logger, "ADX client setup"):
        credential = get_credential(tenant_id)
    return ADXClient(cluster_uri, credential=credential, tenant_id=tenant_id)


def _close_client(client: Any) -> None:
    try:
        if close := getattr(client, "close", None):
            close()
    except Exception:
        logger.debug("Closing a %s failed", type(client).__name__, exc_info=True)


def _cached_client(account: str, build, *args) -> tuple[Any, bool]:
    """Return the client ``build(*args)`` makes for this account, and whether it was reused.

    A client keeps the access token it fetched for about an hour, so each account gets its own.
    """
    key = (account, build, args)
    with _clients_lock:
        if key in _clients:
            _clients.move_to_end(key)
            return _clients[key], True
        client = _clients[key] = build(*args)
        while len(_clients) > MAX_CLIENTS:
            _clients.popitem(last=False)
        return client, False


@contextmanager
def _client(account: str | None, build, args: tuple, *, note_reuse: bool = False):
    """Yield the cached client for ``account``; with None, a one-off client closed after use."""
    if account is None:
        client = build(*args)
        try:
            yield client
        finally:
            _close_client(client)
        return
    client, reused = _cached_client(account, build, *args)
    if note_reuse and reused:
        logger.debug("Reusing the cached %s", type(client).__name__)
    yield client


def _clear_clients() -> None:
    """Drop the cached clients, closing those that can be."""
    with _clients_lock:
        clients = list(_clients.values())
        _clients.clear()
    for client in clients:
        _close_client(client)


def _partial_result(
    tables: tuple[pd.DataFrame, ...], exc: PartialResultError, profile: bool
) -> _PartialResult:
    """Wrap a partial result for the caller; it is logged already and not cached."""
    if profile and (statistics := getattr(exc, "statistics", None)):
        tables = tables or (pd.DataFrame(),)
        tables[0].attrs[STATISTICS_ATTR] = statistics
    logger.info("Partial result is returned but not stored in the result cache")
    return _PartialResult(tables, str(exc), exc.partial_error)


def _sentinel_tables(
    account: str | None,
    workspace_id: str,
    resource_id: str,
    tenant_id: str | None,
    kql: str,
    timespan: Timespan | None,
    timeout: int,
    profile: bool = False,
) -> tuple[pd.DataFrame, ...]:
    """Fetch all tables of a Sentinel query; a partial result raises ``_PartialResult``."""
    logger.info("Result cache miss; running the query on Sentinel")
    try:
        with _client(
            account, _new_sentinel_client, (workspace_id, resource_id, tenant_id)
        ) as client:
            return tuple(
                client.query_tables(
                    kql,
                    timespan,
                    raise_on_partial=True,
                    server_timeout=timeout,
                    **({"profile": True} if profile else {}),
                )
            )
    except PartialResultError as exc:
        with dependency_call(logger, "pandas DataFrame conversion", target="sentinel_partial"):
            tables = tuple(_table_to_df(t) for t in exc.partial_data or ())
            set_visualization(list(tables), exc.visualization)
        raise _partial_result(tables, exc, profile) from exc


def _adx_tables(
    account: str | None,
    cluster_uri: str,
    tenant_id: str | None,
    database: str,
    kql: str,
    timeout: int,
    profile: bool = False,
) -> tuple[pd.DataFrame, ...]:
    """Fetch all result tables of an ADX query or ``.show`` command."""
    logger.info("Result cache miss; running the query on ADX")
    props: dict[str, Any] = {"servertimeout": timedelta(seconds=timeout)}
    is_command = kql.lstrip().startswith(".")
    if not is_command:
        props["truncationmaxrecords"] = ADX_MAX_ROWS
        props["truncationmaxsize"] = ADX_MAX_BYTES
        if age := _server_cache_age():
            props["query_results_cache_max_age"] = timedelta(seconds=age)
    extra = {"profile": True} if profile else {}
    with _client(account, _new_adx_client, (cluster_uri, tenant_id), note_reuse=True) as client:
        if is_command:
            return (client.show(kql, database, properties=props),)
        try:
            return tuple(client.query_tables(kql, database, properties=props, **extra))
        except PartialResultError as exc:
            raise _partial_result(tuple(exc.partial_data or ()), exc, profile) from exc


# Batch windows that timed out, so a re-run splits them at once instead of waiting a full timeout.
# Keyed like the result cache; the value is (elapsed seconds, time.monotonic()). Entries expire
# after TIMED_OUT_TTL so a transient timeout does not split the window for good.
TIMED_OUT_SIZE = 512
TIMED_OUT_TTL = 30 * 60
_timed_out: dict[tuple, tuple[float, float]] = {}
_timed_out_lock = threading.Lock()


def _query_key(target: Target, kql: str, timespan: Timespan | None, timeout: int) -> tuple:
    if target == "sentinel":
        return (
            "sentinel",
            resolve_workspace_id(),
            resolve_workspace_resource_id(),
            resolve_tenant_id(),
            kql,
            normalize_timespan(timespan),
            timeout,
        )
    cluster_uri = resolve_cluster_uri()
    database = resolve_adx_database(cluster_uri)
    return ("adx", cluster_uri, resolve_tenant_id(), database, kql, timeout)


def window_key(target: Target, kql: str, timespan: Timespan | None, timeout: int) -> tuple:
    """The identity of a batch window's query for the result cache, led by the account hash."""
    return (account_key(), *_query_key(target, kql, timespan, timeout))


class BatchRun:
    """One run of a batch query: its key in the window store and the windows it has used.

    ``generation`` is the cache generation at the start: a window still running after
    ``clear_cache()`` stores nothing and remembers no timeout.
    """

    def __init__(self, target: Target, kql: str, timeout: int) -> None:
        """Key the run by ``kql`` without a window's prefix (reads the env)."""
        self.key = _query_key(target, kql, None, timeout)
        self.used: set[tuple] = set()
        self.generation = _generation

    def keep_only_used(self) -> None:
        """Drop the windows this run did not use; called on success, so a failed run keeps all."""
        with _batch_lock:
            windows = _batch_results.get(self.key, {})
            for window in windows.keys() - self.used:
                del windows[window]


def remember_timed_out(key: tuple, elapsed: float, generation: int) -> None:
    """Note that the window with this key timed out after ``elapsed`` seconds.

    Nothing is noted if ``clear_cache()`` ran since ``generation`` was read, or if the account
    is unknown (the key starts with None).
    """
    with _timed_out_lock:
        if generation != _generation or key[0] is None:
            return
        _timed_out.pop(key, None)
        _timed_out[key] = (elapsed, time.monotonic())
        while len(_timed_out) > TIMED_OUT_SIZE:
            del _timed_out[next(iter(_timed_out))]


def timed_out_before(key: tuple) -> float | None:
    """Seconds the window ran before it timed out in an earlier run, or None if unknown or old."""
    if key[0] is None:
        return None
    with _timed_out_lock:
        entry = _timed_out.get(key)
        if entry is None:
            return None
        elapsed, noted_at = entry
        if time.monotonic() - noted_at > TIMED_OUT_TTL:
            del _timed_out[key]
            return None
        return elapsed


_CONTAINERS = (dict, list, set)


def _detach_containers(df: pd.DataFrame) -> None:
    """Deep-copy dict, list and set cells of ``df`` in place: ``DataFrame.copy()`` shares them."""
    types = df.attrs.get("kql_types") or {}
    for position in range(df.shape[1]):
        kql_type = types.get(df.columns[position])
        if kql_type is not None and kql_type != "dynamic":
            continue
        column = df.iloc[:, position]
        if column.dtype != object:
            continue
        values = column.to_numpy(copy=True)
        changed = False
        for i, value in enumerate(values):
            if isinstance(value, _CONTAINERS):
                values[i] = copy.deepcopy(value)
                changed = True
        if changed:
            df.isetitem(position, pd.Series(values, index=df.index, dtype=object))


def _copies(tables: tuple[pd.DataFrame, ...] | list[pd.DataFrame]) -> list[pd.DataFrame]:
    """Return copies (attrs and nested dict/list/set cells too) so callers cannot change a cache."""
    copies = []
    for df in tables:
        frame = df.copy()
        _detach_containers(frame)
        frame.attrs = {key: copy.deepcopy(value) for key, value in df.attrs.items()}
        copies.append(frame)
    return copies


def _parse_json(value: object) -> object:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError, RecursionError:  # a plain string, as Log Analytics returns string scalars
        return value


def parse_dynamic_columns(df: pd.DataFrame) -> None:
    """Replace the JSON text in ``df``'s ``dynamic`` columns with the parsed values, in place."""
    types = df.attrs.get(KQL_TYPES_ATTR) or {}
    for position, name in enumerate(df.columns):
        if types.get(name) == "dynamic":
            values = [_parse_json(value) for value in df.iloc[:, position]]
            df.isetitem(position, pd.Series(values, index=df.index, dtype=object))


def _flag_partial(tables: list[pd.DataFrame], partial: bool) -> list[pd.DataFrame]:
    for df in tables:
        df.attrs["partial"] = partial
    return tables


_SIZE_SAMPLE = 64


def _nested_size(value: object) -> int:
    """Bytes of a dict, list or set cell and everything inside it."""
    size, pending = 0, [value]
    while pending:
        item = pending.pop()
        size += sys.getsizeof(item)
        if isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, (*_CONTAINERS, tuple)):
            pending.extend(item)
    return size


def _frame_nbytes(df: pd.DataFrame) -> int:
    """``memory_usage(deep=True)`` plus the nested contents of ``dynamic`` cells.

    ``memory_usage`` counts only the outer object of a dict or list cell, so the contents are
    sized on a sample of each object column and scaled up to its length.
    """
    size = int(df.memory_usage(index=True, deep=True).sum())
    for position in range(df.shape[1]):
        column = df.iloc[:, position]
        if column.dtype != object or column.empty:
            continue
        sample = column.iloc[:: max(1, len(column) // _SIZE_SAMPLE)]
        nested = sum(_nested_size(v) for v in sample if isinstance(v, _CONTAINERS))
        size += nested * len(column) // len(sample)
    return size


def _nbytes(tables: _Tables) -> int:
    return sum(_frame_nbytes(df) for df in tables)


def _too_large(size: int) -> bool:
    if size <= MAX_ENTRY_BYTES:
        return False
    logger.info(
        "Result of %d MiB is over the %d MiB cache limit; it is returned but not cached",
        size >> 20,
        MAX_ENTRY_BYTES >> 20,
    )
    return True


def _result_lookup(key: tuple) -> _Tables | None:
    with _results_lock:
        entry = _results.get(key)
        if entry is None:
            return None
        _results.move_to_end(key)
        return entry[0]


def _result_store(key: tuple, tables: _Tables, size: int, generation: int) -> None:
    """Keep the tables, dropping the least recently used past a limit; none after a clear."""
    with _results_lock:
        if generation != _generation:
            return
        _results[key] = (tables, size)
        _results.move_to_end(key)
        total = sum(entry[1] for entry in _results.values())
        while len(_results) > RESULT_CACHE_SIZE or total > MAX_STORE_BYTES:
            total -= _results.popitem(last=False)[1][1]


def _batch_lookup(run: BatchRun, window: tuple) -> _Tables | None:
    """The stored tables of a batch window, or None; marks the batch as most recently used."""
    with _batch_lock:
        run.used.add(window)
        windows = _batch_results.get(run.key)
        if windows is None:
            return None
        _batch_results.move_to_end(run.key)
        entry = windows.get(window)
        return entry[0] if entry else None


def _batch_store(run: BatchRun, window: tuple, tables: _Tables, size: int, generation: int) -> None:
    """Keep a batch window within the count and byte limits, dropping the oldest batches first."""
    with _batch_lock:
        if generation != _generation:
            return
        windows = _batch_results.setdefault(run.key, {})
        windows[window] = (tables, size)
        _batch_results.move_to_end(run.key)
        while len(_batch_results) > BATCH_CACHE_SIZE:
            dropped = len(_batch_results.popitem(last=False)[1])
            logger.info("Dropped %d stored window(s) of an older batch query", dropped)
        total = sum(entry[1] for stored in _batch_results.values() for entry in stored.values())
        while total > MAX_STORE_BYTES and len(_batch_results) > 1:
            older = _batch_results.popitem(last=False)[1]
            total -= sum(entry[1] for entry in older.values())
            logger.info(
                "Dropped %d stored window(s) of an older batch query to stay within the "
                "memory limit",
                len(older),
            )
        if total > MAX_STORE_BYTES:
            del windows[window]
            logger.info(
                "Window not stored: the batch query is over the %d MiB limit", MAX_STORE_BYTES >> 20
            )


def _cached_call(
    fetch, account: str | None, args: tuple, *, cache: bool, batch: BatchRun | None = None
) -> list[pd.DataFrame]:
    """Call ``fetch(account, *args)`` through the result cache (or the batch store).

    With an unknown account the cache is skipped; if the account changes mid-fetch the result
    is not stored.
    """
    _fetch.fresh = not cache or account is None
    if not cache or account is None:
        if cache:
            logger.debug("Result cache skipped: the signed-in account is unknown")
        else:
            logger.info("Result cache bypassed (cache=False); running the query")
        return list(fetch(account, *args))  # fresh and unshared, so no copy is needed
    key = (account, fetch, args)
    window = (account, args)
    generation = _generation
    if batch is not None:
        tables = _batch_lookup(batch, window)
        hit_message = "Returning cached window (clear_cache() or cache=False for fresh data)"
    else:
        tables = _result_lookup(key)
        hit_message = "Returning cached result (clear_cache() or cache=False for fresh data)"
    if tables is not None:
        logger.info(hit_message)
        return _copies(tables)
    tables = fetch(account, *args)  # a partial result raises and is not stored
    if account_key() != account:
        logger.info("The signed-in account changed during the query; the result is not cached")
        return list(tables)
    size = _nbytes(tables)
    if _too_large(size):
        return list(tables)
    if batch is not None:
        _batch_store(batch, window, tables, size, generation)
    else:
        _result_store(key, tables, size, generation)
    return _copies(tables)


def _warn_retention(kql: str, timespan: Timespan | None, account: str | None = None) -> None:
    """Warn if ``timespan`` is longer than the Analytics retention of the tables ``kql`` reads.

    ``account`` is the key captured when the call started (default: the current one), so the
    client matches the call's cache keys.
    """
    args = (resolve_workspace_id(), resolve_workspace_resource_id(), resolve_tenant_id())
    with _client(account or account_key(), _new_sentinel_client, args, note_reuse=True) as client:
        client.warn_retention(kql, timespan)


def _with_profile(tables: list[pd.DataFrame], started: float, profile: bool) -> list[pd.DataFrame]:
    if not profile:
        return tables
    tables = tables or [pd.DataFrame()]
    statistics = tables[0].attrs.pop(STATISTICS_ATTR, None)
    tables[0].attrs[PROFILE_ATTR] = profile_dict(statistics, time.perf_counter() - started)
    return tables


def _partial_tables(
    partial: _PartialResult,
    started: float,
    raise_on_partial: bool,
    warn_partial: bool,
    profile: bool,
) -> list[pd.DataFrame]:
    """Return the tables of a partial result flagged as partial, or raise ``PartialResultError``."""
    # built fresh for this call and never cached, so no copy is needed
    tables = list(partial.tables) or [pd.DataFrame()]
    if raise_on_partial:
        tables[0].attrs.pop(STATISTICS_ATTR, None)
        raise PartialResultError(
            partial.message,
            partial.error,
            _flag_partial(tables, True),
            visualization=tables[0].attrs.get("visualization"),
        ) from partial
    if warn_partial:
        # Attributed to the notebook cell, so the default filter does not hide a repeat.
        warnings.warn(partial.message, skip_file_prefixes=(_PACKAGE_DIR,))
    return _with_profile(_flag_partial(tables, True), started, profile)


def _query_sentinel(
    kql: str,
    timespan: Timespan | None,
    timeout: int,
    *,
    cache: bool = True,
    check_retention: bool = True,
    raise_on_partial: bool = False,
    warn_partial: bool = True,
    batch: BatchRun | None = None,
    profile: bool = False,
) -> list[pd.DataFrame]:
    """Run ``kql`` on Sentinel with the API time range ``timespan`` and return all tables.

    The retention warning comes before the cache lookup, so a cached repeat warns too; a batch
    warns once for its whole range instead. A partial result is not cached.
    """
    cache = cache and not profile
    account = account_key()
    if check_retention:
        _warn_retention(kql, timespan, account)
    args = (
        resolve_workspace_id(),
        resolve_workspace_resource_id(),
        resolve_tenant_id(),
        kql,
        normalize_timespan(timespan),
        timeout,
        profile,
    )
    started = time.perf_counter()
    try:
        tables = _cached_call(_sentinel_tables, account, args, cache=cache, batch=batch)
        return _with_profile(_flag_partial(tables, False), started, profile)
    except _PartialResult as partial:
        return _partial_tables(partial, started, raise_on_partial, warn_partial, profile)


def _query_adx(
    kql: str,
    timeout: int,
    *,
    cache: bool = True,
    raise_on_partial: bool = False,
    warn_partial: bool = True,
    batch: BatchRun | None = None,
    profile: bool = False,
) -> list[pd.DataFrame]:
    """Run ``kql`` (a query or ``.show`` command) on ADX and return all result tables.

    A truncated or partially failed result is handled like a partial Sentinel result.
    """
    cache = cache and not profile
    tenant_id = resolve_tenant_id()
    cluster_uri = resolve_cluster_uri()
    database = resolve_adx_database(cluster_uri)
    args = (cluster_uri, tenant_id, database, kql, timeout, profile)
    account = account_key()
    started = time.perf_counter()
    try:
        tables = _cached_call(_adx_tables, account, args, cache=cache, batch=batch)
        return _with_profile(_flag_partial(tables, False), started, profile)
    except _PartialResult as partial:
        return _partial_tables(partial, started, raise_on_partial, warn_partial, profile)


def _clear_stores() -> int:
    """Empty the result and batch stores; return how many results they held."""
    global _generation
    with _results_lock:
        _generation += 1
        count = len(_results)
        _results.clear()
    with _batch_lock:
        count += sum(len(windows) for windows in _batch_results.values())
        _batch_results.clear()
    return count


def _clear_timed_out() -> None:
    with _timed_out_lock:
        _timed_out.clear()


def clear_cache() -> None:
    """Forget cached query results, clients, credentials and table plans.

    Do not call it while a batch is running: a query of another thread that has not sent yet
    fails with a ``QueryError``.
    See docs/api.md for the arguments, return value and errors.
    """
    global _cleared_at
    with public_call(logger, "clear_cache"):
        _cleared_at = time.monotonic()
        results = _clear_stores()
        errors = []
        for step in (
            _clear_clients,
            clear_credential_cache,
            clear_account_cache,
            clear_policy_cache,
            _clear_timed_out,
            clear_root_cache,
        ):
            try:
                step()
            except Exception as exc:
                logger.debug("clear_cache step %s failed", step.__name__, exc_info=True)
                errors.append(exc)
        logger.info(
            "clear_cache: dropped %d stored result(s), the clients, credentials, table plans and "
            "the memory of timed-out batch windows",
            results,
        )
        if errors:
            raise errors[0]


def _check_run_args(
    timespan: object,
    target: object,
    timeout: object,
    cache: object,
    raise_on_partial: object,
    debug: object,
    profile: object,
) -> None:
    """Validate the arguments of one query run, other than the KQL."""
    _check_timeout(timeout)
    _check_bool("cache", cache)
    _check_bool("raise_on_partial", raise_on_partial)
    _check_bool("debug", debug)
    _check_bool("profile", profile)
    if target == "sentinel":
        validate_timespan(timespan)
    elif target != "adx":
        raise ConfigurationError(f"Unknown target {target!r}; use 'sentinel' or 'adx'.")
    elif timespan is not None:
        raise ConfigurationError(
            "timespan only applies to Sentinel; filter on time in the KQL for ADX."
        )


def _run_query(
    kql: str,
    timespan: Timespan | None,
    *,
    target: Target,
    timeout: int,
    cache: bool,
    raise_on_partial: bool,
    debug: bool,
    profile: bool,
) -> tuple[pd.DataFrame, list[pd.DataFrame]]:
    _check_kql(kql)
    _check_run_args(timespan, target, timeout, cache, raise_on_partial, debug, profile)
    if target == "sentinel":
        tables = _query_sentinel(
            kql,
            resolve_timespan(kql, timespan),
            timeout,
            cache=cache,
            raise_on_partial=raise_on_partial,
            profile=profile,
        )
    else:
        tables = _query_adx(
            kql, timeout, cache=cache, raise_on_partial=raise_on_partial, profile=profile
        )
    df = tables[0] if tables else _flag_partial([pd.DataFrame()], False)[0]
    return df, tables


def exec_query(
    kql: str,
    timespan: Timespan | None = None,
    *,
    append: str | None = None,
    target: Target = "sentinel",
    timeout: int = DEFAULT_TIMEOUT,
    cache: bool = True,
    raise_on_partial: bool = False,
    debug: bool = False,
    profile: bool = False,
    parse_dynamic: bool = False,
) -> pd.DataFrame:
    """Run KQL against Microsoft Sentinel (default) or Azure Data Explorer (ADX).

    Sentinel queries pass the best-effort cost guard (docs/cost-guard.md): only Analytics-plan
    tables may be read.
    See docs/api.md for the arguments, return value and errors.
    """
    with public_call(
        logger,
        "exec_query",
        target=target,
        timeout=timeout,
        cache=cache,
        raise_on_partial=raise_on_partial,
        debug=debug,
        profile=profile,
        parse_dynamic=parse_dynamic,
        kql=fingerprint(kql),
        append=fingerprint(append),
    ) as call:
        _check_bool("parse_dynamic", parse_dynamic)
        df, tables = _run_query(
            _append_kql(kql, append),
            timespan,
            target=target,
            timeout=timeout,
            cache=cache,
            raise_on_partial=raise_on_partial,
            debug=debug,
            profile=profile,
        )
        if profile:
            show_profile(df.attrs[PROFILE_ATTR], df.shape)
        if parse_dynamic:
            parse_dynamic_columns(df)
        call.update(tables=len(tables), rows=len(df), columns=len(df.columns))
        return df


MAX_FILE_BYTES = 4 * 1024**2  # a query file is text; a larger one is not a query


def _read_kql_file(path: object) -> str:
    """Return the text of a ``.kql`` file, raising ``ConfigurationError`` if it cannot be read."""
    if not isinstance(path, (str, os.PathLike)):
        raise ConfigurationError(f"path must be a str or os.PathLike, got {type(path).__name__}.")
    file = Path(path)
    if file.suffix.lower() != ".kql":
        raise ConfigurationError(f"path must be a .kql file, got {file.name!r}.")
    logger.debug("Reading KQL from %s", file)
    try:
        info = file.stat()
        if not stat.S_ISREG(info.st_mode):
            raise ConfigurationError(f"Could not read {file.name!r}: not a regular file.")
        if info.st_size > MAX_FILE_BYTES:
            raise ConfigurationError(
                f"{file.name!r} is {info.st_size} bytes; at most {MAX_FILE_BYTES} are read."
            )
        return file.read_text(encoding="utf-8-sig")
    except ConfigurationError:
        raise
    except UnicodeDecodeError as exc:
        raise ConfigurationError(f"{file.name!r} is not valid UTF-8.") from exc
    except OSError as exc:
        raise ConfigurationError(
            f"Could not read {file.name!r}: {exc.strerror or type(exc).__name__}."
        ) from exc
    except ValueError as exc:
        raise ConfigurationError(f"Could not read {file.name!r}: invalid path.") from exc


def exec_query_file(
    path: str | os.PathLike[str],
    timespan: Timespan | None = None,
    *,
    append: str | None = None,
    target: Target = "sentinel",
    timeout: int = DEFAULT_TIMEOUT,
    cache: bool = True,
    raise_on_partial: bool = False,
    debug: bool = False,
    profile: bool = False,
    parse_dynamic: bool = False,
) -> pd.DataFrame:
    """Run the KQL in a ``.kql`` file with ``exec_query``.

    The file is read on every call, so an edited file runs as a new query.
    See docs/api.md for the arguments, return value and errors.
    """
    with public_call(logger, "exec_query_file", target=target, debug=debug):
        return exec_query(
            _read_kql_file(path),
            timespan,
            append=append,
            target=target,
            timeout=timeout,
            cache=cache,
            raise_on_partial=raise_on_partial,
            debug=debug,
            profile=profile,
            parse_dynamic=parse_dynamic,
        )


MAX_RUNS = 100


def _check_int_range(name: str, value: Any, low: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= MAX_RUNS:
        raise ConfigurationError(f"{name} must be an int from {low} to {MAX_RUNS}, got {value!r}.")


def exec_query_runs(
    kql: str,
    runs: int,
    timespan: Timespan | None = None,
    *,
    append: str | None = None,
    target: Target = "sentinel",
    timeout: int = DEFAULT_TIMEOUT,
    warmup: int = 2,
    raise_on_partial: bool = True,
    debug: bool = False,
) -> list[pd.DataFrame]:
    """Run the same query several times, profiled, and return one DataFrame per run.

    Pass the list to ``compare_performance``.
    See docs/api.md for the arguments, return value and errors.
    """
    with public_call(
        logger,
        "exec_query_runs",
        runs=runs,
        warmup=warmup,
        target=target,
        timeout=timeout,
        raise_on_partial=raise_on_partial,
        debug=debug,
        kql=fingerprint(kql),
        append=fingerprint(append),
    ) as call:
        kql = _append_kql(kql, append)
        _check_int_range("runs", runs, 1)
        _check_int_range("warmup", warmup, 0)

        def run(kind: str, number: int, total: int) -> pd.DataFrame:
            started = time.perf_counter()
            df, _ = _run_query(
                kql,
                timespan,
                target=target,
                timeout=timeout,
                cache=False,
                raise_on_partial=raise_on_partial,
                debug=debug,
                profile=True,
            )
            logger.info(
                "exec_query_runs: %s %d of %d took %.2fs",
                kind,
                number,
                total,
                time.perf_counter() - started,
            )
            return df

        for number in range(1, warmup + 1):
            run("warm-up run", number, warmup)
        frames = []
        for number in range(1, runs + 1):
            df = run("run", number, runs)
            df.attrs["run"] = number
            frames.append(df)
        call.update(rows=len(frames[-1]))
        return frames


def _replacement_runs(
    replace: Any,
    values: Any,
    *,
    ignore_empty: bool = False,
) -> list[dict[str, str]]:
    """Validate ``replace`` and ``values`` and return each run's placeholder-to-value mapping.

    A single placeholder must already be wrapped in a list, with ``values`` wrapped to match.
    """
    if not isinstance(replace, list) or not replace:
        raise ConfigurationError("replace must be a string or a non-empty list of strings.")
    for placeholder in replace:
        if not isinstance(placeholder, str) or not placeholder:
            raise ConfigurationError("replace must hold only non-empty strings.")
    if len(set(replace)) != len(replace):
        raise ConfigurationError("replace must not repeat a string.")
    if not isinstance(values, list) or len(values) != len(replace):
        raise ConfigurationError(
            f"values must be a list with one entry per string in replace ({len(replace)})."
        )
    columns = [[value] if isinstance(value, str) else value for value in values]
    for column in columns:
        if not isinstance(column, list) or not all(isinstance(v, str) for v in column):
            raise ConfigurationError("values must hold strings or lists of strings.")
    lengths = {len(column) for column in columns}
    if len(lengths) != 1 or (0 in lengths and not ignore_empty):
        raise ConfigurationError(
            "Every entry of values must hold the same, non-zero number of strings (one per run)."
        )
    return [dict(zip(replace, run, strict=True)) for run in zip(*columns, strict=True)]


def _placeholder_pattern(placeholders: Iterable[str]) -> re.Pattern[str]:
    """One pattern for all placeholders, longest first, so ``A`` never matches inside ``AB``."""
    return re.compile("|".join(map(re.escape, sorted(placeholders, key=len, reverse=True))))


def exec_query_replace(
    kql: str,
    replace: str | list[str],
    values: str | list[str] | list[list[str]],
    timespan: Timespan | None = None,
    *,
    append: str | None = None,
    target: Target = "sentinel",
    timeout: int = DEFAULT_TIMEOUT,
    cache: bool = True,
    raise_on_partial: bool = False,
    ignore_empty: bool = False,
    debug: bool = False,
    parse_dynamic: bool = False,
) -> list[pd.DataFrame]:
    """Run a query once per set of text replacements and return one DataFrame per run.

    The text is replaced as is, with no quoting.
    See docs/api.md for the arguments, return value and errors.
    """
    with public_call(
        logger,
        "exec_query_replace",
        target=target,
        debug=debug,
        kql=fingerprint(kql),
        append=fingerprint(append),
    ) as call:
        kql = _append_kql(kql, append)
        _check_kql(kql)
        _check_bool("ignore_empty", ignore_empty)
        _check_bool("parse_dynamic", parse_dynamic)
        if isinstance(replace, str):
            replace, values = [replace], [values]
        runs = _replacement_runs(replace, values, ignore_empty=ignore_empty)
        if not runs:  # exec_query checks these per run, and there is none
            _check_run_args(timespan, target, timeout, cache, raise_on_partial, debug, False)
        placeholders = set(replace)
        pattern = _placeholder_pattern(placeholders)
        if set(pattern.findall(kql)) != placeholders:
            raise ConfigurationError("Every string in replace must appear in the KQL.")
        frames = [
            exec_query(
                pattern.sub(lambda match, mapping=mapping: mapping[match.group()], kql),
                timespan,
                target=target,
                timeout=timeout,
                cache=cache,
                raise_on_partial=raise_on_partial,
                debug=debug,
                parse_dynamic=parse_dynamic,
            )
            for mapping in runs
        ]
        call.update(runs=len(frames))
        return frames


def exec_query_file_replace(
    path: str | os.PathLike[str],
    replace: str | list[str],
    values: str | list[str] | list[list[str]],
    timespan: Timespan | None = None,
    *,
    append: str | None = None,
    target: Target = "sentinel",
    timeout: int = DEFAULT_TIMEOUT,
    cache: bool = True,
    raise_on_partial: bool = False,
    ignore_empty: bool = False,
    debug: bool = False,
    parse_dynamic: bool = False,
) -> list[pd.DataFrame]:
    """Run the KQL in a ``.kql`` file with ``exec_query_replace``.

    See docs/api.md for the arguments, return value and errors.
    """
    with public_call(logger, "exec_query_file_replace", target=target, debug=debug):
        return exec_query_replace(
            _read_kql_file(path),
            replace,
            values,
            timespan,
            append=append,
            target=target,
            timeout=timeout,
            cache=cache,
            raise_on_partial=raise_on_partial,
            ignore_empty=ignore_empty,
            debug=debug,
            parse_dynamic=parse_dynamic,
        )
