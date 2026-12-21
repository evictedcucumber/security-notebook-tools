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
from ._sentinel import _CLIENT_SERVER_DELTA, SentinelClient, _table_to_df
from ._tablepolicy import clear_policy_cache
from ._timerange import Timespan, normalize_timespan, resolve_timespan, validate_timespan

logger = logging.getLogger("security_notebook_tools.query")
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep

Target = Literal["sentinel", "adx"]
DEFAULT_TIMEOUT = 300
# Largest timeout (seconds) a ``timedelta`` and a thread wait (``threading.TIMEOUT_MAX``, 49 days
# on Windows) can hold, with the Sentinel deadline margin added.
MAX_TIMEOUT = min(
    timedelta.max // timedelta(seconds=1), int(threading.TIMEOUT_MAX) - _CLIENT_SERVER_DELTA
)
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


def _check_kql(kql: object) -> None:
    """Raise ``ConfigurationError`` unless ``kql`` is a non-blank string (never echoes it)."""
    if not isinstance(kql, str):
        raise ConfigurationError(f"kql must be a string, got {type(kql).__name__}.")
    if not kql.strip():
        raise ConfigurationError("kql must not be blank.")


def _append_kql(kql: object, append: object) -> object:
    if append is None:
        return kql
    _check_kql(kql)
    if not isinstance(append, str):
        raise ConfigurationError(f"append must be a string, got {type(append).__name__}.")
    if not append.strip():
        raise ConfigurationError("append must not be blank.")
    return f"{kql.rstrip()}\n{append.strip()}"


def _check_timeout(timeout: object) -> None:
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise ConfigurationError(
            f"timeout must be a positive integer number of seconds, got {timeout!r}."
        )
    if timeout > MAX_TIMEOUT:
        raise ConfigurationError(f"timeout must be at most {MAX_TIMEOUT} seconds.")


def _check_bool(name: str, value: object) -> None:
    if not isinstance(value, bool):
        raise ConfigurationError(f"{name} must be a bool, got {value!r}.")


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
        # query_tables already logged it; hand the data back without caching it.
        with dependency_call(logger, "pandas DataFrame conversion", target="sentinel_partial"):
            tables = tuple(_table_to_df(t) for t in exc.partial_data or ())
            set_visualization(list(tables), exc.visualization)
            if profile and (statistics := getattr(exc, "statistics", None)):
                tables = tables or (pd.DataFrame(),)
                tables[0].attrs[STATISTICS_ATTR] = statistics
        logger.info("Partial result is returned but not stored in the result cache")
        raise _PartialResult(tables, str(exc), exc.partial_error) from exc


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
            # query_tables already logged it; hand the data back without caching it.
            tables = tuple(exc.partial_data or ())
            if profile and (statistics := getattr(exc, "statistics", None)):
                tables = tables or (pd.DataFrame(),)
                tables[0].attrs[STATISTICS_ATTR] = statistics
            logger.info("Partial result is returned but not stored in the result cache")
            raise _PartialResult(tables, str(exc), exc.partial_error) from exc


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
    """Forget cached query results, and the cached clients, credentials and table plans.

    The next query fetches fresh data, creates new clients and credentials, and re-reads the
    Sentinel table plans. It also forgets which batch windows timed out (see ``min_interval`` of
    ``exec_batch_query``), so they are tried whole again. The old clients are closed: a request
    already sent still finishes, but a query of another thread that has not sent yet fails with a
    ``QueryError``, so do not call it while a batch is running.

    Switching account (``az login``, ``az account set``) needs no call: results, table plans and
    clients are kept per signed-in account, so a query fetches again as the new one. Call it to
    force fresh data.

    Raises:
        Exception: Every step runs; if some fail, the first error is raised after the rest.

    Example:
        >>> from security_notebook_tools import clear_cache
        >>> clear_cache()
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

    Authentication uses the Azure CLI, so run ``az login`` first. Connection details come from
    environment variables, read on every call:

    * Sentinel: ``SENTINEL_WORKSPACE_ID``, ``SENTINEL_SUBSCRIPTION_ID``,
      ``SENTINEL_RESOURCE_GROUP`` and ``SENTINEL_WORKSPACE_NAME`` (the last three locate the
      workspace in Azure for the cost guard below).
    * ADX: ``ADX_CLUSTER_URI`` and ``ADX_DATABASE``. To use ADX features on a Sentinel workspace
      (such as ``render anomalychart``), set ``ADX_CLUSTER_URI`` to its workspace URL and leave
      ``ADX_DATABASE`` unset; see docs/notebook-setup.md.
    * Both: ``AZURE_TENANT_ID`` (optional; defaults to the Azure CLI's current tenant).

    Cost guard (Sentinel, and ADX on a workspace URL): a query may only read Analytics-plan
    tables, because other plans bill per GB scanned. A query that fails the check, or whose table
    plans cannot be read, is never sent. Best effort, not a guarantee; see docs/cost-guard.md.

    Time range (Sentinel only) works like the Log Analytics portal's time picker:

    * The KQL has its own time filter and no ``timespan`` is given: no API time range is sent
      ("set in query").
    * The KQL has no time filter and no ``timespan`` is given: the last 1 day is used.
    * ``timespan`` is given and the KQL has no time filter: ``timespan`` is used.
    * ``timespan`` is given and the KQL also has a time filter: both apply (so the narrower
      range wins) and a warning is logged.

    A time filter is a ``where`` or ``filter`` clause on ``TimeGenerated``, ``Timestamp`` or a
    time function such as ``ago()``. One the check cannot see (in a stored function, say) is
    missed, and one anywhere in the query counts for the whole query, so filter every table the
    query reads or pass ``timespan``.

    Caching: identical queries are answered from memory, so a relative time range is not
    re-evaluated on a hit. Failures, partial results and very large results are not cached. Use
    ``cache=False`` or ``clear_cache()`` for fresh data.

    Args:
        kql: The KQL query, a non-blank string. With ``target="adx"``, text starting with ``.``
            is run as a management command, but only ``.show`` commands are allowed; any other
            raises ``ConfigurationError`` without contacting the service. ADX requests are
            read-only. With ``target="sentinel"`` or a workspace URL the query must pass the cost
            guard above.
        timespan: Sentinel only. A ``timedelta`` (the period ending now), a
            ``(start, end)`` tuple of datetimes, or a ``(start, timedelta)`` tuple. See the
            time range rules above. Passing it with ``target="adx"`` raises an error; filter
            on time in the KQL instead.
        append: KQL to add after ``kql`` for this call, such as ``"| sample 10"``, so a saved
            query can be reused with an extra step. It goes on a new line after ``kql`` (so a
            trailing ``//`` comment does not swallow it) and the combined text is what runs:
            the checks above, the time range rules and the cache key all see it. Default None
            (nothing added); otherwise a non-blank string.
        target: ``"sentinel"`` (default) or ``"adx"``.
        timeout: Server-side timeout in seconds (default 300); must be a positive
            ``int`` of at most about 292 years (49 days on Windows). Applies to both targets.
        cache: If true (default), return a cached result for an identical earlier query and
            keep this one for later. Pass false to always run the query (the result is not
            stored and does not replace a cached one). See Caching above.
        raise_on_partial: If true, a partial result (the service returned some data and an error,
            or ADX truncated the result at its row or size limit) raises ``PartialResultError``
            instead of being returned with a warning. Default false.
        debug: If true, also show this call's DEBUG log records in the cell output, unredacted
            (they are never written to the log file). Default false. See docs/logging.md.
        profile: If true, also show the query's performance statistics (everything the service
            returns: CPU, memory, cache, data scanned, execution time ...) as a table in the
            notebook cell's output; the returned DataFrame is unchanged. The query always runs
            fresh, as with ``cache=False``, and on Sentinel it also bypasses the Log Analytics
            response cache (``Cache-Control: no-cache``). Default false.
        parse_dynamic: If true, ``dynamic`` cells that hold JSON text (as Sentinel returns them)
            are replaced with the parsed value (``dict``, ``list``, number ...) using
            ``json.loads``; text that is not JSON is kept. Default false.

    Returns:
        The first result table, or an empty DataFrame if the query returned none. Sentinel
        datetime columns are UTC-aware and nested ``dynamic`` values are copies.
        ``df.attrs["kql_types"]``: each column's KQL type (``"long"``, ``"dynamic"`` ...).
        ``df.attrs["visualization"]``: the render spec (``"visualization"`` is the lower-case chart
        type, plus the query's render properties), only if the query ends in ``| render ...``.
        ``df.attrs["partial"]``: True if only partial data was returned (with a warning), False
        otherwise.
        A Sentinel ``UserWarning`` is emitted when the time range starts before a table's
        Analytics retention: older rows are in long-term retention and are not read.

    Raises:
        ConfigurationError: Invalid arguments, environment variables or KQL, or the cost guard
            rejects the query. Also a ``ValueError``.
        QueryError: The service rejected or failed the query, or the table plans could not be
            verified (the query is then not sent). ``QueryThrottledError``, ``QueryConnectionError``
            and ``QueryTransientError`` mark failures worth retrying; none is exported.
        PartialResultError: Only with ``raise_on_partial=True``: the result was partial (Sentinel
            partial result, or ADX truncation). A ``QueryError``; ``partial_error`` holds the
            service error and ``partial_data`` the list of DataFrames received so far (each with
            ``attrs["partial"]`` True).

    Example:
        >>> from datetime import timedelta
        >>> from security_notebook_tools import exec_query
        >>> df = exec_query("SigninLogs | take 100")  # last 1 day by default
        >>> df = exec_query("SigninLogs | where TimeGenerated > ago(7d)")  # set in query
        >>> df = exec_query("SigninLogs | take 100", timedelta(days=7))  # explicit range
        >>> df = exec_query("SigninLogs", append="| sample 10")  # 10 sample rows
        >>> df = exec_query("Events | take 100", target="adx", timeout=600)
        >>> tables = exec_query(".show tables", target="adx")  # management command
        >>> # With $ADX_CLUSTER_URI set to a workspace URL:
        >>> df = exec_query(
        ...     "SigninLogs | where TimeGenerated > ago(7d)"
        ...     " | make-series n=count() on TimeGenerated step 1h"
        ...     " | extend (a, s, b) = series_decompose_anomalies(n)"
        ...     " | render anomalychart with (anomalycolumns=a)",
        ...     target="adx",
        ... )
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

    The file is read as UTF-8 on every call (a leading byte order mark is dropped and line endings
    become LF), and its text is passed to ``exec_query`` with the other arguments, so the same
    validation, cost guard, time range rules and caching apply. The result cache is keyed by the
    KQL text, so an edited file runs as a new query.

    Args:
        path: Path to the file, a ``str`` or ``os.PathLike``. Its suffix must be ``.kql``
            (case-insensitive). A relative path is resolved against the current working
            directory (the notebook's folder in Jupyter).
        timespan: As for ``exec_query``.
        append: As for ``exec_query``: KQL added after the file's text for this call; the file
            is not changed.
        target: As for ``exec_query``.
        timeout: As for ``exec_query``.
        cache: As for ``exec_query``.
        raise_on_partial: As for ``exec_query``.
        debug: As for ``exec_query``.
        profile: As for ``exec_query``.
        parse_dynamic: As for ``exec_query``.

    Returns:
        The DataFrame ``exec_query`` returns for the file's text (and ``append``).

    Raises:
        ConfigurationError: ``path`` is not a ``str`` or ``os.PathLike``, does not end in
            ``.kql``, cannot be read (missing, not a regular file such as a directory or
            pipe, a path with a null byte, no permission), is over 4 MiB or is not valid UTF-8, or
            ``exec_query`` raises it for the file's text or the other arguments. It is also a
            ``ValueError``.
        QueryError: As for ``exec_query``.
        PartialResultError: As for ``exec_query``.

    Example:
        >>> from security_notebook_tools import exec_query_file
        >>> df = exec_query_file("queries/failed_signins.kql")
        >>> df = exec_query_file("queries/failed_signins.kql", append="| sample 10")
        >>> df = exec_query_file("queries/events.kql", target="adx")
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

    Pass the list to ``compare_performance`` for the median and spread. Runs go one after another
    and, as with ``exec_query(..., profile=True)``, bypass every cache and show no profile table.
    The ``warmup`` runs go first and are discarded; they count against the service's query limits
    like any run. Other arguments, the cost guard and time range rules are those of ``exec_query``.

    Args:
        kql: The KQL query, as for ``exec_query``.
        runs: How many times to run it, an ``int`` from 1 to 100.
        timespan: As for ``exec_query``.
        append: As for ``exec_query``.
        target: ``"sentinel"`` (default) or ``"adx"``.
        timeout: Server-side timeout in seconds per run (default 300).
        warmup: How many unmeasured runs to do first, an ``int`` from 0 to 100. Default 2.
        raise_on_partial: As for ``exec_query``. Default true: a partial run would skew the
            timings, and Log Analytics counts it as a failure, so repeating it can get the query
            blocked for several minutes.
        debug: If true, also show this call's DEBUG log records in the cell output, unredacted
            (they are never written to the log file). Default false. See docs/logging.md.

    Returns:
        A list of ``runs`` independent DataFrames, in run order. Each has the attributes of
        ``exec_query(..., profile=True)`` plus ``df.attrs["run"]``, the 1-based run number. If a
        run, warm-up included, fails, its error is raised and no list is returned.

    Raises:
        ConfigurationError: ``runs`` or ``warmup`` is out of range, or as for ``exec_query``.
            Also a ``ValueError``.
        QueryError: As for ``exec_query``.
        PartialResultError: As for ``exec_query``.

    Example:
        >>> from security_notebook_tools import compare_performance, exec_query_runs
        >>> a = exec_query_runs("SigninLogs | take 100", 5)
        >>> b = exec_query_runs("SigninLogs | where ResultType == 0 | take 100", 5)
        >>> compare_performance(a, b, labels=["all", "success"])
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
        if isinstance(runs, bool) or not isinstance(runs, int) or not 1 <= runs <= MAX_RUNS:
            raise ConfigurationError(f"runs must be an int from 1 to {MAX_RUNS}, got {runs!r}.")
        if isinstance(warmup, bool) or not isinstance(warmup, int) or not 0 <= warmup <= MAX_RUNS:
            raise ConfigurationError(f"warmup must be an int from 0 to {MAX_RUNS}, got {warmup!r}.")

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
    replace: str | list[str],
    values: str | list[str] | list[list[str]],
    *,
    ignore_empty: bool = False,
) -> list[dict[str, str]]:
    """Validate ``replace`` and ``values`` and return each run's placeholder-to-value mapping."""
    if isinstance(replace, str):
        replace, values = [replace], [values]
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

    Each string in ``replace`` is a placeholder in the KQL and the matching entry of ``values``
    lists what to put in its place, one value per run: run ``n`` replaces every placeholder with
    its ``n``-th value. All placeholders are replaced in one pass (longest first, so ``"TEST"``
    does not match inside ``"TEST1"``, and a value is never replaced again). The text is replaced
    as is, with no quoting. The runs go one after another, and each is an ``exec_query`` call
    with the replaced text, so the same validation, cost guard, time range rules and caching
    apply.

    Args:
        kql: The KQL query, as for ``exec_query``; it must contain every placeholder.
        replace: A placeholder, or a list of distinct placeholders: non-empty strings.
        values: For one placeholder, a string (one run) or a list of strings (one run each). For
            a list of placeholders, a list with one entry per placeholder, each a string or a list
            of strings; every entry must have the same number of strings, the number of runs.
        timespan: As for ``exec_query``.
        append: As for ``exec_query``: added after ``kql`` before the replacements are made.
        target: As for ``exec_query``.
        timeout: As for ``exec_query``, per run.
        cache: As for ``exec_query``.
        raise_on_partial: As for ``exec_query``.
        ignore_empty: If true, empty ``values`` lists (no runs) are accepted: no query is run and
            an empty list is returned. Default false: they raise.
        debug: As for ``exec_query``.
        parse_dynamic: As for ``exec_query``.

    Returns:
        A list of DataFrames, one per run in the order of the values, each as ``exec_query``
        returns it (empty if there are no runs and ``ignore_empty`` is true). If a run fails, its
        error is raised and no list is returned.

    Raises:
        ConfigurationError: ``replace`` or ``values`` does not have the shape above, a
            placeholder is not in the KQL, ``ignore_empty`` is not a bool, or ``exec_query``
            raises it for a run. It is also a
            ``ValueError``.
        QueryError: As for ``exec_query``.
        PartialResultError: As for ``exec_query``.

    Example:
        >>> from security_notebook_tools import exec_query_replace
        >>> frames = exec_query_replace(
        ...     "SigninLogs | where UserPrincipalName == 'USER' and AppDisplayName == 'APP'",
        ...     ["USER", "APP"],
        ...     [["alice@contoso.com", "bob@contoso.com"], ["Teams", "Outlook"]],
        ... )  # two runs: alice and Teams, then bob and Outlook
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
        runs = _replacement_runs(replace, values, ignore_empty=ignore_empty)
        if not runs:  # exec_query checks these per run, and there is none
            _check_run_args(timespan, target, timeout, cache, raise_on_partial, debug, False)
        placeholders = {replace} if isinstance(replace, str) else set(replace)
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

    The file is read once per call as for ``exec_query_file``, and its text is passed to
    ``exec_query_replace`` with the other arguments, so the same replacement rules, validation,
    cost guard, time range rules and caching apply.

    Args:
        path: As for ``exec_query_file``; the file's text must contain every placeholder.
        replace: As for ``exec_query_replace``.
        values: As for ``exec_query_replace``.
        timespan: As for ``exec_query``.
        append: As for ``exec_query_replace``: added after the file's text before the
            replacements are made; the file is not changed.
        target: As for ``exec_query``.
        timeout: As for ``exec_query``, per run.
        cache: As for ``exec_query``.
        raise_on_partial: As for ``exec_query``.
        ignore_empty: As for ``exec_query_replace``.
        debug: As for ``exec_query``.
        parse_dynamic: As for ``exec_query``.

    Returns:
        The list of DataFrames ``exec_query_replace`` returns for the file's text.

    Raises:
        ConfigurationError: ``path`` is invalid or the file cannot be read, as for
            ``exec_query_file``, or ``exec_query_replace`` raises it. It is also a ``ValueError``.
        QueryError: As for ``exec_query``.
        PartialResultError: As for ``exec_query``.

    Example:
        >>> from security_notebook_tools import exec_query_file_replace
        >>> frames = exec_query_file_replace(
        ...     "queries/signins_by_user.kql",  # contains 'USER'
        ...     "USER",
        ...     ["alice@contoso.com", "bob@contoso.com"],
        ... )  # two runs: alice, then bob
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
