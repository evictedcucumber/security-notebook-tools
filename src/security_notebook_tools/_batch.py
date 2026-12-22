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
from dataclasses import dataclass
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
from ._profile import PROFILE_ATTR, total_profile
from ._profile_render import show_batch_profile
from ._query import (
    DEFAULT_TIMEOUT,
    BatchRun,
    Target,
    _query_adx,
    _query_sentinel,
    _warn_retention,
    parse_dynamic_columns,
    remember_timed_out,
    timed_out_before,
    window_key,
)
from ._render import VISUALIZATION_ATTR
from ._tablepolicy import batch_check
from ._timerange import _as_utc, validate_window_args
from ._util import _append_kql, _check_bool, _check_kql, _check_timeout, _in_ipython

logger = logging.getLogger("security_notebook_tools.batch")

PARTIAL_ATTR = "partial"
PARTIAL_WINDOWS_ATTR = "partial_windows"
_BATCH_VARS = ("BatchStart", "BatchEnd")
_EXPECTED = "filter with `TimeGenerated >= BatchStart and TimeGenerated < BatchEnd`"
_COMPARISONS = frozenset({"<", ">", "<=", ">=", "==", "!=", "<>", "=~", "!~"})
_OP_CHARS = frozenset("<>=!~")
_ARITHMETIC = frozenset("+-*/%")

# Log Analytics runs 5 queries per user at once and queues the rest, counting the wait against
# the timeout. ADX shares its limit with everyone using the cluster.
MAX_WORKERS = 5
# Most windows one batch may be cut into: a tiny ``interval`` over a long range is a mistake.
MAX_WINDOWS = 10_000
# Transient failures are retried with full-jitter exponential backoff.
_MAX_RETRIES = 4
_BACKOFF_BASE = 2.0
_BACKOFF_CAP = 30.0
# A ``Retry-After`` header overrides the backoff; the jitter keeps workers from resuming together.
_RETRY_AFTER_CAP = 300.0
_RETRY_AFTER_JITTER = 5.0
# One top-level window, split tree included, may run for at most this many times ``timeout``
# (wall clock) before it stops splitting and fails with its timeout.
SPLIT_DEADLINE_FACTOR = 4
# A connection that was reset or timed out after the attempt ran for at least this fraction of
# ``timeout`` was cut off for being too slow (a proxy or the gateway giving up on a long query),
# not dropped by a network blip: it is treated as a timeout and not retried.
_LATE_RESET_FRACTION = 0.5
_clock = time.monotonic
# A window ending later than this long before now may miss rows still being ingested, so it is
# not cached.
_INGESTION_LAG = timedelta(minutes=30)


class _Stopped(Exception):
    """Raised in a worker when the batch is already failing."""


class _WindowTimeout(QueryTimeoutError):
    """A window's query timed out (reported, or the connection was cut off late).

    ``elapsed`` is the last attempt's seconds; ``detail`` goes in the message when the window
    cannot be split.
    """

    def __init__(self, message: str, elapsed: float, detail: str = "") -> None:
        super().__init__(message)
        self.elapsed = elapsed
        self.detail = detail or f"the query timed out after {elapsed:.0f} s"


def _utc(value: datetime) -> datetime:
    return _as_utc(value).astimezone(UTC)


def _literal(value: datetime) -> str:
    """Format a UTC datetime as a KQL literal in the form ``_kql.BATCH_PREFIX_RE`` pins."""
    return f'datetime("{value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}")'


def _prefix(bounds: tuple[datetime, datetime]) -> str:
    return f"let BatchStart = {_literal(bounds[0])}; let BatchEnd = {_literal(bounds[1])};\n"


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _windows(
    start: datetime, end: datetime, interval: timedelta, *, aligned: bool = False
) -> list[tuple[datetime, datetime]]:
    """Split ``[start, end)`` into windows of ``interval``; the last is clipped.

    ``aligned`` puts boundaries on multiples of ``interval`` since the epoch, so re-runs share
    windows.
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


def _window_key(target: Target, bounds: tuple[datetime, datetime], kql: str, timeout: int) -> tuple:
    return window_key(target, _prefix(bounds) + kql, bounds, timeout)


def _exact_longs(frames: list[pd.DataFrame], types: dict[str, str]) -> list[pd.DataFrame]:
    """Cast an all-null float ``long`` column to ``Int64`` where another frame holds integers.

    Otherwise concatenation makes the column float64 and rounds values above 2**53.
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
    df.attrs[PARTIAL_ATTR] = bool(windows)
    df.attrs[PARTIAL_WINDOWS_ATTR] = list(windows)


def _span(start: datetime, end: datetime) -> str:
    """``start`` to ``end`` in UTC, with seconds only if either has them and one date if shared."""
    fmt = "%Y-%m-%d %H:%M:%S" if start.second or end.second else "%Y-%m-%d %H:%M"
    end_fmt = fmt.removeprefix("%Y-%m-%d ") if start.date() == end.date() else fmt
    return f"{start:{fmt}} to {end:{end_fmt}} UTC"


def _warn_partial(windows: list[tuple[datetime, datetime]], total: int) -> None:
    """Say once that ``windows`` were partial, so dedupe hides no repeat.

    In IPython it goes to stderr without a warning's source echo; elsewhere it is a ``UserWarning``.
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
        self.limit = limit
        self._lock = threading.Lock()

    def throttled(self) -> None:
        with self._lock:
            before = self.limit
            self.limit = max(1, before // 2)
            after = self.limit
        if after != before:
            logger.info("Throttled: running at most %d windows at once, was %d", after, before)


@dataclass(frozen=True)
class _BatchContext:
    """What every window of one batch shares: its query, limits and the batch's state."""

    kql: str
    target: Target
    timeout: int
    min_interval: timedelta | None
    raise_on_partial: bool
    profile: bool
    run: BatchRun | None
    limiter: _Concurrency
    stop: threading.Event


def _wait_seconds(value: object) -> float | None:
    """Seconds from a ``Retry-After`` value (a number or an HTTP date), or None if unreadable."""
    try:
        seconds = float(str(value))
    except ValueError:
        try:
            seconds = (
                _as_utc(parsedate_to_datetime(str(value))) - datetime.now(UTC)
            ).total_seconds()
        except TypeError, ValueError:
            return None
    return max(seconds, 0.0) if math.isfinite(seconds) else None


def _retry_after(exc: BaseException) -> float | None:
    """The ``Retry-After`` seconds from the chained SDK error (Sentinel or ADX), or None."""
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
    """Wait ``delay`` seconds, or until ``stop`` is set; True if it was. Tests patch this."""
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
    ctx: _BatchContext, label: str, bounds: tuple[datetime, datetime], cache: bool
) -> pd.DataFrame:
    """Run one window, retrying transient failures; failures name the window.

    ``ConfigurationError`` propagates unwrapped; a timeout raises ``_WindowTimeout`` (not retried)
    and a set ``ctx.stop`` raises ``_Stopped`` before the first attempt and each retry.
    """
    w_start, w_end = bounds
    name = f"Batch window {label} ({w_start} to {w_end})"
    prefix = _prefix(bounds)
    batch = ctx.run if cache else None
    timeout = ctx.timeout
    retries = 0
    waited = 0.0
    while True:
        if ctx.stop.is_set():
            logger.warning(
                "Batch %s is not run: another window failed and the batch is stopping", label
            )
            raise _Stopped
        attempt_start = _clock()
        try:
            if ctx.target == "sentinel":
                tables = _query_sentinel(
                    prefix + ctx.kql,
                    bounds,
                    timeout,
                    cache=cache,
                    check_retention=False,
                    raise_on_partial=ctx.raise_on_partial,
                    warn_partial=False,
                    batch=batch,
                    profile=ctx.profile,
                )
            else:
                tables = _query_adx(
                    prefix + ctx.kql,
                    timeout,
                    cache=cache,
                    raise_on_partial=ctx.raise_on_partial,
                    warn_partial=False,
                    batch=batch,
                    profile=ctx.profile,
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
            if retries >= _MAX_RETRIES or waited >= timeout:
                logger.warning(
                    "Batch %s still failing after %d retries, giving up: %s",
                    label,
                    retries,
                    describe_exception(exc),
                )
                raise QueryError(f"{name} failed after {retries} retries: {exc}") from exc
            delay = min(_retry_delay(exc, retries), timeout - waited)
            waited += delay
            retries += 1
            if isinstance(exc, QueryThrottledError):
                why = "throttled"
                ctx.limiter.throttled()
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
            if _sleep(delay, ctx.stop):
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
    if ctx.profile:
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
    ctx: _BatchContext,
    label: str,
    bounds: tuple[datetime, datetime],
    cache: bool,
    deadline: float | None = None,
) -> pd.DataFrame:
    """Run a window; on timeout with ``min_interval`` set, run its two halves instead.

    Splitting stops at ``deadline`` (``SPLIT_DEADLINE_FACTOR * timeout`` after the top-level start).
    """
    w_start, w_end = bounds
    timeout, run, min_interval = ctx.timeout, ctx.run, ctx.min_interval
    if deadline is None:
        deadline = _clock() + SPLIT_DEADLINE_FACTOR * timeout
    # Only a run that may split reads the memory of earlier timeouts; the key is read from the
    # account profile, so it is built only when needed.
    key = (
        _window_key(ctx.target, bounds, ctx.kql, timeout)
        if run is not None and min_interval is not None
        else None
    )
    earlier = timed_out_before(key) if key is not None else None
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
            return _attempt_window(ctx, label, bounds, cache)
        except _WindowTimeout as exc:
            if run is not None:
                key = key or _window_key(ctx.target, bounds, ctx.kql, timeout)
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
        if ctx.stop.is_set():
            logger.warning(
                "Batch %s.%d is not run: another window failed and the batch is stopping",
                label,
                number,
            )
            raise _Stopped from timed_out
        parts.append(_run_or_split(ctx, f"{label}.{number}", part, cache, deadline))
    return _merge(parts)


def _run_parallel(
    jobs: list[Callable[[], pd.DataFrame]], limiter: _Concurrency, stop: threading.Event
) -> list[pd.DataFrame]:
    """Run ``jobs`` on up to ``limiter.limit`` threads; return results in job order.

    Fails fast: the first failure (or ``KeyboardInterrupt``) sets ``stop`` so nothing new starts. A
    query already sent cannot be recalled. The earliest failure is raised without waiting.
    """
    failures: list[BaseException] = []  # in the order the jobs failed

    def fail_fast(job: Callable[[], pd.DataFrame]) -> Callable[[], pd.DataFrame]:
        def run() -> pd.DataFrame:
            try:
                return job()
            except BaseException as exc:
                failures.append(exc)  # before ``stop``: a ``_Stopped`` is never the first
                stop.set()
                raise

        return run

    pool = ThreadPoolExecutor(max_workers=min(limiter.limit, len(jobs)), thread_name_prefix="snt")
    queue = deque(jobs)
    futures: list[Future[pd.DataFrame]] = []
    running: set[Future[pd.DataFrame]] = set()
    try:
        while queue or running:
            while queue and not stop.is_set() and len(running) < limiter.limit:
                future = pool.submit(in_current_context(fail_fast(queue.popleft())))
                futures.append(future)
                running.add(future)
            _, running = wait(running, return_when=FIRST_COMPLETED)
            if failures:
                break
    except BaseException:
        stop.set()
        pool.shutdown(wait=False)
        logger.warning("Batch interrupted; windows not yet started will not run")
        raise
    if failures:
        pool.shutdown(wait=False)
        logger.warning(
            "A window failed; %d window(s) not yet started will not run, %d running one(s) were "
            "told to stop",
            len(queue),
            len(running),
        )
        raise failures[0]
    pool.shutdown()
    return [future.result() for future in futures]


def _operator(tokens: list[Token], i: int, step: int) -> str:
    """The operator (at most 2 characters) next to token ``i``; ``step`` is 1 (after) or -1.

    The tokenizer emits each punctuation character alone, so ``>=`` is the tokens ``>`` and ``=``.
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

    Only there does a comparison restrict rows: in ``extend``, under ``or`` or in a call such as
    ``not(...)``, every window could return rows of the others.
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
    """Check that the user's KQL compares the window variables right.

    Needs ``x >= BatchStart`` and ``x < BatchEnd`` as ``where``/``filter`` conditions; any other
    comparison of either variable is rejected.

    Raises:
        ConfigurationError: A required comparison is missing or another form is used.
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


def _check_intervals(interval: timedelta, min_interval: timedelta | None) -> None:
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


def _check_max_workers(max_workers: int) -> None:
    if (
        isinstance(max_workers, bool)
        or not isinstance(max_workers, int)
        or not 1 <= max_workers <= MAX_WORKERS
    ):
        raise ConfigurationError(
            f"max_workers must be an integer from 1 to {MAX_WORKERS}, got {max_workers!r}."
        )


def _check_merge_args(
    merge_on: str | Sequence[str] | None,
    agg_column: str | Sequence[str] | None,
    agg_func: str | Callable[..., Any],
) -> tuple[list[str], list[str]]:
    """The key and aggregated column names, both empty if the windows are not re-aggregated."""
    if merge_on is None or agg_column is None:
        if merge_on is not None or agg_column is not None:
            raise ConfigurationError("merge_on and agg_column must be given together.")
        if agg_func is not _DEFAULT_AGG:
            raise ConfigurationError("agg_func needs merge_on and agg_column.")
        return [], []
    return _check_agg_args(merge_on, agg_column, agg_func)


def _period(
    start: datetime | timedelta, end: datetime | None, now: datetime
) -> tuple[datetime, datetime]:
    """The batch's ``[start, end)`` in UTC."""
    try:
        end_utc = _utc(end) if end is not None else now
        start_utc = end_utc - start if isinstance(start, timedelta) else _utc(start)
    except OverflowError as exc:
        raise ConfigurationError(
            f"start={start!r} and end={end!r} must give dates Python supports "
            "(years 1 to 9999, UTC)."
        ) from exc
    if start_utc >= end_utc:
        raise ConfigurationError(f"start ({start_utc}) must be before end ({end_utc}).")
    return start_utc, end_utc


def _plan_windows(
    start: datetime, end: datetime, interval: timedelta, aligned: bool
) -> list[tuple[datetime, datetime]]:
    """The windows of the period; at most ``MAX_WINDOWS``."""
    # Cheap bound first (an aligned grid has at least as many windows), so a tiny interval
    # never builds a huge list.
    count = -((start - end) // interval)  # rounded up
    windows = _windows(start, end, interval, aligned=aligned) if count <= MAX_WINDOWS else []
    count = max(count, len(windows))
    if count > MAX_WINDOWS:
        raise ConfigurationError(
            f"interval ({interval}) cuts {start} to {end} into {count} windows; the "
            f"most is {MAX_WINDOWS}. Use a longer interval or a shorter range."
        )
    return windows


def _run_windows(
    jobs: list[Callable[[], pd.DataFrame]],
    ctx: _BatchContext,
    columns: list[str],
    max_workers: int,
) -> list[pd.DataFrame]:
    """Run the window ``jobs``: the first alone, then the rest, in parallel if allowed."""
    # The cost guard checks the first window sent; the others are the same query.
    with batch_check(ctx.kql, BATCH_PREFIX_RE):
        results = [jobs[0]()]  # alone first: fails once on a bad query or config, warms caches
        if columns and len(results[0].columns):
            _check_columns(results[0], columns)  # before the remaining windows run
        if max_workers > 1 and len(jobs) > 2:
            results += _run_parallel(jobs[1:], ctx.limiter, ctx.stop)
        else:
            results += [job() for job in jobs[1:]]
    return results


def _reaggregate(
    merged: pd.DataFrame,
    keys: list[str],
    cols: list[str],
    agg_func: str | Callable[..., Any],
) -> pd.DataFrame:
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
    return merged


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
    parse_dynamic: bool = False,
) -> pd.DataFrame:
    """Run the same KQL once per consecutive time window and merge the results.

    The KQL must filter on ``TimeGenerated >= BatchStart and TimeGenerated < BatchEnd``. Each
    window goes through the same checks as ``exec_query``, including the Sentinel cost guard.
    See docs/api.md for the arguments, return value and errors.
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
        now = datetime.now(UTC)
        _check_kql(kql)
        kql = _append_kql(kql, append)
        validate_window_args(start, end, interval)
        _check_intervals(interval, min_interval)
        _check_timeout(timeout)
        _check_bool("cache", cache)
        _check_bool("raise_on_partial", raise_on_partial)
        _check_bool("parse_dynamic", parse_dynamic)
        _check_bool("debug", debug)
        _check_bool("profile", profile)
        _check_max_workers(max_workers)
        if target not in ("sentinel", "adx"):
            raise ConfigurationError(f"Unknown target {target!r}; use 'sentinel' or 'adx'.")
        keys, cols = _check_merge_args(merge_on, agg_column, agg_func)
        start_utc, end_utc = _period(start, end, now)
        aligned = isinstance(start, timedelta) and end is None
        windows = _plan_windows(start_utc, end_utc, interval, aligned)

        if target == "adx" and kql.lstrip().startswith("."):
            raise ConfigurationError(
                "Management commands cannot be run in windows; use exec_query for them."
            )
        _check_batch_filter(kql)

        if target == "sentinel":
            # Once for the whole range, not per window (the windows skip the check).
            _warn_retention(kql, (start_utc, end_utc))

        total = len(windows)

        cache = cache and not profile
        ctx = _BatchContext(
            kql=kql,
            target=target,
            timeout=timeout,
            min_interval=min_interval,
            raise_on_partial=raise_on_partial,
            profile=profile,
            run=BatchRun(target, kql, timeout) if cache else None,
            limiter=_Concurrency(max_workers),
            stop=threading.Event(),
        )
        settled = now - _INGESTION_LAG
        jobs = [
            partial(_run_or_split, ctx, f"{index}/{total}", bounds, cache and bounds[1] <= settled)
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
        started = time.perf_counter()
        results = _run_windows(jobs, ctx, keys + cols if keys else [], max_workers)
        elapsed = time.perf_counter() - started
        if ctx.run is not None:
            ctx.run.keep_only_used()  # a failed run keeps every window for the re-run
        merged = _merge(results)
        del results  # the merged frame holds the rows; do not keep every window's copy too
        window_profiles = merged.attrs.get(PROFILE_ATTR)
        partial_windows = list(merged.attrs[PARTIAL_WINDOWS_ATTR])
        logger.info("Batch finished: %d windows, total rows=%d", total, len(merged))
        if keys and len(merged.columns):
            merged = _reaggregate(merged, keys, cols, agg_func)
        _set_partial(merged, partial_windows)  # concat and groupby do not carry attrs reliably
        if partial_windows:
            _warn_partial(partial_windows, total)
        if profile:
            merged.attrs[PROFILE_ATTR] = window_profiles or []
            total_stats = total_profile(merged.attrs[PROFILE_ATTR], elapsed)
            show_batch_profile(merged.attrs[PROFILE_ATTR], total_stats, merged.shape)
        if parse_dynamic:
            parse_dynamic_columns(merged)
        call.update(
            windows=total,
            partial_windows=len(partial_windows),
            rows=len(merged),
            columns=len(merged.columns),
        )
        return merged
