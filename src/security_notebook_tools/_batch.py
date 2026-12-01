"""The public ``exec_batch_query`` entry point: one query per consecutive time window."""

from __future__ import annotations

import copy
import logging
import math
import random
import sys
import threading
import time
import warnings
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import partial
from typing import Any

import pandas as pd

from ._agg import _DEFAULT_AGG, _aggregate, _check_agg_args, _check_columns, agg_name
from ._error_display import mark_unhandled
from ._errors import _chain, describe_network_error, log_unexpected, public_call
from ._exceptions import (
    ConfigurationError,
    PartialResultError,
    QueryConnectionError,
    QueryError,
    QueryThrottledError,
    QueryTimeoutError,
    QueryTransientError,
    SecurityNotebookToolsError,
)
from ._format import KQL_TYPES_ATTR
from ._kql import BATCH_PREFIX_RE, Token, tokenize
from ._log import (
    dependency_call,
    describe_exception,
    fingerprint,
    in_current_context,
    mark_failure_logged,
    redact_exception_text,
)
from ._profile import (
    PROFILE_ATTR,
    _in_ipython,
    total_profile,
)
from ._profile_render import show_batch_profile
from ._query import (
    DEFAULT_TIMEOUT,
    BatchRun,
    Target,
    _append_kql,
    _check_bool,
    _check_kql,
    _check_timeout,
    _query_adx,
    _query_sentinel,
    _warn_retention,
    remember_timed_out,
    timed_out_before,
    window_key,
)
from ._render import VISUALIZATION_ATTR
from ._tablepolicy import batch_check
from ._timerange import validate_window_args

logger = logging.getLogger("security_notebook_tools.batch")

PARTIAL_ATTR = "partial"
PARTIAL_WINDOWS_ATTR = "partial_windows"
_BATCH_VARS = ("BatchStart", "BatchEnd")
_EXPECTED = "filter with `TimeGenerated >= BatchStart and TimeGenerated < BatchEnd`"
_COMPARISONS = frozenset({"<", ">", "<=", ">=", "==", "!=", "<>", "=~", "!~"})
_OP_CHARS = frozenset("<>=!~")
_ARITHMETIC = frozenset("+-*/%")

# Log Analytics runs 5 queries per user at once and queues the rest on the server, where the
# wait counts against the timeout; more workers than that gain nothing. ADX shares its limit
# with everyone using the cluster.
MAX_WORKERS = 5
# Most windows one batch may be cut into: a tiny ``interval`` over a long range is a mistake.
MAX_WINDOWS = 10_000
# A window that fails transiently (throttled, connection dropped) is retried this many times,
# waiting a random time (full jitter) between 0 and
# min(_BACKOFF_CAP, _BACKOFF_BASE * 2 ** retries_so_far) seconds.
_MAX_RETRIES = 4
_BACKOFF_BASE = 2.0
_BACKOFF_CAP = 30.0
# When the service says how long to wait (a ``Retry-After`` header), wait that long instead, at
# most _RETRY_AFTER_CAP seconds, plus a random 0 to _RETRY_AFTER_JITTER seconds so that the
# workers do not all resume together.
_RETRY_AFTER_CAP = 300.0
_RETRY_AFTER_JITTER = 5.0
# One top-level window, split tree included, may run for at most this many times ``timeout``
# (wall clock) before it stops splitting and fails with its timeout.
SPLIT_DEADLINE_FACTOR = 4
# A connection that was reset or timed out after the attempt ran for at least this fraction of
# ``timeout`` was cut off for being too slow (a proxy or the gateway giving up on a long query),
# not dropped by a network blip: it is treated as a timeout and not retried.
_LATE_RESET_FRACTION = 0.5
_clock = time.monotonic  # tests replace it
# A window ending later than this long before now may miss rows still being ingested, so it is
# not cached.
_INGESTION_LAG = timedelta(minutes=30)


class _Stopped(Exception):
    """A worker gave up waiting to retry because the batch is already failing."""


class _WindowTimeout(QueryTimeoutError):
    """A window's query timed out (the service said so, or the connection was cut off late).

    ``elapsed`` is how long the last attempt ran, in seconds; ``detail`` says in a few words what
    happened (without advice), for the message of a window that cannot be split further.
    """

    def __init__(self, message: str, elapsed: float, detail: str = "") -> None:
        """Store how long the attempt ran, and what happened, alongside the message."""
        super().__init__(message)
        self.elapsed = elapsed
        self.detail = detail or f"the query timed out after {elapsed:.0f} s"


def _utc(value: datetime) -> datetime:
    """Return ``value`` in UTC; a naive datetime is taken to be UTC already."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _literal(value: datetime) -> str:
    """Format a UTC datetime as a KQL ``datetime("...")`` literal.

    The quoted form is the one the cost guard's batch prefix (``_kql.BATCH_PREFIX_RE``) pins.
    """
    return f'datetime("{value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}")'


def _prefix(bounds: tuple[datetime, datetime]) -> str:
    """The ``let`` statements that define ``BatchStart`` and ``BatchEnd`` for a window."""
    return f"let BatchStart = {_literal(bounds[0])}; let BatchEnd = {_literal(bounds[1])};\n"


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _windows(
    start: datetime, end: datetime, interval: timedelta, *, aligned: bool = False
) -> list[tuple[datetime, datetime]]:
    """Split ``[start, end)`` into consecutive windows of ``interval``; the last is clipped.

    With ``aligned`` the boundaries are multiples of ``interval`` from the Unix epoch (UTC)
    instead of ``start``, so the first window is clipped too and the windows in between are the
    same whenever the period ends.
    """
    windows = []
    cursor = start
    try:
        cut = (
            _EPOCH + ((start - _EPOCH) // interval + 1) * interval if aligned else start + interval
        )
    except OverflowError:  # an interval beyond the datetime range: one window
        cut = end
    while cursor < end:
        windows.append((cursor, min(cut, end)))
        cursor = cut
        try:
            cut += interval
        except OverflowError:
            cut = end
    return windows


def _exact_longs(frames: list[pd.DataFrame], types: dict[str, str]) -> list[pd.DataFrame]:
    """Cast an all-null float ``long`` column to ``Int64`` where another frame holds integers.

    Otherwise the concatenation turns the whole column to float64 and rounds values above 2**53.
    The frames are copied before they are changed.
    """
    for name, kql_type in types.items():
        if kql_type != "long":
            continue
        dtypes = [df[name].dtype for df in frames if name in df.columns]
        if not any(dtype.kind in "iu" for dtype in dtypes):
            continue
        frames = [
            df.assign(**{name: df[name].astype("Int64")})
            if name in df.columns and df[name].dtype.kind == "f" and df[name].isna().all()
            else df
            for df in frames
        ]
    return frames


def _merge(results: list[pd.DataFrame]) -> pd.DataFrame:
    """Concatenate the non-empty window results and combine their ``kql_types``."""
    types: dict[str, str] = {}
    for df in results:
        for name, kql_type in df.attrs.get(KQL_TYPES_ATTR, {}).items():
            types.setdefault(name, kql_type)
    # Only a batch's per-window list is combined; exec_query's flat dict profile is dropped.
    profiles = [
        entry
        for df in results
        if isinstance(profile := df.attrs.get(PROFILE_ATTR), list)
        for entry in profile
    ]
    non_empty = [df for df in results if not df.empty]
    with dependency_call(logger, "pandas merge", windows=len(results)) as call:
        if non_empty:
            merged = pd.concat(_exact_longs(non_empty, types), ignore_index=True)
        elif results:
            merged = results[0].copy()  # no rows; a copy keeps the caller's attrs untouched
        else:
            merged = pd.DataFrame()
        call["rows"] = len(merged)
    types = {name: kql_type for name, kql_type in types.items() if name in merged.columns}
    if types:
        merged.attrs[KQL_TYPES_ATTR] = types
    merged.attrs.pop(PROFILE_ATTR, None)  # concat or the copy may carry an input's profile
    if profiles:
        merged.attrs[PROFILE_ATTR] = sorted(profiles, key=lambda entry: entry["window_start"])
    # A frame from exec_query has "partial" only; one from a batch window has both keys.
    merged.attrs[PARTIAL_ATTR] = any(df.attrs.get(PARTIAL_ATTR) for df in results)
    # Keep the render spec only if every window that returned a table has the same one.
    specs = [
        df.attrs.get(VISUALIZATION_ATTR)
        for df in results
        if len(df.columns) or VISUALIZATION_ATTR in df.attrs
    ]
    merged.attrs.pop(VISUALIZATION_ATTR, None)
    if specs and specs[0] is not None and all(spec == specs[0] for spec in specs):
        merged.attrs[VISUALIZATION_ATTR] = copy.deepcopy(specs[0])
    else:
        logger.debug("Windows disagree on the render spec or have none; not set on the result")
    if any(PARTIAL_WINDOWS_ATTR in df.attrs for df in results):
        merged.attrs[PARTIAL_WINDOWS_ATTR] = [
            w for df in results for w in df.attrs.get(PARTIAL_WINDOWS_ATTR, [])
        ]
    else:
        merged.attrs.pop(PARTIAL_WINDOWS_ATTR, None)
    return merged


def _set_partial(df: pd.DataFrame, windows: list[tuple[datetime, datetime]]) -> None:
    """Record on ``df`` which windows were partial (``partial`` is True if there are any)."""
    df.attrs[PARTIAL_ATTR] = bool(windows)
    df.attrs[PARTIAL_WINDOWS_ATTR] = list(windows)


def _span(start: datetime, end: datetime) -> str:
    """``start`` to ``end`` in UTC, with seconds only if either has them and one date if shared."""
    fmt = "%Y-%m-%d %H:%M:%S" if start.second or end.second else "%Y-%m-%d %H:%M"
    end_fmt = fmt.removeprefix("%Y-%m-%d ") if start.date() == end.date() else fmt
    return f"{start:{fmt}} to {end:{end_fmt}} UTC"


def _warn_partial(windows: list[tuple[datetime, datetime]], total: int) -> None:
    """Say once that ``windows`` returned partial results, so no repeat is hidden by dedupe.

    In IPython the notice is written to the cell's stderr, without the file, line and source
    echo of a warning; elsewhere it is a ``UserWarning``.
    """
    lines = [
        f"Partial results: {len(windows)} of {total} windows returned incomplete data,",
        "so rows and any totals are undercounted.",
        *(f"  {_span(a, b)}" for a, b in windows[:5]),
    ]
    if len(windows) > 5:
        lines.append(f"  ... and {len(windows) - 5} more")
    lines.append(
        'Windows: df.attrs["partial_windows"]. Pass raise_on_partial=True to fail instead.'
    )
    message = "\n".join(lines)
    if _in_ipython():
        sys.stderr.write(message + "\n")
    else:
        warnings.warn(message, stacklevel=3)


class _Concurrency:
    """How many windows may run at once; a throttled window halves it (down to 1) for good."""

    def __init__(self, limit: int) -> None:
        """Start at ``limit`` windows at once."""
        self.limit = limit
        self._lock = threading.Lock()

    def throttled(self) -> None:
        """Halve the limit, rounded down to at least 1, and log the change."""
        with self._lock:
            before = self.limit
            self.limit = max(1, before // 2)
            after = self.limit
        if after != before:
            logger.info("Throttled: running at most %d windows at once, was %d", after, before)


def _wait_seconds(value: object) -> float | None:
    """Seconds from a ``Retry-After`` value (a number or an HTTP date), or None if unreadable."""
    try:
        seconds = float(str(value))
    except ValueError:
        try:
            seconds = (_utc(parsedate_to_datetime(str(value))) - datetime.now(UTC)).total_seconds()
        except TypeError, ValueError:
            return None
    return max(seconds, 0.0) if math.isfinite(seconds) else None


def _retry_after(exc: BaseException) -> float | None:
    """The seconds the service asked to wait, from a ``Retry-After`` header, or None.

    The package error is mapped from an SDK error that is chained to it: azure-core's
    ``HttpResponseError`` (Sentinel) has ``.response``, Kusto's ``KustoServiceError`` (ADX) has
    ``.http_response``; both hold the response headers.
    """
    for error in _chain(exc):
        for attribute in ("response", "http_response"):
            headers = getattr(getattr(error, attribute, None), "headers", None)
            if isinstance(headers, Mapping):
                for name, value in headers.items():
                    if str(name).lower() == "retry-after":
                        return _wait_seconds(value)
    return None


def _retry_delay(exc: BaseException, retries: int) -> float:
    """Seconds to wait before retry number ``retries + 1``: the service's ask, else full jitter."""
    asked = _retry_after(exc)
    if asked is None:
        return random.uniform(0, min(_BACKOFF_CAP, _BACKOFF_BASE * 2**retries))
    return min(asked, _RETRY_AFTER_CAP) + random.uniform(0, _RETRY_AFTER_JITTER)


def _sleep(delay: float, stop: threading.Event) -> bool:
    """Wait ``delay`` seconds; return True if ``stop`` was set meanwhile (tests patch this)."""
    return stop.wait(delay)


def _reason(exc: QueryError) -> str:
    """A short cause for a retry warning: the network cause if known, else the redacted message."""
    cause = exc.__cause__
    if cause is not None:
        text = describe_network_error(cause)
        if text.startswith("[Errno"):
            return text.split(":", 1)[0].split(" ", 2)[-1]
    return redact_exception_text(str(exc).split("\n")[0], 120)


def _attempt_window(
    label: str,
    bounds: tuple[datetime, datetime],
    kql: str,
    target: Target,
    timeout: int,
    cache: bool,
    stop: threading.Event,
    raise_on_partial: bool = False,
    run: BatchRun | None = None,
    profile: bool = False,
    limiter: _Concurrency | None = None,
) -> pd.DataFrame:
    """Run one window, retrying transient failures; wrap a failure with the window's name.

    Args:
        label: The window's name in messages: ``"3/18"``, or ``"3/18.2"`` for the second half
            of window 3 after a split.
        bounds: The window, half-open.
        kql: The user's KQL, without the ``let`` prefix.
        target: ``"sentinel"`` or ``"adx"``.
        timeout: Server-side timeout in seconds.
        cache: Whether the result cache may serve and keep the window.
        stop: Set when the batch is failing; ends the wait before a retry.
        raise_on_partial: Fail the window with ``PartialResultError`` (not retried) if Sentinel
            returns only a partial result; otherwise the partial window is returned, recorded in
            ``attrs["partial_windows"]``.
        run: The batch run; with ``cache`` the window is served from and kept in its store
            rather than the result cache of ``exec_query``.
        profile: Keep the window's statistics in ``attrs["profile"]``, as a one-entry list with
            the window bounds.
        limiter: Told when the window is throttled, so the batch runs fewer windows at once.

    Raises:
        PartialResultError: ``raise_on_partial`` and the window's result was partial.
        _WindowTimeout: The query timed out (HTTP 504/408, the client deadline), or the
            connection was reset or timed out after the attempt ran for at least
            ``_LATE_RESET_FRACTION`` of ``timeout``. A ``QueryTimeoutError``; not retried.
        QueryError: The window failed, or still failed transiently after ``_MAX_RETRIES``
            retries (the message then says it was retried).
        _Stopped: ``stop`` was set while waiting to retry.
    """
    w_start, w_end = bounds
    name = f"Batch window {label} ({w_start} to {w_end})"
    prefix = _prefix(bounds)
    batch = run if cache else None
    retries = 0
    while True:
        attempt_start = _clock()
        try:
            if target == "sentinel":
                tables = _query_sentinel(
                    prefix + kql,
                    bounds,
                    timeout,
                    cache=cache,
                    check_retention=False,
                    raise_on_partial=raise_on_partial,
                    warn_partial=False,
                    batch=batch,
                    profile=profile,
                )
            else:
                tables = _query_adx(
                    prefix + kql, timeout, cache=cache, batch=batch, profile=profile
                )
            break
        except SecurityNotebookToolsError as exc:
            elapsed = _clock() - attempt_start
            if not isinstance(exc, QueryError):
                raise  # e.g. ConfigurationError from the cost guard: unchanged
            if isinstance(exc, QueryConnectionError) and elapsed >= timeout * _LATE_RESET_FRACTION:
                logger.warning(
                    "Batch %s was cut off after %.0f s (timeout %d s), a timeout rather than a "
                    "network blip, so it is not retried: %s",
                    label,
                    elapsed,
                    timeout,
                    describe_exception(exc),
                )
                raise _WindowTimeout(
                    f"{name} ran {elapsed:.0f} s before the connection was reset or timed out "
                    f"(timeout={timeout} s): the query was cut off for being too slow, not "
                    "dropped by the network, so it is not retried. Use a smaller `interval`, set "
                    f"`min_interval` to split such windows, or raise `timeout`: {exc}",
                    elapsed,
                    f"the connection was reset or timed out after {elapsed:.0f} s",
                ) from exc
            if isinstance(exc, QueryTimeoutError):
                logger.warning(
                    "Batch %s timed out after %.0f s and is not retried: %s",
                    label,
                    elapsed,
                    describe_exception(exc),
                )
                raise _WindowTimeout(f"{name} failed: {exc}", elapsed) from exc
            if isinstance(exc, PartialResultError):
                logger.warning("Batch %s returned a partial result and is not retried", label)
                raise PartialResultError(
                    f"{name} failed: {exc}",
                    exc.partial_error,
                    exc.partial_data,
                    visualization=exc.visualization,
                ) from exc
            if not isinstance(exc, QueryTransientError):
                logger.warning(
                    "Batch %s failed and is not retried: %s", label, describe_exception(exc)
                )
                raise QueryError(f"{name} failed: {exc}") from exc
            if retries >= _MAX_RETRIES:
                logger.warning(
                    "Batch %s still failing after %d retries, giving up: %s",
                    label,
                    retries,
                    describe_exception(exc),
                )
                raise QueryError(f"{name} failed after {retries} retries: {exc}") from exc
            delay = _retry_delay(exc, retries)
            retries += 1
            if isinstance(exc, QueryThrottledError):
                why = "throttled"
                if limiter is not None:
                    limiter.throttled()
            else:
                why = f"failed with a transient error ({_reason(exc)})"
            logger.warning(
                "Batch %s %s; retrying in %.1f s (attempt %d/%d)",
                label,
                why,
                delay,
                retries,
                _MAX_RETRIES,
            )
            if _sleep(delay, stop):
                logger.warning(
                    "Batch %s is not retried: another window failed and the batch is stopping",
                    label,
                )
                raise _Stopped from exc
        except Exception as exc:
            log_unexpected(logger, name, exc)
            failure = QueryError(
                f"{name} failed with an unexpected {type(exc).__name__}: {exc}. It is not retried."
            )
            mark_failure_logged(failure)
            mark_unhandled(failure)
            raise failure from exc
    df = tables[0] if tables else pd.DataFrame()
    if profile:
        df.attrs[PROFILE_ATTR] = [
            {"window_start": w_start, "window_end": w_end, **df.attrs.get(PROFILE_ATTR, {})}
        ]
    is_partial = bool(df.attrs.get(PARTIAL_ATTR))
    _set_partial(df, [bounds] if is_partial else [])
    if is_partial:
        logger.warning("Batch %s: partial result for %s to %s", label, w_start, w_end)
    logger.info("Batch %s: %s → %s, rows=%d", label, w_start, w_end, len(df))
    return df


def _run_or_split(
    label: str,
    bounds: tuple[datetime, datetime],
    kql: str,
    target: Target,
    timeout: int,
    cache: bool,
    stop: threading.Event,
    min_interval: timedelta | None,
    raise_on_partial: bool = False,
    run: BatchRun | None = None,
    profile: bool = False,
    limiter: _Concurrency | None = None,
    deadline: float | None = None,
) -> pd.DataFrame:
    """Run a window; if it times out and ``min_interval`` is set, run its two halves instead.

    The halves ``[start, middle)`` and ``[middle, end)`` run one after another, oldest first,
    each as a window of its own (own ``BatchStart``/``BatchEnd`` and API time range, own
    retries), and are split again the same way, until a half would be shorter than
    ``min_interval``. Their frames are merged like the windows of a batch. The whole tree of one
    top-level window may run for ``SPLIT_DEADLINE_FACTOR * timeout`` seconds (``deadline``, a
    ``_clock`` time, is set by the top-level call); a window that times out after that is not
    split but fails like one below ``min_interval``.

    With a ``run`` (the batch's ``cache`` is on), a window that times out is remembered (see
    ``remember_timed_out`` in :mod:`._query`; ``clear_cache()`` forgets it), whether or not its
    own result may be cached, and a later run with ``min_interval`` splits it at once instead of
    waiting for another timeout; the halves come from the result cache.

    Raises:
        QueryTimeoutError: The window timed out and cannot be split further (or splitting is
            off: ``min_interval`` is None, or the split deadline has passed).
        QueryError: A window failed for another reason.
        _Stopped: ``stop`` was set before a half started or while waiting to retry.
    """
    w_start, w_end = bounds
    if deadline is None:
        deadline = _clock() + SPLIT_DEADLINE_FACTOR * timeout
    key = window_key(target, _prefix(bounds) + kql, bounds, timeout) if run is not None else None
    earlier = timed_out_before(key) if key is not None and min_interval is not None else None
    if earlier is not None:
        logger.info(
            "Batch %s timed out after %.0f s in an earlier run; splitting it without trying it "
            "whole (clear_cache() or cache=False tries it whole again)",
            label,
            earlier,
        )
        timed_out = _WindowTimeout(
            f"Batch window {label} ({w_start} to {w_end}) timed out in an earlier run",
            earlier,
            f"it timed out after {earlier:.0f} s in an earlier run; clear_cache() or cache=False "
            "tries it whole again",
        )
    else:
        try:
            return _attempt_window(
                label,
                bounds,
                kql,
                target,
                timeout,
                cache,
                stop,
                raise_on_partial,
                run,
                profile,
                limiter,
            )
        except _WindowTimeout as exc:
            if key is not None:
                remember_timed_out(key, exc.elapsed, run.generation)
            if min_interval is None:
                raise
            timed_out = exc
    size = w_end - w_start
    half = size / 2
    out_of_time = _clock() >= deadline
    if half < min_interval or out_of_time:
        if out_of_time:
            reason = (
                f"splitting it already ran for its limit of {SPLIT_DEADLINE_FACTOR} x timeout "
                f"({SPLIT_DEADLINE_FACTOR * timeout} s)"
            )
            advice = "Use a smaller `interval`, or raise `timeout`"
        else:
            reason = f"half of {size} is shorter than min_interval={min_interval}"
            advice = "Use a smaller `min_interval` or raise `timeout`"
        logger.warning(
            "Batch %s (%s to %s) timed out after %.0f s and cannot be split further: %s",
            label,
            w_start,
            w_end,
            timed_out.elapsed,
            reason,
        )
        raise QueryTimeoutError(
            f"Batch window {label} ({w_start} to {w_end}) timed out ({timed_out.detail}) and was "
            f"not split further: the smallest window tried was {size} ({reason}). {advice}; the "
            "original error is chained."
        ) from timed_out
    middle = w_start + half
    logger.warning(
        "Batch %s (%s to %s) timed out after %.0f s; splitting it into two windows of %s",
        label,
        w_start,
        w_end,
        timed_out.elapsed,
        half,
    )
    parts = []
    for number, part in enumerate(((w_start, middle), (middle, w_end)), start=1):
        if stop.is_set():
            logger.warning(
                "Batch %s.%d is not run: another window failed and the batch is stopping",
                label,
                number,
            )
            raise _Stopped from timed_out
        parts.append(
            _run_or_split(
                f"{label}.{number}",
                part,
                kql,
                target,
                timeout,
                cache,
                stop,
                min_interval,
                raise_on_partial,
                run,
                profile,
                limiter,
                deadline,
            )
        )
    return _merge(parts)


def _run_parallel(
    jobs: list[Callable[[], pd.DataFrame]], limiter: _Concurrency, stop: threading.Event
) -> list[pd.DataFrame]:
    """Run ``jobs`` on up to ``limiter.limit`` threads and return their results in job order.

    A job starts only when fewer than ``limiter.limit`` are running, and the limit can fall while
    the batch runs (see :class:`_Concurrency`); the jobs running by then finish as usual.

    Fail fast: as soon as a job raises, ``stop`` is set, jobs not yet started are cancelled and
    the exception of the job that failed first is raised, without waiting for the
    running ones (their queries run to completion in their threads). On ``KeyboardInterrupt``
    (or any other exception in the calling thread) the pending jobs are cancelled and the
    exception re-raised the same way.
    """
    pool = ThreadPoolExecutor(max_workers=min(limiter.limit, len(jobs)), thread_name_prefix="snt")
    queue = deque(jobs)
    futures: list[Future[pd.DataFrame]] = []
    running: set[Future[pd.DataFrame]] = set()
    errors: list[BaseException | None] = []
    try:
        while queue or running:
            while queue and len(running) < limiter.limit:
                future = pool.submit(in_current_context(queue.popleft()))
                futures.append(future)
                running.add(future)
            _, running = wait(running, return_when=FIRST_COMPLETED)
            errors = [f.exception() for f in futures if f.done() and f.exception()]
            if errors:
                stop.set()
                pool.shutdown(wait=False, cancel_futures=True)
                logger.warning(
                    "A window failed; %d window(s) not yet started were cancelled",
                    len(queue) + sum(f.cancelled() for f in futures),
                )
                break
    except BaseException:
        stop.set()
        pool.shutdown(wait=False, cancel_futures=True)
        logger.warning("Batch interrupted; pending windows are cancelled")
        raise
    if errors:
        raise errors[0]
    pool.shutdown()
    return [future.result() for future in futures]


def _operator(tokens: list[Token], i: int, step: int) -> str:
    """The operator (at most 2 characters) right next to token ``i``, on one side.

    ``step`` is 1 for the operator after the token and -1 for the one before it. The tokenizer
    emits every punctuation character on its own, so ``>=`` is the two tokens ``>`` and ``=``.
    """
    chars: list[str] = []
    j = i + step
    while 0 <= j < len(tokens) and len(chars) < 2:
        tok = tokens[j]
        if tok.kind != "p" or tok.text not in _OP_CHARS:
            break
        chars.append(tok.text)
        j += step
    return "".join(chars if step > 0 else reversed(chars))


def _is_filter_condition(tokens: list[Token], i: int) -> bool:
    """Whether token ``i`` is a condition of a ``where``/``filter`` clause.

    Only there does a comparison restrict the rows: in ``extend``, under ``or`` or inside a
    function call such as ``not(...)`` or ``iff(...)``, every window could return rows of the
    others.
    """
    depth = 0
    for tok in tokens[i + 1 :]:  # to the end of the clause
        if tok.is_p("("):
            depth += 1
        elif tok.is_p(")"):
            depth = max(depth - 1, 0)
        elif depth == 0 and tok.is_p("|", ";"):
            break
        elif depth == 0 and tok.is_kw("or"):
            return False
    depth = 0
    for j in range(i - 1, -1, -1):  # back to the operator of the clause
        tok = tokens[j]
        if tok.is_p(")"):
            depth += 1
        elif tok.is_p("(") and depth:
            depth -= 1
        elif tok.is_p("("):
            before = tokens[j - 1] if j else None
            if before and before.kind == "id" and not before.is_kw("and", "where", "filter"):
                return False  # a function call
        elif depth == 0 and tok.is_kw("or"):
            return False
        elif depth == 0 and tok.is_p("|"):
            return tokens[j + 1].is_kw("where", "filter")
        elif depth == 0 and tok.is_p(";"):
            return False
    return False


def _check_batch_filter(kql: str) -> None:
    """Check that the user's KQL filters on the window as ``x >= BatchStart`` and ``x < BatchEnd``.

    Only the user's own text is checked, never the ``let`` prefix. A comparison is a use of
    ``BatchStart`` or ``BatchEnd`` right next to ``<``, ``>``, ``<=``, ``>=``, ``==``, ``!=``,
    ``<>``, ``=~`` or ``!~``, or inside ``between (...)``. A required comparison counts only as a
    condition of a ``where``/``filter`` clause, not under ``or`` or in a function call (see
    :func:`_is_filter_condition`); the clause may be in a subquery. Other uses
    (``extend W = BatchStart``, ``bin(x, 1h)`` arguments) are not judged. A variable followed by
    arithmetic (``x >= BatchStart - 1h``) is part of an expression: it neither satisfies nor
    violates the rule.
    Comments and strings are ignored because the tokenizer drops or isolates them.

    Raises:
        ConfigurationError: A variable is defined by the KQL, is compared in a form other than
            ``x >= BatchStart`` / ``BatchStart <= x`` / ``x < BatchEnd`` / ``BatchEnd > x``, or
            one of the two required comparisons is missing.
    """
    tokens = tokenize(kql)
    found: set[str] = set()
    misplaced = False
    for i, tok in enumerate(tokens):
        if tok.low == "between" and tok.kind == "id" and not tok.quoted:
            depth = 0
            for later in tokens[i + 1 :]:
                depth += later.is_p("(") - later.is_p(")")
                if later.kind == "id" and later.text in _BATCH_VARS:
                    raise ConfigurationError(
                        "`between` includes both ends, so a row on a window boundary would be "
                        f"counted twice; {_EXPECTED}."
                    )
                if depth <= 0:
                    break
    for i, tok in enumerate(tokens):
        if tok.kind != "id" or tok.text not in _BATCH_VARS:
            continue
        if i and tokens[i - 1].is_p(".") and not (i > 1 and tokens[i - 2].is_p(".")):
            continue  # a member access (bag.BatchStart), not the variable
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        after = tokens[i + 2] if i + 2 < len(tokens) else None
        if (
            (nxt is not None and nxt.is_p(":"))
            or (i and tokens[i - 1].is_kw("let", "as"))
            or (nxt is not None and nxt.is_p("=") and not (after and after.is_p("=", "~")))
        ):
            raise ConfigurationError(
                f"The KQL defines {tok.text} itself; it is defined for every window by the batch. "
                f"Remove the definition and {_EXPECTED}."
            )
        is_start = tok.text == "BatchStart"
        before_op = _operator(tokens, i, -1)  # x OP var
        after_op = _operator(tokens, i, 1)  # var OP x
        shifted = nxt is not None and nxt.kind == "p" and nxt.text in _ARITHMETIC
        if shifted:
            continue  # part of an expression (BatchEnd - BatchStart), not the bound itself
        if before_op in _COMPARISONS:
            if before_op == (">=" if is_start else "<"):
                if _is_filter_condition(tokens, i):
                    found.add(tok.text)
                else:
                    misplaced = True
                continue
            raise ConfigurationError(
                f"`... {before_op} {tok.text}` is not allowed; {_EXPECTED} (the window is "
                "half-open: its start is included, its end is not)."
            )
        if after_op in _COMPARISONS:
            if after_op == ("<=" if is_start else ">"):
                if _is_filter_condition(tokens, i):
                    found.add(tok.text)
                else:
                    misplaced = True
                continue
            raise ConfigurationError(
                f"`{tok.text} {after_op} ...` is not allowed; {_EXPECTED} (the window is "
                "half-open: its start is included, its end is not)."
            )
    missing = [
        f"`<column> {op} {name}` (or `{name} {mirror} <column>`)"
        for name, op, mirror in (("BatchStart", ">=", "<="), ("BatchEnd", "<", ">"))
        if name not in found
    ]
    if missing:
        hint = (
            " A comparison counts only as a condition of a `where`, not under `or`, in a function "
            "call such as `not(...)` or in another operator such as `extend`."
            if misplaced
            else ""
        )
        raise ConfigurationError(
            f"The KQL must compare with {' and '.join(missing)}, so that a row on a window "
            f"boundary is counted once: {_EXPECTED}.{hint} The query was not sent."
        )


def exec_batch_query(
    kql: str,
    start: datetime | timedelta,
    end: datetime | None = None,
    *,
    append: str | None = None,
    interval: timedelta = timedelta(days=1),
    min_interval: timedelta | None = None,
    target: Target = "sentinel",
    timeout: int = DEFAULT_TIMEOUT,
    max_workers: int = 1,
    merge_on: str | Sequence[str] | None = None,
    agg_column: str | Sequence[str] | None = None,
    agg_func: str | Callable[..., Any] = _DEFAULT_AGG,
    cache: bool = True,
    raise_on_partial: bool = False,
    debug: bool = False,
    profile: bool = False,
) -> pd.DataFrame:
    """Run the same KQL once per consecutive time window and merge the results.

    Use it when a query is too big for one run or needs a longer period than one query allows.
    The period from ``start`` to ``end`` is split into windows of ``interval``:
    ``[start, start + interval)``, ``[start + interval, start + 2 * interval)`` and so on, with
    the last window clipped to ``end``. When the period is relative to now (``start`` is a
    ``timedelta`` and ``end`` is not given), the windows are instead cut at multiples of
    ``interval`` from 1970-01-01 UTC (midnight UTC for the default 1 day), so the first window
    is clipped to ``start`` as well and there may be one window more. Each run goes through the
    same checks as ``exec_query``. The Sentinel cost guard applies to every window, but as the
    windows differ only in ``BatchStart`` and ``BatchEnd`` it checks the query (and reads the
    table plans) once, for the first window sent. That verdict lapses once the table plans it
    used are 5 minutes old, and the next window is checked again, so a table moved to a billed
    plan during a long batch is noticed.

    Each window is cached separately (see ``exec_query``), so re-running a batch after a failure
    or an interrupt reuses the windows that already succeeded and runs only the rest: all of them
    for the same absolute ``start`` and ``end``, and for a period relative to now every window
    except the first and last, which move with now. Windows are not counted against the 32
    queries of ``exec_query``: every window of the 4 most recently run batch queries (same
    target, connection, KQL and ``timeout``) is kept, however many there are, and the least
    recently run batch query is dropped first. Once a batch query succeeds, only the windows of
    that run are kept for it (not those of other ranges it was run over before). Partial windows
    are not kept, nor is a window that ends less than 30 minutes before now, as the data of its
    last minutes may still be arriving.

    By default the windows run one after another, oldest first. With ``max_workers`` above 1 the
    first window still runs alone (so a bad query or configuration fails once, and the client,
    credential and table-plan caches are warm), then the rest run in parallel on up to
    ``max_workers`` threads. The result order does not depend on which window finishes first.
    The first failure stops the batch at once: windows not yet started are skipped and the error
    of the window that failed first is raised without waiting for the running ones. Their queries
    run to completion in the background, and what they finish later can still be cached (and a
    timeout remembered) unless ``clear_cache()`` runs first.

    A window that fails with a transient error is retried up to 4 times: throttling (HTTP 429,
    "too many requests"), a connection that dropped before a response arrived (reset by peer,
    timed out, DNS), or HTTP 502/503. The wait is a random time between 0 and 2, 4, 8 and 16
    seconds (full jitter, capped at 30 s), and a warning names the reason each time. If the
    service says how long to wait (a ``Retry-After`` header, in seconds or as an HTTP date), the
    wait is that long instead, at most 300 s, plus 0 to 5 s of jitter. Each throttled attempt
    also halves, down to 1, how many windows may start at once (``max_workers`` is the most) for
    the rest of the batch, so a throttled batch slows down instead of keeping up the pressure;
    the reduction is logged at INFO. After the retries the window fails with an error that says
    it was retried. Other errors (bad KQL, HTTP
    401/403, a server-side timeout) are not retried. A connection that was reset or timed out
    after the attempt had already run for at least half of ``timeout`` was cut off for being too
    slow, not dropped by the network: it counts as a timeout and is not retried either; its
    message says how long the window ran and suggests a smaller ``interval`` or a larger
    ``timeout``. A timeout fails with a ``QueryTimeoutError`` (a ``QueryError``) that names the
    window. An error nobody anticipated is logged at ERROR with its traceback, wrapped in a
    ``QueryError`` that names the window, and not retried.

    With ``min_interval`` a window that times out is not failed but split in two and each half
    run as a window of its own, again and again down to ``min_interval``; use it when a few
    windows (typically over old data, which is slower to scan) are too heavy for ``timeout``.
    Cached windows are reused, and the halves are cached like any window. With ``cache=True`` a
    window that timed out is also remembered (until ``clear_cache()``), so re-running the batch
    splits it at once instead of waiting for another timeout; ``cache=False`` tries every
    window whole again. Splitting one window (all its halves, retries and waits included) has a
    wall-clock budget of 4 times ``timeout``, counted from when the window started. Once it has
    passed, a half that times out is not split further but fails like one below ``min_interval``
    (a ``QueryTimeoutError`` naming that half); halves that do not time out still finish. The
    budget caps how long a deep split tree can chain timeouts, so a batch that needed more
    time than that fails instead of finishing: use a smaller ``interval`` or a larger
    ``timeout``, and a re-run reuses the timeouts it remembered and the cached halves.

    Window bounds reach the query in three ways:

    * ``BatchStart`` and ``BatchEnd`` are defined as ``datetime`` values by ``let`` statements
      added in front of your KQL, so the query can use them. The window is half-open, so the
      KQL must filter with ``TimeGenerated >= BatchStart and TimeGenerated < BatchEnd`` (any
      column or expression in place of ``TimeGenerated``; ``BatchStart <= x`` and
      ``BatchEnd > x`` also work). This is checked before any query is sent, on both targets:
      each of the two comparisons must appear (outside comments and strings), and any other
      comparison of ``BatchStart`` or ``BatchEnd`` (``>``, ``<=``, ``==``, ``!=``, ``between``,
      or the wrong variable) is rejected, so that a row on a boundary is counted in one window
      only. Other uses, such as ``extend WindowStart = BatchStart``, are fine. The check needs
      the two comparisons only once, so when the query reads several tables (in ``let``
      statements, a ``join`` or a ``union``), filter each of them; on ADX nothing else bounds
      the tables you don't.
    * Sentinel also sends each window as the API time range. The 1-day default and the "set in
      query" rules of ``exec_query`` do not apply; the window is the time range.
    * ADX has no API time range; the filter above is what windows the query.

    Aggregations (``summarize``, ``count``, ``dcount``, ``top`` ...) run per window, so by
    default they are NOT combined: a ``count()`` gives one row per window, and ``dcount`` or
    ``top`` results can overlap between windows. To combine them, pass ``merge_on`` (the columns
    to group by), ``agg_column`` (the columns to aggregate) and optionally ``agg_func``; the
    merged rows are then grouped and aggregated, which replaces the manual pandas step. This is
    correct for raw rows with any function. For per-window ``summarize`` output use only
    functions that can be re-combined: ``"sum"`` of counts or sums, ``"min"`` of mins, ``"max"``
    of maxes. A mean of means, a sum of ``dcount`` or a ``nunique`` of per-window values is
    wrong. For an average, ``summarize`` the sum and the count per window, re-aggregate both with
    ``"sum"``, then divide in pandas. Null keys are kept as their own group, as in KQL.

    The window check is heuristic: it looks for the two comparisons in the text and cannot tell
    whether they restrict every table the query reads. A ``union`` or ``join`` side that is not
    itself filtered on the window (``union (A | where ...window...), B``) passes the check and
    returns all of ``B`` once per window, so filter every side. Only the first result table is
    kept; a query that returns several loses the others.

    Args:
        kql: The KQL query, a non-blank string. It must not begin with ``.`` on ADX (management
            commands cannot be windowed). Do not define ``BatchStart`` or ``BatchEnd`` yourself.
            It must filter on the window as described above.
        start: A ``datetime`` (the start of the period), or a ``timedelta`` meaning that long
            before ``end``. A naive datetime is taken to be UTC. A ``timedelta`` without ``end``
            aligns the windows to ``interval`` as described above.
        end: The end of the period (exclusive); defaults to now in UTC. A naive datetime is
            taken to be UTC.
        append: As for ``exec_query``: KQL added after ``kql`` on a new line, and the combined
            text is what every window runs and every check sees. It applies per window, so
            ``"| sample 10"`` gives up to 10 rows per window before they are merged.
        interval: The length of each window (default 1 day); must be positive and give at most
            10,000 windows.
        min_interval: Split a window that times out instead of failing. ``None`` (default)
            keeps the behaviour: a window that times out fails the batch. With a value, a window
            that fails with a timeout (HTTP 504/408 or a timeout error code on either
            target, no answer within ``timeout`` plus 30 seconds on Sentinel only, or a
            connection reset after it ran for half of ``timeout``) is
            cut into two halves that run one after another, oldest first, each with its own
            ``BatchStart``/``BatchEnd`` and API time range; a half that times out is cut again,
            and so on, until a half would be shorter than ``min_interval``, where the batch
            fails and the error names the smallest window tried (it also fails once splitting
            one window has run for 4 times ``timeout``, see above). Must be positive and not longer
            than ``interval``. Every split is logged at WARNING. With ``cache=True`` a window
            that timed out is remembered until ``clear_cache()``, so a re-run splits it at once.
            The result is the same as without splitting, as the halves are concatenated in time
            order.
        target: ``"sentinel"`` (default) or ``"adx"``.
        timeout: Server-side timeout in seconds for each window (default 300); must be a
            positive ``int``.
        max_workers: How many windows run at once (default 1: one after another); an integer
            from 1 to 5. The cap is the Log Analytics limit of 5 concurrent queries per user;
            further queries only queue on the server, and the wait counts against ``timeout``.
            ADX's concurrency limit is shared by everyone using the cluster, so a high value can
            throttle (and slow down) other users; raise it with care.
        merge_on: Column name or names to group the merged rows by. Give it together with
            ``agg_column``. Must be non-empty and share no column with ``agg_column``.
        agg_column: Column name or names to aggregate. Give it together with ``merge_on``.
        agg_func: How to aggregate every ``agg_column`` (default ``"sum"``): any pandas
            ``GroupBy.agg`` function name (``"sum"``, ``"min"``, ``"max"``, ``"mean"``,
            ``"count"``, ``"first"``, ``"last"`` ...) or a callable. Passing it without
            ``agg_column`` is an error.
        cache: If true (default), each window may be served from, and kept in, the in-memory
            result cache (see above). Pass false to run every window and keep none.
        raise_on_partial: Sentinel only. If true, a window whose result is partial (the service
            returned some data and an error) fails the batch with ``PartialResultError`` naming
            the window; it is not retried or split. Default false: the partial data is kept, the
            frame is marked (see Returns) and one notice summarises the partial windows.
        debug: If true, also print this call's log records, at DEBUG and above, to the
            notebook cell's output while it runs, including the calls it makes (every window,
            also those run on worker threads). Default false. The lines are printed unredacted
            (debug output is not written to the file; be careful when sharing a notebook saved
            with debug output). See the logging
            section of the README.
        profile: If true, run every window fresh (as with ``cache=False``) and collect each
            query's performance statistics (see ``exec_query``). ``df.attrs["profile"]`` is
            then a list with one dict per window that returned a result (split halves count
            separately), sorted by start: ``{"window_start", "window_end", "client_elapsed_seconds",
            <service metrics>}``. One total table is shown in the cell: the window count, the
            wall time of the whole call, and each metric summed over the windows (timespans as
            durations; ``peak`` metrics take the maximum). Default false.

    Returns:
        The window results concatenated in window order with a fresh index. Windows with no
        rows are skipped; if every window is empty, the first window's empty result is
        returned. ``df.attrs["kql_types"]`` is taken from the windows' results, adding columns
        that only later windows have.

        ``df.attrs["visualization"]`` (the ``| render`` spec; see :func:`exec_query`) is set when
        every window that returned a table has the same one, and absent otherwise (no render, or
        windows that disagree). It is dropped when ``merge_on`` and ``agg_column`` re-aggregate
        the rows, because the columns change.

        ``df.attrs["partial"]`` is always a bool: True if any Sentinel window returned only a
        partial result, so the rows (and any totals from ``merge_on``/``agg_column``) may be
        incomplete; False otherwise, including on ADX. ``df.attrs["partial_windows"]`` is the
        list of ``(start, end)`` datetime tuples (UTC, in time order) of those windows, empty if
        none; a window that was split after a timeout is listed by its halves. Both are set on
        the aggregated frame too. After the batch one notice states how many windows were
        partial and which (the first five are named). In IPython it is written to the cell's
        stderr as plain text; elsewhere it is a ``UserWarning``.

        With ``merge_on`` and ``agg_column``: one row per distinct key sorted by the keys, with
        the ``merge_on`` columns then the ``agg_column`` columns and a fresh index (unless every
        window returned no columns, which is returned as is). ``kql_types`` keeps the key types;
        an aggregated column keeps its type for ``sum``, ``min``, ``max``, ``first`` and
        ``last``, becomes ``long`` for ``count``, ``nunique`` and ``size``, ``real`` for
        ``mean``, ``median``, ``std`` and ``var``, and has no entry otherwise.

    Raises:
        ConfigurationError: ``kql`` is not a string or is blank, ``append`` is neither None
            nor a non-blank string, ``start`` is not a datetime or timedelta, ``end`` is not a
            datetime or ``None``, ``interval`` is not a positive
            ``timedelta``, ``min_interval`` is not a positive ``timedelta`` or is longer than
            ``interval``, ``timeout`` is not a positive integer, ``cache``, ``raise_on_partial``,
            ``debug`` or ``profile`` is not a bool, ``max_workers`` is not an
            integer from 1 to 5, ``start`` is not before ``end``, ``interval`` cuts the range
            into more than 10,000 windows, ``target`` is unknown, the ADX
            KQL is a management command, the KQL does not filter with ``>= BatchStart`` and
            ``< BatchEnd`` (checked before any query, on both targets), defines ``BatchStart`` or
            ``BatchEnd``, compares them in any other form,
            ``merge_on`` and ``agg_column`` are not given together, are empty, not column names,
            repeated or overlapping, ``agg_func`` is not a name or callable or is given without
            ``agg_column``, a named column is not in the result (checked after the first
            window, before the rest run), or any error ``exec_query`` raises for configuration
            or the cost guard. It is also a ``ValueError``. If the aggregation of the merged rows
            fails after the windows ran (for example keys of mixed types), the error also has
            the merged, not aggregated DataFrame (with ``attrs`` as in Returns) as its
            ``partial_data`` attribute, so the data of a long batch is not lost.
        PartialResultError: Only with ``raise_on_partial=True``, on Sentinel: a window's result
            was partial. The message names the window; ``partial_error`` and ``partial_data``
            are those of the window's error. Not retried.
        QueryError: A window failed. The message names the window (number, total and bounds)
            and the original error is chained. A window that still failed transiently after
            its retries fails this way too, and the message says it was retried. A window that
            timed out (HTTP 504/408 or a timeout error code, no answer within ``timeout``
            plus 30 seconds on Sentinel, or a connection reset after it ran for half of
            ``timeout``) fails with its subclass
            ``QueryTimeoutError`` and is not retried (see ``min_interval``).

    Example:
        >>> from datetime import datetime, timedelta
        >>> from security_notebook_tools import exec_batch_query
        >>> df = exec_batch_query(
        ...     "SigninLogs"
        ...     " | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
        ...     " | summarize n = count() by UserPrincipalName",
        ...     timedelta(days=30),  # the last 30 days, one query per day
        ...     merge_on="UserPrincipalName",
        ...     agg_column="n",  # sum of the per-day counts: one row per user
        ... )
        >>> df = exec_batch_query(
        ...     "T | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd",
        ...     datetime(2026, 1, 1), datetime(2026, 2, 1),
        ...     interval=timedelta(hours=6), max_workers=3,
        ... )
        >>> df = exec_batch_query(  # windows that time out are halved, down to 1 hour
        ...     "T | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd",
        ...     timedelta(days=90), interval=timedelta(days=5), min_interval=timedelta(hours=1),
        ... )
    """
    with public_call(
        logger,
        "exec_batch_query",
        target=target,
        interval=interval,
        min_interval=min_interval,
        timeout=timeout,
        max_workers=max_workers,
        cache=cache,
        raise_on_partial=raise_on_partial,
        debug=debug,
        profile=profile,
        merge_on=merge_on,
        agg_column=agg_column,
        kql=fingerprint(kql),
        append=fingerprint(append),
    ) as call:
        started = time.perf_counter()
        now = datetime.now(UTC)
        _check_kql(kql)
        kql = _append_kql(kql, append)
        validate_window_args(start, end, interval)
        if interval <= timedelta(0):
            raise ConfigurationError(f"interval must be positive, got {interval}.")
        if min_interval is not None:
            if not isinstance(min_interval, timedelta) or min_interval <= timedelta(0):
                raise ConfigurationError(
                    f"min_interval must be a positive timedelta or None, got {min_interval!r}."
                )
            if min_interval > interval:
                raise ConfigurationError(
                    f"min_interval ({min_interval}) must not be longer than interval ({interval})."
                )
        _check_timeout(timeout)
        _check_bool("cache", cache)
        _check_bool("raise_on_partial", raise_on_partial)
        _check_bool("debug", debug)
        _check_bool("profile", profile)
        if (
            isinstance(max_workers, bool)
            or not isinstance(max_workers, int)
            or not 1 <= max_workers <= MAX_WORKERS
        ):
            raise ConfigurationError(
                f"max_workers must be an integer from 1 to {MAX_WORKERS}, got {max_workers!r}."
            )
        if target not in ("sentinel", "adx"):
            raise ConfigurationError(f"Unknown target {target!r}; use 'sentinel' or 'adx'.")
        keys: list[str] = []
        cols: list[str] = []
        if merge_on is None or agg_column is None:
            if merge_on is not None or agg_column is not None:
                raise ConfigurationError("merge_on and agg_column must be given together.")
            if agg_func is not _DEFAULT_AGG:
                raise ConfigurationError("agg_func needs merge_on and agg_column.")
        else:
            keys, cols = _check_agg_args(merge_on, agg_column, agg_func)
        end_utc = _utc(end) if end is not None else now
        start_utc = end_utc - start if isinstance(start, timedelta) else _utc(start)
        if start_utc >= end_utc:
            raise ConfigurationError(f"start ({start_utc}) must be before end ({end_utc}).")
        # Cheap bound first (an aligned grid has at least as many windows), so a tiny interval
        # never builds a huge list.
        count = -((start_utc - end_utc) // interval)  # rounded up
        aligned = isinstance(start, timedelta) and end is None
        windows = (
            _windows(start_utc, end_utc, interval, aligned=aligned) if count <= MAX_WINDOWS else []
        )
        count = max(count, len(windows))
        if count > MAX_WINDOWS:
            raise ConfigurationError(
                f"interval ({interval}) cuts {start_utc} to {end_utc} into {count} windows; the "
                f"most is {MAX_WINDOWS}. Use a longer interval or a shorter range."
            )

        if target == "adx" and kql.lstrip().startswith("."):
            raise ConfigurationError(
                "Management commands cannot be run in windows; use exec_query for them."
            )
        _check_batch_filter(kql)

        if target == "sentinel":
            # Once for the whole range, not per window (the windows skip the check).
            _warn_retention(kql, (start_utc, end_utc))

        # Relative to now: cut on a fixed grid so re-runs send the same windows and hit the cache.
        total = len(windows)

        cache = cache and not profile
        stop = threading.Event()
        limiter = _Concurrency(max_workers)
        run = BatchRun(target, kql, timeout) if cache else None
        settled = now - _INGESTION_LAG
        jobs = [
            partial(
                _run_or_split,
                f"{index}/{total}",
                bounds,
                kql,
                target,
                timeout,
                cache and bounds[1] <= settled,
                stop,
                min_interval,
                raise_on_partial,
                run,
                profile,
                limiter,
            )
            for index, bounds in enumerate(windows, start=1)
        ]
        logger.info(
            "%d windows of %s%s from %s to %s (max_workers=%d)",
            total,
            interval,
            " (aligned to the interval)" if aligned else "",
            start_utc,
            end_utc,
            max_workers,
        )
        # The cost guard checks the first window sent; the others are the same query.
        with batch_check(kql, BATCH_PREFIX_RE):
            results = [jobs[0]()]  # alone first: fails once on a bad query or config, warms caches
            if keys and len(results[0].columns):
                _check_columns(results[0], keys + cols)  # before the remaining windows run
            if max_workers > 1 and total > 2:
                results += _run_parallel(jobs[1:], limiter, stop)
            else:
                results += [job() for job in jobs[1:]]
        if run is not None:
            run.keep_only_used()  # a failed run keeps every window for the re-run
        merged = _merge(results)
        window_profiles = merged.attrs.get(PROFILE_ATTR)
        partial_windows = list(merged.attrs[PARTIAL_WINDOWS_ATTR])
        logger.info("Batch finished: %d windows, total rows=%d", total, len(merged))
        if keys and len(merged.columns):
            rows = len(merged)
            try:
                merged = _aggregate(merged, keys, cols, agg_func, log=logger)
            except ConfigurationError as exc:
                exc.partial_data = merged  # the windows ran: do not lose their rows
                raise
            logger.info(
                "Re-aggregated %d rows into %d by %d key column(s) (%s of %d column(s))",
                rows,
                len(merged),
                len(keys),
                agg_name(agg_func),
                len(cols),
            )
        _set_partial(merged, partial_windows)  # concat and groupby do not carry attrs reliably
        if partial_windows:
            _warn_partial(partial_windows, total)
        if profile:
            merged.attrs[PROFILE_ATTR] = window_profiles or []
            total_stats = total_profile(merged.attrs[PROFILE_ATTR], time.perf_counter() - started)
            show_batch_profile(merged.attrs[PROFILE_ATTR], total_stats, merged.shape)
        call.update(
            windows=total,
            partial_windows=len(partial_windows),
            rows=len(merged),
            columns=len(merged.columns),
        )
        return merged
