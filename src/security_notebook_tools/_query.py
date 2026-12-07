"""The public ``exec_query`` entry points (``_file``, ``_runs`` and ``_replace`` variants too).

Reads connection settings from the environment on every call and dispatches to the Sentinel or
ADX client. Clients are created on first use and cached per workspace/cluster, tenant and signed-in
account. Results
are cached in memory per resolved query (see :func:`exec_query`).
"""

from __future__ import annotations

import copy
import logging
import os
import re
import threading
import time
import warnings
from collections import OrderedDict
from contextlib import contextmanager
from datetime import timedelta
from functools import cache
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
from ._log import dependency_call, fingerprint
from ._profile import PROFILE_ATTR, STATISTICS_ATTR, profile_dict
from ._profile_render import show_profile
from ._render import set_visualization
from ._sentinel import _CLIENT_SERVER_DELTA, SentinelClient, _table_to_df
from ._tablepolicy import clear_policy_cache
from ._timerange import Timespan, resolve_timespan, validate_timespan

logger = logging.getLogger("security_notebook_tools.query")
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep

Target = Literal["sentinel", "adx"]
DEFAULT_TIMEOUT = 300
# Largest timeout (seconds) every use accepts: it must fit a ``timedelta`` (the ADX request option)
# and, with the Sentinel deadline margin added, a thread wait (``threading.TIMEOUT_MAX``, which is
# about 292 years on Linux and macOS and about 49 days on Windows).
MAX_TIMEOUT = min(
    timedelta.max // timedelta(seconds=1), int(threading.TIMEOUT_MAX) - _CLIENT_SERVER_DELTA
)
RESULT_CACHE_SIZE = 32
# Memory bounds of the result and batch window stores, measured with ``memory_usage(deep=True)``
# (a nested ``dynamic`` value counts as one object). A result over MAX_ENTRY_BYTES is returned but
# not cached; past MAX_STORE_BYTES in one store, its oldest entries are dropped.
MAX_ENTRY_BYTES = 128 * 1024**2
MAX_STORE_BYTES = 512 * 1024**2
# Batch windows are kept apart from the result cache, all windows of each of this many most
# recently used batch queries, so a long batch cannot evict its own windows (see _cached_call).
# Keyed by the batch query, then by the signed-in account's key and the window's fetch arguments;
# each window holds its size in bytes.
BATCH_CACHE_SIZE = 4
_Tables = tuple[pd.DataFrame, ...]
_batch_results: OrderedDict[tuple, dict[tuple, tuple[_Tables, int]]] = OrderedDict()
_batch_lock = threading.Lock()
_results: OrderedDict[tuple, tuple[_Tables, int]] = OrderedDict()
_results_lock = threading.Lock()
# Bumped by clear_cache(), so a fetch that began before it is not stored after it.
_generation = 0

# ``fresh`` is set by the caller for ``cache=False``: the fetch must not accept a result cached
# by the service either.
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
    """Raised inside a cached fetch so a partial Sentinel result is returned but not cached."""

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
    """Return ``kql`` with ``append`` on a new line after it, or ``kql`` if ``append`` is None."""
    if append is None:
        return kql
    _check_kql(kql)
    if not isinstance(append, str):
        raise ConfigurationError(f"append must be a string, got {type(append).__name__}.")
    if not append.strip():
        raise ConfigurationError("append must not be blank.")
    return f"{kql.rstrip()}\n{append.strip()}"


def _check_timeout(timeout: object) -> None:
    """Raise ``ConfigurationError`` unless ``timeout`` is a positive ``int`` a timedelta holds."""
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise ConfigurationError(
            f"timeout must be a positive integer number of seconds, got {timeout!r}."
        )
    if timeout > MAX_TIMEOUT:
        raise ConfigurationError(f"timeout must be at most {MAX_TIMEOUT} seconds.")


def _check_bool(name: str, value: object) -> None:
    """Raise ``ConfigurationError`` unless ``value`` is a ``bool``."""
    if not isinstance(value, bool):
        raise ConfigurationError(f"{name} must be a bool, got {value!r}.")


_clients: list[Any] = []  # every client created, so clear_cache() can close them
_clients_lock = threading.Lock()


def _tracked(client: Any) -> Any:
    """Remember ``client`` for :func:`_clear_clients` and return it."""
    with _clients_lock:
        _clients.append(client)
    return client


def _new_sentinel_client(
    workspace_id: str, resource_id: str, tenant_id: str | None
) -> SentinelClient:
    """Build a Sentinel client for this workspace, resource ID and tenant."""
    with unexpected_errors(logger, "Sentinel client setup"):
        credential = get_credential(tenant_id)
    return SentinelClient(workspace_id, credential, resource_id=resource_id, tenant_id=tenant_id)


def _new_adx_client(cluster_uri: str, tenant_id: str | None) -> ADXClient:
    """Build an ADX client for this cluster and tenant (one serves every database on it)."""
    with unexpected_errors(logger, "ADX client setup"):
        credential = get_credential(tenant_id)
    return ADXClient(cluster_uri, credential=credential, tenant_id=tenant_id)


def _close_client(client: Any) -> None:
    """Close ``client`` if it can be; a failure is only logged."""
    try:
        if close := getattr(client, "close", None):
            close()
    except Exception:
        logger.debug("Closing a %s failed", type(client).__name__, exc_info=True)


@cache
def _cached_client(account: str, build, *args):
    """Return the client ``build(*args)`` makes for this account, built once and remembered.

    A client keeps the access token it fetched for about an hour, so each account gets its own.
    """
    return _tracked(build(*args))


@contextmanager
def _client(account: str | None, build, args: tuple, *, note_reuse: bool = False):
    """Yield the client ``build(*args)`` makes for ``account``, the account read for this call.

    A known account has one cached client per connection, closed by :func:`_clear_clients`;
    ``note_reuse`` logs at DEBUG that it was reused. With an unknown account (None) nothing is
    reused: the client serves this one block and is closed after it.
    """
    if account is None:
        client = build(*args)
        try:
            yield client
        finally:
            _close_client(client)
        return
    before = _cached_client.cache_info().currsize
    client = _cached_client(account, build, *args)
    if note_reuse and _cached_client.cache_info().currsize == before:
        logger.debug("Reusing the cached %s", type(client).__name__)
    yield client


def _clear_clients() -> None:
    """Drop the cached Sentinel and ADX clients, closing those that can be, so new ones are made."""
    _cached_client.cache_clear()
    with _clients_lock:
        clients = _clients[:]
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
    """Fetch all tables of a Sentinel query; a partial result raises ``_PartialResult``.

    ``account`` is the signed-in account read at the start of the call (see :func:`_client`).
    """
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
    """Fetch all result tables of an ADX query or ``.show`` command.

    A query is sent with the result limit raised to :data:`ADX_MAX_ROWS` rows and
    :data:`ADX_MAX_BYTES` bytes and, unless the caller asked for fresh data, with
    ``query_results_cache_max_age`` (see :func:`_server_cache_age`). ``account`` is the signed-in
    account read at the start of the call (see :func:`_client`).
    """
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
        return tuple(client.query_tables(kql, database, properties=props, **extra))


# Windows of a batch that timed out, so a re-run goes straight to splitting them instead of
# waiting a full timeout again. Keyed like the result cache (signed-in account, target,
# connection, exact query text with the window's let-prefix, API time range, timeout); the value
# is how long the attempt ran and when (time.monotonic()). Oldest entries are dropped past this
# size, and an entry is forgotten after TIMED_OUT_TTL seconds, so a transient timeout does not
# split the window for good. Cleared by clear_cache().
TIMED_OUT_SIZE = 512
TIMED_OUT_TTL = 30 * 60
_timed_out: dict[tuple, tuple[float, float]] = {}
_timed_out_lock = threading.Lock()


def _query_key(target: Target, kql: str, timespan: Timespan | None, timeout: int) -> tuple:
    """The connection settings and arguments of a query, as the result cache sees them."""
    if target == "sentinel":
        return (
            "sentinel",
            resolve_workspace_id(),
            resolve_workspace_resource_id(),
            resolve_tenant_id(),
            kql,
            timespan,
            timeout,
        )
    cluster_uri = resolve_cluster_uri()
    database = resolve_adx_database(cluster_uri)
    return ("adx", cluster_uri, resolve_tenant_id(), database, kql, timeout)


def window_key(target: Target, kql: str, timespan: Timespan | None, timeout: int) -> tuple:
    """The identity of a batch window's query, as the result cache sees it (reads the env).

    The key starts with the hash of the signed-in account (see :func:`account_key`), so a window
    that timed out as one account is not remembered for another. It starts with None when the
    account is unknown, and then :func:`remember_timed_out` and :func:`timed_out_before` ignore it.
    """
    return (account_key(), *_query_key(target, kql, timespan, timeout))


class BatchRun:
    """One run of a batch query: its key in the window store and the windows it has used.

    The key names the batch query only. Each stored window is keyed by the signed-in account too
    (see :func:`_cached_call`), read per window, so an account switch during the run is seen.
    ``generation`` is the cache generation at the start of the run: a window still running
    after ``clear_cache()`` stores nothing and remembers no timeout.
    """

    def __init__(self, target: Target, kql: str, timeout: int) -> None:
        """Key the run by the batch query: ``kql`` without a window's prefix (reads the env)."""
        self.key = _query_key(target, kql, None, timeout)
        self.used: set[tuple] = set()
        self.generation = _generation

    def keep_only_used(self) -> None:
        """Drop the stored windows of this batch query that this run did not use.

        Called when the run succeeds, so the store holds one run per batch query, not every
        range it was ever run over; a failed run keeps them all for the re-run.
        """
        with _batch_lock:
            windows = _batch_results.get(self.key, {})
            for window in windows.keys() - self.used:
                del windows[window]


def remember_timed_out(key: tuple, elapsed: float, generation: int) -> None:
    """Note that the window with this :func:`window_key` timed out after ``elapsed`` seconds.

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
    """Replace dict, list and set cells of object columns of ``df`` by deep copies, in place.

    KQL ``dynamic`` values arrive as Python containers, which ``DataFrame.copy()`` would share
    with the cached frame. Only object columns are scanned (when ``attrs["kql_types"]`` knows the
    column, only a ``dynamic`` one), and only container cells are copied.
    """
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


def _flag_partial(tables: list[pd.DataFrame], partial: bool) -> list[pd.DataFrame]:
    """Set ``attrs["partial"]`` on every table and return them."""
    for df in tables:
        df.attrs["partial"] = partial
    return tables


def _nbytes(tables: _Tables) -> int:
    """The memory the tables use, including the strings they hold."""
    return sum(int(df.memory_usage(index=True, deep=True).sum()) for df in tables)


def _too_large(size: int) -> bool:
    """Whether a result of ``size`` bytes is too large to cache (logs it at INFO)."""
    if size <= MAX_ENTRY_BYTES:
        return False
    logger.info(
        "Result of %d MiB is over the %d MiB cache limit; it is returned but not cached",
        size >> 20,
        MAX_ENTRY_BYTES >> 20,
    )
    return True


def _result_lookup(key: tuple) -> _Tables | None:
    """The cached tables of a query, or None; marks the query as most recently used."""
    with _results_lock:
        entry = _results.get(key)
        if entry is None:
            return None
        _results.move_to_end(key)
        return entry[0]


def _result_store(key: tuple, tables: _Tables, size: int, generation: int) -> None:
    """Keep the tables of a query, dropping the least recently used past the count or byte limit.

    Nothing is kept if ``clear_cache()`` ran since ``generation`` was read.
    """
    with _results_lock:
        if generation != _generation:
            return
        _results[key] = (tables, size)
        _results.move_to_end(key)
        total = sum(entry[1] for entry in _results.values())
        while len(_results) > RESULT_CACHE_SIZE or total > MAX_STORE_BYTES:
            total -= _results.popitem(last=False)[1][1]


def _batch_lookup(run: BatchRun, window: tuple) -> _Tables | None:
    """The stored tables of a batch window, or None; marks the batch as most recently used.

    ``window`` is the signed-in account's key and the window's fetch arguments.
    """
    with _batch_lock:
        run.used.add(window)
        windows = _batch_results.get(run.key)
        if windows is None:
            return None
        _batch_results.move_to_end(run.key)
        entry = windows.get(window)
        return entry[0] if entry else None


def _batch_store(run: BatchRun, window: tuple, tables: _Tables, size: int, generation: int) -> None:
    """Keep the tables of a batch window within the count and byte limits.

    Past :data:`BATCH_CACHE_SIZE` the least recently used batch is dropped. Past
    :data:`MAX_STORE_BYTES` older batches go too, and if this batch alone is over the limit its
    newest window is not kept (earlier windows stay, so a re-run does not thrash). Nothing is kept
    if ``clear_cache()`` ran since ``generation`` was read.
    """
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
    """Call ``fetch(account, *args)``, serving and keeping the result in the cache.

    ``account`` is the signed-in account (see :func:`account_key`) read at the start of the call;
    the fetch runs as it (see :func:`_client`). A cache hit is logged.

    With ``batch`` the window is read from and kept in the store of that batch query instead of
    the result store: the windows of the :data:`BATCH_CACHE_SIZE` most recent batch queries are
    kept, however many there are, so a re-run after a failure or interrupt finds all the windows
    that succeeded. A result over :data:`MAX_ENTRY_BYTES` is not kept (and not copied).

    Every entry is keyed by ``account``. If it is unknown (None), or changes while the fetch
    runs, the cache is neither read nor written (and the ADX service's own results cache is not
    accepted either).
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


def _warn_retention(kql: str, timespan: Timespan | None) -> None:
    """Warn if ``timespan`` is longer than the Analytics retention of the tables ``kql`` reads.

    The client is the one for the account signed in when this call starts.
    """
    args = (resolve_workspace_id(), resolve_workspace_resource_id(), resolve_tenant_id())
    with _client(account_key(), _new_sentinel_client, args, note_reuse=True) as client:
        client.warn_retention(kql, timespan)


def _with_profile(tables: list[pd.DataFrame], started: float, profile: bool) -> list[pd.DataFrame]:
    """With ``profile``, set ``attrs["profile"]`` on the first table (adding one if none)."""
    if not profile:
        return tables
    tables = tables or [pd.DataFrame()]
    statistics = tables[0].attrs.pop(STATISTICS_ATTR, None)
    tables[0].attrs[PROFILE_ATTR] = profile_dict(statistics, time.perf_counter() - started)
    return tables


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

    The retention warning is issued here, before the result cache, so a cached repeat warns too.
    A batch passes ``check_retention=False`` and warns once for its whole range instead, and
    ``warn_partial=False`` to summarise partial windows itself. Every returned table has
    ``attrs["partial"]``. A partial result raises ``PartialResultError`` with ``raise_on_partial``;
    otherwise it is returned (an empty table stands in if none arrived) and not cached. A batch
    window passes ``batch`` (see :func:`_cached_call`). ``profile`` keeps the statistics in
    ``attrs`` and always runs fresh, like ``cache=False``.
    """
    cache = cache and not profile
    if check_retention:
        _warn_retention(kql, timespan)
    account = account_key()
    args = (
        resolve_workspace_id(),
        resolve_workspace_resource_id(),
        resolve_tenant_id(),
        kql,
        timespan,
        timeout,
        profile,
    )
    started = time.perf_counter()
    try:
        tables = _cached_call(_sentinel_tables, account, args, cache=cache, batch=batch)
        return _with_profile(_flag_partial(tables, False), started, profile)
    except _PartialResult as partial:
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


def _query_adx(
    kql: str,
    timeout: int,
    *,
    cache: bool = True,
    batch: BatchRun | None = None,
    profile: bool = False,
) -> list[pd.DataFrame]:
    """Run ``kql`` (a query or ``.show`` command) on ADX and return all result tables.

    A batch window passes ``batch`` (see :func:`_cached_call`). ``profile`` keeps the statistics
    in ``attrs`` and always runs fresh, like ``cache=False``.
    """
    cache = cache and not profile
    tenant_id = resolve_tenant_id()
    cluster_uri = resolve_cluster_uri()
    database = resolve_adx_database(cluster_uri)
    args = (cluster_uri, tenant_id, database, kql, timeout, profile)
    account = account_key()
    started = time.perf_counter()
    tables = _cached_call(_adx_tables, account, args, cache=cache, batch=batch)
    return _with_profile(_flag_partial(tables, False), started, profile)


def clear_cache() -> None:
    """Forget cached query results, and the cached clients, credentials and table plans.

    The next query fetches fresh data, creates new clients and credentials, and re-reads the
    Sentinel table plans. It also forgets which batch windows timed out (see ``min_interval`` of
    ``exec_batch_query``), so they are tried whole again. The old clients are closed.

    Switching account (``az login``, ``az account set``) needs no call: results, table plans and
    clients are kept per signed-in account, so a query fetches again as the new one. Call it to
    force fresh data.

    Example:
        >>> from security_notebook_tools import clear_cache
        >>> clear_cache()
    """
    global _cleared_at, _generation
    _cleared_at = time.monotonic()
    with _results_lock:
        _generation += 1
        results = len(_results)
        _results.clear()
    with _batch_lock:
        results += sum(len(windows) for windows in _batch_results.values())
        _batch_results.clear()
    _clear_clients()
    clear_credential_cache()
    clear_account_cache()
    clear_policy_cache()
    with _timed_out_lock:
        _timed_out.clear()
    logger.info(
        "clear_cache: dropped %d stored result(s), the clients, credentials, table plans and "
        "the memory of timed-out batch windows",
        results,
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
    """Validate the arguments, run the query and return its first table and all tables."""
    _check_kql(kql)
    _check_timeout(timeout)
    _check_bool("cache", cache)
    _check_bool("raise_on_partial", raise_on_partial)
    _check_bool("debug", debug)
    _check_bool("profile", profile)
    if target == "sentinel":
        validate_timespan(timespan)
        tables = _query_sentinel(
            kql,
            resolve_timespan(kql, timespan),
            timeout,
            cache=cache,
            raise_on_partial=raise_on_partial,
            profile=profile,
        )
    elif target == "adx":
        if timespan is not None:
            raise ConfigurationError(
                "timespan only applies to Sentinel; filter on time in the KQL for ADX."
            )
        tables = _query_adx(kql, timeout, cache=cache, profile=profile)
    else:
        raise ConfigurationError(f"Unknown target {target!r}; use 'sentinel' or 'adx'.")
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
) -> pd.DataFrame:
    """Run KQL against Microsoft Sentinel (default) or Azure Data Explorer (ADX).

    Authentication uses the Azure CLI, so run ``az login`` first. Connection details come from
    environment variables, read on every call:

    * Sentinel: ``SENTINEL_WORKSPACE_ID``, ``SENTINEL_SUBSCRIPTION_ID``,
      ``SENTINEL_RESOURCE_GROUP`` and ``SENTINEL_WORKSPACE_NAME`` (the last three locate the
      workspace in Azure for the cost guard below).
    * ADX: ``ADX_CLUSTER_URI`` and ``ADX_DATABASE``. To use ADX features on a Sentinel workspace
      (such as ``render anomalychart``, which Log Analytics does not offer), set
      ``ADX_CLUSTER_URI`` to the workspace URL, ``https://adx.monitor.azure.com/subscriptions/
      <GUID>/resourcegroups/<group>/providers/microsoft.operationalinsights/workspaces/<name>``
      (or the same path on ``https://ade.loganalytics.io``). ``ADX_DATABASE`` is then not needed
      and, if set, must name that workspace. These queries pass the cost guard below and need its
      ARM permissions; the ``SENTINEL_*`` variables are not used.
    * Both: ``AZURE_TENANT_ID`` (optional; defaults to the Azure CLI's current tenant).

    Cost guard (Sentinel, and ADX on a workspace URL): Basic, Auxiliary and Sentinel data lake
    tables bill per GB scanned, so a query may only read tables on the Log Analytics Analytics
    plan (this includes Defender XDR tables streamed into the workspace). Before each query the
    table plans and saved functions of the workspace are read from Azure Resource Manager (cached
    for 5 minutes; needs ``tables/read`` and ``savedSearches/read``, e.g. Log Analytics Reader) and
    the KQL is checked client-side; a query that fails the check is never sent. It rejects tables
    that are not Analytics (names are case-sensitive), unknown names, functions that are not
    built-in or defined in the query (saved functions, parsers, ``_GetWatchlist()``), unknown
    tabular operators, ``search``, ``find``, ``table()``, ``workspace()``, ``cluster()``,
    ``external_table()``, ``externaldata``, data-reading ``evaluate`` plugins, and KQL it cannot
    analyse with certainty. ISO ``datetime(...)``, ``guid(...)``, ``h"..."`` strings and
    one-string brackets in ``dynamic(["x"])``, a ``datatable`` row or an index (``Props['key']``)
    are read as literals; a lone name in parentheses in a scalar expression (``(Bytes) / 2``),
    a column passed to a scalar parameter of a ``let`` function and a ``let f = view (x:int)
    { ... }`` are accepted, while ``x in (SomeColumn)`` and an escaped name ``['x']`` where a
    table can stand are still checked as tables. Only ``arg("")`` of Azure Resource Graph is
    allowed. If the table plans cannot be read, the query is not sent (it fails closed). The check
    is a conservative text analysis, a guard and not a guarantee: use an identity limited to
    Analytics tables for a server-enforced limit. The full rules are in docs/cost-guard.md.

    Time range (Sentinel only) works like the Log Analytics portal's time picker:

    * The KQL has its own time filter and no ``timespan`` is given: no API time range is sent
      ("set in query").
    * The KQL has no time filter and no ``timespan`` is given: the last 1 day is used.
    * ``timespan`` is given and the KQL has no time filter: ``timespan`` is used.
    * ``timespan`` is given and the KQL also has a time filter: both apply (so the narrower
      range wins) and a warning is logged.

    A query counts as having a time filter when a ``where`` or ``filter`` clause references
    ``TimeGenerated`` or ``Timestamp``, a time function (``ago()``, ``now()``, ``datetime()``,
    ``todatetime()``, ``startofday()`` and the other ``startof*``/``endof*`` functions), or a
    ``let`` variable assigned from one of those. Comments and string literals are ignored.
    This is a heuristic: a filter it cannot see, such as one inside a stored function or saved
    query, is not detected, so the 1-day default is applied on top of it. Pass ``timespan``
    explicitly in that case. The filter may be anywhere, even in one ``let`` statement or a
    ``join`` subquery: it counts for the whole query, so the other tables it reads are not
    bounded by the 1-day default. Filter every table the query reads, or pass ``timespan``.

    Caching: results are kept in memory for up to 32 distinct queries (the least recently used
    is dropped) and 512 MiB in total, keyed by target, connection settings, exact KQL text,
    resolved time range and timeout. A result over 128 MiB (measured in memory, strings included)
    is returned but not cached, and the call is logged at INFO. A relative time range (a
    ``timedelta``, including the default 1 day) is not re-evaluated on a hit, so the data is from
    when the query first ran. Failures and partial results are not cached, and a copy is returned
    each time. On a hit no query is sent, so the cost guard check is not re-run and nothing is
    billed (on Sentinel the retention warning is still checked, which re-reads the table plans
    once they are 5 minutes old). The key includes a hash of the signed-in Azure CLI account (the
    user and tenant of the default subscription in ``azureProfile.json``), so after ``az login``
    or ``az account set`` as another account the next call fetches again. If that account cannot
    be determined, nothing is cached (logged once at INFO). Use ``cache=False`` or
    ``clear_cache()`` for fresh data.
    The windows of ``exec_batch_query`` are cached apart from these (see there).

    An ADX query may return up to 10,000,000 rows and 2 GB (the service default is 500,000
    rows and 64 MB), and with ``cache=True`` the service may answer from its own query results
    cache: at most 5 minutes old, never from before the last ``clear_cache()``. Sentinel results
    are limited by the service to 500,000 rows and 64 MB.

    Args:
        kql: The KQL query, a non-blank string. With ``target="adx"``, text starting with ``.``
            (after leading whitespace) is run as a management command, but only ``.show``
            commands (such as ``.show tables``, case-insensitive) are allowed; any other command
            raises ``ConfigurationError`` without contacting the service. Every ADX request is sent
            read-only (``request_readonly``), so the server also refuses writes. ADX text
            using ``cluster()``, ``external_table()``, ``externaldata`` or a data-reading
            ``evaluate`` plugin is rejected too, and the cluster URI may not be the Sentinel
            data lake or the Log Analytics proxy, other than the URL of one workspace. With
            ``target="sentinel"`` or a workspace URL the query must pass the cost guard above; on
            a workspace URL a ``.show`` command may only be plain words (no pipe).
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
        raise_on_partial: Sentinel only. If true, a partial result (the service returned some
            data and an error) raises ``PartialResultError`` instead of being returned with a
            warning. Default false. Has no effect with ``target="adx"``.
        debug: If true, also print this call's log records, at DEBUG and above, to the
            notebook cell's output while it runs, including the calls it makes (clients,
            credentials, table policy, the query itself). Default false. The lines are printed
            unredacted (debug output is not written to the file; be careful when sharing a
            notebook saved with debug output). See
            the logging section of the README.
        profile: If true, also show the query's performance statistics (everything the service
            returns: CPU, memory, cache, data scanned, execution time ...) as a table in the
            notebook cell's output; the returned DataFrame is unchanged. The query always runs
            fresh, as with ``cache=False``, and on Sentinel it also bypasses the Log Analytics
            response cache (``Cache-Control: no-cache``). Default false.

    Returns:
        The first result table as a DataFrame, or an empty DataFrame if the query returned no
        tables. Sentinel datetime columns are UTC-aware. ``df.attrs["kql_types"]`` maps each
        column to its KQL type (``"long"``, ``"dynamic"`` ...), which ``display_dataframe`` uses.
        If the query ends in ``| render <charttype> [with (...)]``, ``df.attrs["visualization"]``
        is a dict of the render spec (and absent otherwise) for ``render_dataframe``: the key
        ``"visualization"`` is the lower-case chart type and, when the render sets them,
        ``"title"``, ``"xtitle"``, ``"ytitle"``, ``"xcolumn"``, ``"kind"``, ``"legend"``,
        ``"xaxis"``, ``"yaxis"``, ``"ysplit"`` (strings), ``"ycolumns"``, ``"series"``,
        ``"anomalycolumns"`` (lists of column names), ``"ymin"``, ``"ymax"``, ``"xmin"``,
        ``"xmax"`` and ``"accumulate"`` (only when true). It is a copy, also from the cache. It is
        set on the table it applies to (the first one on Sentinel), also for a partial result.
        ``df.attrs["partial"]`` is always a bool: True if Sentinel returned only a partial result
        (a warning is emitted and the data received is returned, so the frame may be incomplete),
        False otherwise, including on ADX. A partial result is never cached. Nested ``dynamic``
        values (dicts and lists) are copies: changing them does not alter the cached result. On
        Sentinel, a ``UserWarning`` is also emitted (on cached repeats too) when the time range
        starts before the Analytics retention of a table the query reads: the older rows are in
        long-term retention, which these queries cannot read. Nothing is skipped.

    Raises:
        ConfigurationError: ``kql`` or ``append`` is not a string or is blank (``append`` may
            also be None), ``timeout`` is not a positive
            integer or is above the largest allowed (about 292 years, 49 days on Windows),
            ``cache``, ``raise_on_partial``, ``debug`` or ``profile`` is not a bool, ``target`` is
            unknown, ``timespan`` is not one of the accepted forms (a positive ``timedelta``, or a
            ``(start, end)`` / ``(start, timedelta)`` tuple of datetimes with a positive length),
            ``timespan`` is combined with ``target="adx"``, a required environment variable is
            unset or invalid (workspace ID not a GUID, workspace resource ID not an
            ``/subscriptions/.../workspaces/<name>`` ID, tenant not a GUID or domain name,
            cluster URI not a plain ``https://host`` URI on a Kusto cluster domain or the URL
            of one workspace, blank database, ``ADX_DATABASE`` not the workspace in that URL),
            the workspace ID and resource ID name different workspaces, an ADX management
            command is not ``.show``, ADX KQL uses ``cluster()``, ``external_table()``,
            ``externaldata`` or a data-reading plugin, or the cost guard rejects the query. It
            is also a ``ValueError``.
        QueryError: The service rejected or failed the query (bad KQL, authorisation, ...), or
            the workspace's table plans could not be verified (the query was then not sent).
            The message adds a hint for common HTTP statuses (401, 403, 504, ...). Subclasses
            mark failures that may succeed if retried: ``QueryThrottledError`` (HTTP 429) and
            ``QueryConnectionError`` (the connection failed before a response arrived: reset,
            refused, timed out, DNS), both under ``QueryTransientError`` (also raised for HTTP
            502/503). None of them is exported. An error nobody anticipated is logged at ERROR
            with its traceback (to the ``security_notebook_tools`` logger) and raised as a
            ``QueryError`` that chains the original.
        PartialResultError: Only with ``raise_on_partial=True``, on Sentinel: the result was
            partial. A ``QueryError``; ``partial_error`` holds the service error and
            ``partial_data`` the list of DataFrames received so far (each with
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
        kql=fingerprint(kql),
        append=fingerprint(append),
    ) as call:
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
        call.update(tables=len(tables), rows=len(df), columns=len(df.columns))
        return df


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

    Returns:
        The DataFrame ``exec_query`` returns for the file's text (and ``append``).

    Raises:
        ConfigurationError: ``path`` is not a ``str`` or ``os.PathLike``, does not end in
            ``.kql``, cannot be read (missing, not a regular file such as a directory or
            pipe, a path with a null byte, no permission) or is not valid UTF-8, or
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
        if not isinstance(path, (str, os.PathLike)):
            raise ConfigurationError(
                f"path must be a str or os.PathLike, got {type(path).__name__}."
            )
        file = Path(path)
        if file.suffix.lower() != ".kql":
            raise ConfigurationError(f"path must be a .kql file, got {file.name!r}.")
        if file.exists() and not file.is_file():
            raise ConfigurationError(f"Could not read {file.name!r}: not a regular file.")
        logger.debug("Reading KQL from %s", file)
        try:
            kql = file.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ConfigurationError(f"{file.name!r} is not valid UTF-8.") from exc
        except OSError as exc:
            raise ConfigurationError(
                f"Could not read {file.name!r}: {exc.strerror or type(exc).__name__}."
            ) from exc
        except ValueError as exc:
            raise ConfigurationError(f"Could not read {file.name!r}: invalid path.") from exc
        return exec_query(
            kql,
            timespan,
            append=append,
            target=target,
            timeout=timeout,
            cache=cache,
            raise_on_partial=raise_on_partial,
            debug=debug,
            profile=profile,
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

    Use it to measure a query reliably: pass the list to ``compare_performance``, which takes the
    median of the runs and shows their spread. The runs go one after another, never in parallel.
    Each run is profiled like ``exec_query(..., profile=True)``: it skips the local result cache,
    on ADX the service's results cache, and on Sentinel the Log Analytics response cache, so every
    run executes on the service. The service's own data caches still warm up, so ``warmup``
    unmeasured runs go first and are discarded: they fill those caches so cold-cache runs do not
    skew the measurements. No profile table is shown per run. The arguments, cost guard and time
    range rules are those of ``exec_query``.

    Warm-up runs count against the service and, for Sentinel, its query limits like any run;
    ``runs`` and ``warmup`` are each capped at 100.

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
            blocked for several minutes (``QueryCostError``).
        debug: If true, also print this call's log records, at DEBUG and above, to the
            notebook cell's output while it runs. Default false. The lines are printed unredacted
            (debug output is not written to the file; be careful when sharing a notebook saved
            with debug output). See the logging section of the README.

    Returns:
        A list of ``runs`` independent DataFrames, in run order. Each has the attributes of
        ``exec_query(..., profile=True)`` plus ``df.attrs["run"]``, the 1-based run number. If a
        run, warm-up included, fails, its error is raised and no list is returned.

    Raises:
        ConfigurationError: ``runs`` is not an ``int`` from 1 to 100, ``warmup`` is not an
            ``int`` from 0 to 100, or any error
            ``exec_query`` raises for the other arguments. It is also a ``ValueError``.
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
    replace: str | list[str], values: str | list[str] | list[list[str]]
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
    if len(lengths) != 1 or 0 in lengths:
        raise ConfigurationError(
            "Every entry of values must hold the same, non-zero number of strings (one per run)."
        )
    return [dict(zip(replace, run, strict=True)) for run in zip(*columns, strict=True)]


def _substitute(kql: str, mapping: dict[str, str]) -> str:
    """Replace every placeholder in ``kql`` in one pass, longest first (``A`` never hits ``AB``)."""
    pattern = re.compile("|".join(map(re.escape, sorted(mapping, key=len, reverse=True))))
    return pattern.sub(lambda match: mapping[match.group()], kql)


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
    debug: bool = False,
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
        debug: As for ``exec_query``.

    Returns:
        A list of DataFrames, one per run in the order of the values, each as ``exec_query``
        returns it. If a run fails, its error is raised and no list is returned.

    Raises:
        ConfigurationError: ``replace`` or ``values`` does not have the shape above, a
            placeholder is not in the KQL, or ``exec_query`` raises it for a run. It is also a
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
        runs = _replacement_runs(replace, values)
        if any(placeholder not in kql for placeholder in runs[0]):
            raise ConfigurationError("Every string in replace must appear in the KQL.")
        frames = [
            exec_query(
                _substitute(kql, mapping),
                timespan,
                target=target,
                timeout=timeout,
                cache=cache,
                raise_on_partial=raise_on_partial,
                debug=debug,
            )
            for mapping in runs
        ]
        call.update(runs=len(frames))
        return frames
