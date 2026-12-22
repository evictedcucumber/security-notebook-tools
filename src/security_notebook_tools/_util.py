"""Helpers shared by several modules."""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
import warnings
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from ._exceptions import ConfigurationError, QueryTimeoutError
from ._log import in_current_context

_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep
# ``_call_with_deadline`` logs for both backends on the Sentinel logger.
_deadline_logger = logging.getLogger("security_notebook_tools.sentinel")

_TOO_MANY_REQUESTS = 429

# Extra seconds the HTTP read waits beyond ``server_timeout``, so the server's own timeout
# error arrives before the socket gives up (azure-core's default read timeout is 300 s).
_CLIENT_SERVER_DELTA = 30

# Largest timeout (seconds) a ``timedelta`` and a thread wait (``threading.TIMEOUT_MAX``, 49 days
# on Windows) can hold, with the Sentinel deadline margin added.
MAX_TIMEOUT = min(
    timedelta.max // timedelta(seconds=1), int(threading.TIMEOUT_MAX) - _CLIENT_SERVER_DELTA
)


def warn_user(log: logging.Logger, message: str) -> None:
    """Log ``message`` at WARNING and warn the caller. It must never hold result values."""
    log.warning("%s", message)
    warnings.warn(message, skip_file_prefixes=(_PACKAGE_DIR,))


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


def _in_ipython() -> bool:
    get_ipython = getattr(sys.modules.get("IPython"), "get_ipython", None)
    return get_ipython is not None and get_ipython() is not None


_TIMESPAN = re.compile(r"(?:(\d+)\.)?(\d+):(\d{2}):(\d{2})(?:\.(\d{1,7}))?")


def _parse_timespan(value: Any) -> timedelta | None:
    """A Kusto timespan string (``[d.]hh:mm:ss[.fffffff]``) as a ``timedelta``, else None."""
    match = _TIMESPAN.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    days, hours, minutes, seconds, fraction = match.groups()
    try:
        return timedelta(
            days=int(days or 0),
            hours=int(hours),
            minutes=int(minutes),
            seconds=int(seconds),
            microseconds=int((fraction or "0").ljust(7, "0")) // 10,
        )
    except OverflowError:  # beyond what a timedelta holds
        return None


def _call_with_deadline[T](func: Callable[[], T], deadline: float, message: str) -> T:
    """Run ``func`` on a helper thread; raise ``QueryTimeoutError(message)`` after ``deadline`` s.

    The read timeout restarts with every socket read, so it cannot bound the total time. A
    timed-out call is not cancelled (its daemon thread stays busy until the SDK call ends); the
    shared client is not closed to abort it, which would break other requests.
    """
    outcome: dict[str, Any] = {}
    finished = threading.Event()
    started = time.perf_counter()

    def work() -> None:
        try:
            outcome["value"] = func()
        except BaseException as exc:
            outcome["error"] = exc
        finally:
            finished.set()
            if outcome.get("abandoned"):
                _deadline_logger.debug(
                    "The abandoned Log Analytics request ended after %.1fs (%s); its result "
                    "was dropped",
                    time.perf_counter() - started,
                    "failed" if "error" in outcome else "returned",
                )

    thread = threading.Thread(
        target=in_current_context(work), name="snt-sentinel-request", daemon=True
    )
    thread.start()
    if not finished.wait(deadline):
        outcome["abandoned"] = True
        _deadline_logger.debug(
            "Log Analytics request still running after %.1fs; abandoning its helper thread",
            deadline,
        )
        raise QueryTimeoutError(message)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]
