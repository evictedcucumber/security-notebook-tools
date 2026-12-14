"""Portal-style time range handling for Sentinel queries.

Like the Log Analytics portal: if the KQL filters on time itself, no API time range is sent
("set in query"); otherwise the caller's ``timespan`` or a default of one day is used.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta

from ._exceptions import ConfigurationError
from ._kql import strip_noise
from ._log import describe_timespan

logger = logging.getLogger("security_notebook_tools.timerange")

Timespan = timedelta | tuple[datetime, datetime] | tuple[datetime, timedelta]
DEFAULT_TIMESPAN = timedelta(days=1)

_FILTER_START = re.compile(r"\b(?:where|filter)\b", re.IGNORECASE)
_TIME_REF = re.compile(
    r"\b(?:TimeGenerated|Timestamp)\b"
    r"|\b(?:ago|now|datetime|todatetime|startof(?:day|week|month|year)"
    r"|endof(?:day|week|month|year))\s*\(",
    re.IGNORECASE,
)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def normalize_timespan(timespan: Timespan | None) -> Timespan | None:
    """``timespan`` with naive datetimes read as UTC, so equal instants compare equal."""
    if isinstance(timespan, tuple):
        return tuple(_as_utc(v) if isinstance(v, datetime) else v for v in timespan)  # type: ignore[return-value]
    return timespan


def validate_timespan(timespan: object) -> None:
    """Raise ``ConfigurationError`` unless ``timespan`` is None or a valid range."""
    if timespan is None:
        return
    shapes = "a timedelta, (start, end) datetimes or (start, timedelta)"
    if isinstance(timespan, timedelta):
        if timespan <= timedelta(0):
            raise ConfigurationError(f"timespan must be positive, got {timespan}.")
        return
    if not isinstance(timespan, tuple) or len(timespan) != 2:
        raise ConfigurationError(f"timespan must be {shapes}, got {type(timespan).__name__}.")
    start, end = timespan
    if not isinstance(start, datetime):
        raise ConfigurationError(f"timespan must be {shapes}; the start is not a datetime.")
    if isinstance(end, timedelta):
        if end <= timedelta(0):
            raise ConfigurationError(f"timespan duration must be positive, got {end}.")
    elif isinstance(end, datetime):
        if _as_utc(end) <= _as_utc(start):
            raise ConfigurationError("timespan end must be after its start.")
    else:
        raise ConfigurationError(f"timespan must be {shapes}; the second item is neither.")


def validate_window_args(start: object, end: object, interval: object) -> None:
    """Raise ``ConfigurationError`` if an argument has the wrong type."""
    if not isinstance(start, datetime | timedelta):
        raise ConfigurationError(
            f"start must be a datetime or a timedelta, got {type(start).__name__}."
        )
    if end is not None and not isinstance(end, datetime):
        raise ConfigurationError(f"end must be a datetime or None, got {type(end).__name__}.")
    if not isinstance(interval, timedelta):
        raise ConfigurationError(f"interval must be a timedelta, got {type(interval).__name__}.")


_LET = re.compile(r"\blet\s+(\w+)\s*=\s*([^;]*)", re.IGNORECASE)


def has_time_filter(kql: str) -> bool:
    """True if a ``where``/``filter`` clause references a time column, function or ``let`` var.

    A text heuristic: filters inside stored functions or saved queries are not seen. A filter
    anywhere counts, even in a subquery that bounds only one table, as in the portal.
    """
    text = strip_noise(kql)
    time_vars = [name for name, value in _LET.findall(text) if _TIME_REF.search(value)]
    var_ref = (
        re.compile(r"\b(?:" + "|".join(map(re.escape, time_vars)) + r")\b") if time_vars else None
    )
    for segment in re.split(r"[|;]", text):
        match = _FILTER_START.search(segment)
        if not match:
            continue
        if _TIME_REF.search(segment, match.end()) or (
            var_ref and var_ref.search(segment, match.end())
        ):
            return True
    return False


def resolve_timespan(kql: str, timespan: Timespan | None) -> Timespan | None:
    """Return ``timespan``, else ``None`` if ``kql`` filters on time, else the default."""
    in_query = has_time_filter(kql)
    if timespan is not None:
        if in_query:
            logger.warning(
                "Query has its own time filter and timespan=%s was also given; "
                "both apply, so the narrower range wins.",
                describe_timespan(timespan),
            )
        return timespan
    if in_query:
        logger.info("Time range: set in query")
        return None
    logger.info("Time range: last %s (default; no time filter found in query)", DEFAULT_TIMESPAN)
    return DEFAULT_TIMESPAN


def timespan_start(timespan: Timespan | None, now: datetime) -> datetime | None:
    """The start of ``timespan`` as an aware datetime, or ``None`` if unknown."""
    if timespan is None:
        return None
    if isinstance(timespan, timedelta):
        return now - timespan
    start = timespan[0]
    return start.replace(tzinfo=UTC) if start.tzinfo is None else start
