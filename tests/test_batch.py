import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest import mock

import pandas as pd
import pytest
from azure.core.exceptions import HttpResponseError

import security_notebook_tools as snt
from security_notebook_tools import _batch
from security_notebook_tools._exceptions import (
    ConfigurationError,
    QueryError,
    QueryThrottledError,
    QueryTimeoutError,
)

D0 = datetime(2026, 1, 1, tzinfo=UTC)
FILTER = "T | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"


@pytest.fixture
def sentinel(monkeypatch):
    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("SENTINEL_SUBSCRIPTION_ID", "22222222-2222-2222-2222-222222222222")
    monkeypatch.setenv("SENTINEL_RESOURCE_GROUP", "rg")
    monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "sentinel-ws")
    with (
        mock.patch("security_notebook_tools._query.SentinelClient") as cls,
        mock.patch("security_notebook_tools._query.get_credential"),
    ):
        cls.return_value.query_tables.return_value = [pd.DataFrame({"a": [1]}), pd.DataFrame()]
        yield cls


def _window_no(timespan) -> int:
    return (timespan[0] - D0).days + 1


def test_windows_interval_beyond_datetime_range_is_one_window():
    end = D0 + timedelta(days=3)
    assert _batch._windows(D0, end, timedelta.max) == [(D0, end)]
    assert _batch._windows(D0, end, timedelta.max, aligned=True) == [(D0, end)]


def test_batch_huge_interval_runs_one_window(sentinel):
    snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=3), interval=timedelta.max)
    assert sentinel.return_value.query_tables.call_count == 1


def test_aligned_grid_window_count_is_checked_on_the_real_windows(sentinel):
    # 9999.5 intervals long, but off the grid it needs 10,001 aligned windows
    interval = timedelta(hours=1)
    now = datetime(2026, 6, 1, 0, 10, tzinfo=UTC)
    with (
        mock.patch.object(_batch, "datetime", wraps=datetime) as clock,
        pytest.raises(ConfigurationError, match="10001 windows"),
    ):
        clock.now.return_value = now
        snt.exec_batch_query(
            FILTER, interval * _batch.MAX_WINDOWS - timedelta(minutes=30), interval=interval
        )
    assert sentinel.return_value.query_tables.call_count == 0


def test_aggregation_failure_keeps_the_merged_frame(sentinel):
    frames = iter([pd.DataFrame({"k": [1], "n": [1]}), pd.DataFrame({"k": [1], "n": [2]})])
    sentinel.return_value.query_tables.side_effect = lambda *a, **k: [next(frames)]

    def boom(values):
        raise ValueError("no")

    with pytest.raises(ConfigurationError, match="Cannot aggregate") as info:
        snt.exec_batch_query(
            FILTER, D0, D0 + timedelta(days=2), merge_on="k", agg_column="n", agg_func=boom
        )
    merged = info.value.partial_data
    assert merged["n"].tolist() == [1, 2]
    assert merged.attrs["partial"] is False


def test_fail_fast_does_not_wait_for_running_windows(sentinel):
    release = threading.Event()

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        n = _window_no(timespan)
        if n == 2:
            assert release.wait(30)  # still running when window 3 fails
        if n == 3:
            raise QueryError("w3 failed")
        return [pd.DataFrame({"a": [n]})]

    sentinel.return_value.query_tables.side_effect = query
    started = time.monotonic()
    try:
        with pytest.raises(QueryError, match=r"window 3/6 .*w3 failed"):
            snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=6), max_workers=2)
        assert time.monotonic() - started < 10
    finally:
        release.set()


def test_windows_ending_near_now_are_not_cached(sentinel):
    end = datetime.now(UTC)
    snt.exec_batch_query(FILTER, end - timedelta(days=3), end)
    calls = sentinel.return_value.query_tables.call_count
    snt.exec_batch_query(FILTER, end - timedelta(days=3), end)
    assert sentinel.return_value.query_tables.call_count == calls + 1  # only the last re-runs


def test_all_null_long_window_keeps_large_values_exact():
    big = 2**53 + 1
    full = pd.DataFrame({"n": [big]})
    full.attrs["kql_types"] = {"n": "long"}
    nulls = pd.DataFrame({"n": [float("nan")]})
    nulls.attrs["kql_types"] = {"n": "long"}
    merged = _batch._merge([full, nulls])
    assert merged["n"].tolist()[0] == big
    assert pd.isna(merged["n"].iloc[1])
    assert nulls["n"].dtype == "float64"  # the input is untouched


def test_kql_types_only_name_merged_columns():
    full = pd.DataFrame({"a": [1]})
    full.attrs["kql_types"] = {"a": "long"}
    empty = pd.DataFrame({"a": [], "b": []})
    empty.attrs["kql_types"] = {"a": "long", "b": "string"}
    assert _batch._merge([full, empty]).attrs["kql_types"] == {"a": "long"}


def test_batch_aggregation_log_has_no_column_names(sentinel, caplog):
    sentinel.return_value.query_tables.return_value = [
        pd.DataFrame({"alice@example.com": ["x"], "bob@example.com": [1]})
    ]
    with caplog.at_level(logging.INFO):
        snt.exec_batch_query(
            FILTER,
            D0,
            D0 + timedelta(days=2),
            merge_on="alice@example.com",
            agg_column="bob@example.com",
        )
    assert "example.com" not in caplog.text


def _throttled(headers: dict[str, str]) -> QueryThrottledError:
    """A throttling error as the Sentinel client maps it: the SDK error is its ``__cause__``."""
    response = mock.Mock(status_code=429, reason="Too Many Requests", headers=headers)
    error = QueryThrottledError("Sentinel query failed: Too many requests")
    error.__cause__ = HttpResponseError(message="Too many requests", response=response)
    return error


@pytest.fixture
def waits():
    """The seconds the batch waited before retries (patched, so nothing really sleeps).

    ``random.uniform`` returns the low end of its range: no jitter.
    """
    sleeps: list[float] = []

    def sleep(delay, stop):
        sleeps.append(delay)
        return False

    with (
        mock.patch.object(_batch, "_sleep", side_effect=sleep),
        mock.patch.object(_batch.random, "uniform", side_effect=lambda low, high: low),
    ):
        yield sleeps


def test_retry_after_is_waited_instead_of_the_backoff(sentinel, waits):
    ok = [pd.DataFrame({"a": [1]})]
    sentinel.return_value.query_tables.side_effect = [_throttled({"Retry-After": "120"}), ok]
    snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=1))
    assert waits == [120.0]


def test_retry_after_gets_a_little_jitter(sentinel, waits):
    ok = [pd.DataFrame({"a": [1]})]
    sentinel.return_value.query_tables.side_effect = [_throttled({"retry-after": "10"}), ok]
    with mock.patch.object(_batch.random, "uniform", side_effect=lambda low, high: high):
        snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=1))
    assert waits == [10 + _batch._RETRY_AFTER_JITTER]


def test_retry_after_is_capped(sentinel, waits):
    ok = [pd.DataFrame({"a": [1]})]
    sentinel.return_value.query_tables.side_effect = [_throttled({"Retry-After": "86400"}), ok]
    snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=1))
    assert waits == [_batch._RETRY_AFTER_CAP]


@pytest.mark.parametrize("headers", [{}, {"Retry-After": "soon"}, {"Retry-After": "nan"}])
def test_no_usable_retry_after_keeps_the_jittered_backoff(sentinel, headers):
    ok = [pd.DataFrame({"a": [1]})]
    sentinel.return_value.query_tables.side_effect = [_throttled(headers), ok]
    with (
        mock.patch.object(_batch, "_sleep", return_value=False) as sleep,
        mock.patch.object(_batch.random, "uniform", return_value=1.5) as uniform,
    ):
        snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=1))
    uniform.assert_called_once_with(0, 2.0)
    assert sleep.call_args.args[0] == 1.5


def test_retry_after_without_an_sdk_error_is_ignored():
    assert _batch._retry_after(QueryThrottledError("429")) is None


def test_retry_after_reads_kusto_responses_too():
    error = QueryThrottledError("ADX query failed: 429")
    error.__cause__ = Exception("kusto")
    error.__cause__.http_response = mock.Mock(headers={"Retry-After": "7"})
    assert _batch._retry_after(error) == 7.0


def test_retry_after_may_be_an_http_date():
    when = datetime.now(UTC) + timedelta(seconds=120)
    seconds = _batch._wait_seconds(format_datetime(when, usegmt=True))
    assert 118 <= seconds <= 120
    assert _batch._wait_seconds("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0  # in the past


def test_concurrency_halves_down_to_one(caplog):
    limiter = _batch._Concurrency(5)
    with caplog.at_level(logging.INFO, logger="security_notebook_tools"):
        for _ in range(4):
            limiter.throttled()
    assert limiter.limit == 1
    assert [r.getMessage() for r in caplog.records] == [
        "Throttled: running at most 2 windows at once, was 5",
        "Throttled: running at most 1 windows at once, was 2",
    ]


def test_a_throttled_window_lowers_how_many_run_at_once(sentinel, waits):
    window_count = 9
    barrier = threading.Barrier(4, timeout=10)  # windows 2-5 are in flight together
    reduced = threading.Event()  # set by the wait before the retry, after the limit fell
    lock = threading.Lock()
    state = {"now": 0, "peak_before": 0, "peak_after": 0}
    calls: dict[int, int] = {}

    def sleep(delay, stop):
        waits.append(delay)
        reduced.set()
        return False

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        n = _window_no(timespan)
        with lock:
            calls[n] = calls.get(n, 0) + 1
            first_call = calls[n] == 1
            state["now"] += 1
            if n < 6:
                state["peak_before"] = max(state["peak_before"], state["now"])
            else:
                state["peak_after"] = max(state["peak_after"], state["now"])
        try:
            if 2 <= n <= 5 and first_call:
                barrier.wait()
                if n == 2:
                    raise _throttled({"Retry-After": "1"})
                assert reduced.wait(10)  # windows 6+ may only start under the lower limit
            elif n >= 6:
                time.sleep(0.01)  # long enough to overlap with a neighbour, if one may
        finally:
            with lock:
                state["now"] -= 1
        return [pd.DataFrame({"a": [n]})]

    sentinel.return_value.query_tables.side_effect = query
    with mock.patch.object(_batch, "_sleep", side_effect=sleep):
        df = snt.exec_batch_query(
            FILTER, D0, D0 + timedelta(days=window_count), max_workers=4, cache=False
        )
    assert df["a"].tolist() == list(range(1, window_count + 1))
    assert state["peak_before"] == 4
    assert state["peak_after"] <= 2


def _slow_clock():
    """A clock that moves only when the test says so."""
    clock = mock.Mock(now=0.0)
    clock.side_effect = lambda: clock.now
    return clock


def _timing_out_above(clock, longest, cost):
    """A query that "runs" ``cost`` seconds, and times out on a window longer than ``longest``."""

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        clock.now += cost
        if timespan[1] - timespan[0] > longest:
            raise QueryTimeoutError("GatewayTimeout")
        return [pd.DataFrame({"a": [1]})]

    return query


def test_split_tree_stops_at_the_deadline_with_the_timeout_error(sentinel):
    clock = _slow_clock()
    # 4 days, 2 days, 1 day: 3 attempts of 400 s reach 4 x 300 s = 1200 s, before 1 hour is tried
    sentinel.return_value.query_tables.side_effect = _timing_out_above(
        clock, timedelta(0), cost=400
    )
    with (
        mock.patch.object(_batch, "_clock", clock),
        pytest.raises(QueryTimeoutError, match=r"window 1/1\.1\.1 ") as info,
    ):
        snt.exec_batch_query(
            FILTER,
            D0,
            D0 + timedelta(days=4),
            interval=timedelta(days=4),
            min_interval=timedelta(hours=1),
            timeout=300,
        )
    assert sentinel.return_value.query_tables.call_count == 3
    assert f"limit of {_batch.SPLIT_DEADLINE_FACTOR} x timeout (1200 s)" in str(info.value)
    assert not isinstance(info.value, _batch._WindowTimeout)
    assert isinstance(info.value.__cause__, _batch._WindowTimeout)


def test_split_deadline_only_stops_further_splitting(sentinel):
    clock = _slow_clock()
    # Only the 4-day window times out; its halves finish after the deadline, which is fine.
    sentinel.return_value.query_tables.side_effect = _timing_out_above(
        clock, timedelta(days=2), cost=450
    )
    with mock.patch.object(_batch, "_clock", clock):
        df = snt.exec_batch_query(
            FILTER,
            D0,
            D0 + timedelta(days=4),
            interval=timedelta(days=4),
            min_interval=timedelta(hours=1),
            timeout=300,
        )
    assert len(df) == 2
    assert clock.now > 4 * 300


def test_split_deadline_is_per_top_level_window(sentinel):
    clock = _slow_clock()
    sentinel.return_value.query_tables.side_effect = _timing_out_above(
        clock, timedelta(days=2), cost=450
    )
    with mock.patch.object(_batch, "_clock", clock):
        df = snt.exec_batch_query(
            FILTER,
            D0,
            D0 + timedelta(days=8),
            interval=timedelta(days=4),
            min_interval=timedelta(hours=1),
            timeout=300,
        )  # the second window times out after 1200 s, with a deadline of its own
    assert len(df) == 4  # a row per finished window: 2 halves of each
