from datetime import UTC, date, datetime, timedelta, timezone
from unittest import mock

import pytest

from security_notebook_tools import _sentinel
from security_notebook_tools._exceptions import ConfigurationError
from security_notebook_tools._tablepolicy import TablePolicy
from security_notebook_tools._timerange import (
    DEFAULT_TIMESPAN,
    _as_utc,
    has_time_filter,
    normalize_timespan,
    resolve_timespan,
    timespan_start,
    validate_timespan,
    validate_window_args,
)


@pytest.mark.parametrize(
    "kql",
    [
        "SigninLogs | where TimeGenerated > ago(7d)",
        "SigninLogs\n| where timegenerated between (datetime(2026-10-01) .. datetime(2026-10-02))",
        "SecurityEvent | filter Timestamp >= startofday(now())",
        "let start = ago(3d);\nSigninLogs | where TimeGenerated > start | take 10",
        "AuditLogs | where ActivityDateTime > ago(1h)",
        "SigninLogs | where UserPrincipalName == 'a' and TimeGenerated > ago(1d)",
        "T | join (U | where TimeGenerated > ago(1d)) on Id",
        "let lookback = ago(2d);\nAuditLogs | where ActivityDateTime > lookback",
        # A filter in one let counts for the whole query, as in the portal (see docs/api.md).
        "let recent = SigninLogs | where TimeGenerated > ago(7d);\nAuditLogs | join recent on Id",
    ],
)
def test_detects_time_filter(kql):
    assert has_time_filter(kql)


@pytest.mark.parametrize(
    "kql",
    [
        "SigninLogs | take 10",
        "SigninLogs | summarize count() by bin(TimeGenerated, 1h)",
        "SigninLogs | project TimeGenerated, UserPrincipalName",
        'SigninLogs | where Msg == "TimeGenerated > ago(1d)"',
        "SigninLogs | where Msg has 'ago(1d)'",
        "SigninLogs // | where TimeGenerated > ago(1d)\n| take 5",
        "SigninLogs | extend Age = ago(1d) | where ResultType == 0",
        "let users = dynamic(['a']);\nSigninLogs | where UserPrincipalName in (users)",
    ],
)
def test_no_time_filter(kql):
    assert not has_time_filter(kql)


def test_default_one_day_without_filter():
    assert resolve_timespan("SigninLogs | take 10", None) == DEFAULT_TIMESPAN == timedelta(days=1)


def test_set_in_query():
    assert resolve_timespan("SigninLogs | where TimeGenerated > ago(7d)", None) is None


def test_param_used_without_filter():
    span = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC))
    assert resolve_timespan("SigninLogs | take 10", span) == span


def test_param_and_filter_warns(caplog):
    span = timedelta(days=30)
    assert resolve_timespan("T | where TimeGenerated > ago(7d)", span) == span
    assert "narrower range wins" in caplog.text


A = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    "good",
    [
        None,
        timedelta(hours=1),
        (A, A + timedelta(days=1)),
        (A, timedelta(days=1)),
        (datetime(2026, 1, 1), A + timedelta(days=1)),  # naive start, aware end
        (A, datetime(2026, 1, 2)),  # aware start, naive end
        (datetime(2026, 1, 1), datetime(2026, 1, 2)),
    ],
)
def test_validate_timespan_accepts(good):
    assert validate_timespan(good) is None


@pytest.mark.parametrize(
    "bad",
    [
        timedelta(0),
        timedelta(days=-1),
        [A, A + timedelta(days=1)],
        "1d",
        86400,
        (A,),
        (A, A, A),
        (date(2026, 1, 1), date(2026, 1, 2)),
        (date(2026, 1, 1), timedelta(days=1)),
        (A, date(2026, 1, 2)),
        (A, timedelta(0)),
        (A, timedelta(days=-1)),
        (A, A),
        (A, A - timedelta(days=1)),
        (datetime(2026, 1, 2), A),  # naive start after aware end
        (A, "later"),
    ],
)
def test_validate_timespan_rejects(bad):
    with pytest.raises(ConfigurationError, match="timespan"):
        validate_timespan(bad)


def test_as_utc_treats_naive_as_utc():
    assert _as_utc(datetime(2026, 1, 1, 12)) == datetime(2026, 1, 1, 12, tzinfo=UTC)


def test_as_utc_leaves_aware_values_alone():
    plus2 = timezone(timedelta(hours=2))
    value = datetime(2026, 1, 1, 12, tzinfo=plus2)
    assert _as_utc(value) is value
    assert _as_utc(value) == datetime(2026, 1, 1, 10, tzinfo=UTC)


NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("timespan", "expected"),
    [
        (None, None),
        (timedelta(days=2), datetime(2026, 5, 30, 12, tzinfo=UTC)),
        ((A, timedelta(days=1)), A),
        ((A, A + timedelta(days=1)), A),
        ((datetime(2026, 1, 1), A + timedelta(days=1)), A),  # naive start is UTC
        (
            (datetime(2026, 1, 1, 2, tzinfo=timezone(timedelta(hours=2))), timedelta(days=1)),
            A,
        ),
    ],
)
def test_timespan_start(timespan, expected):
    assert timespan_start(timespan, NOW) == expected
    if expected is not None:
        assert timespan_start(timespan, NOW).tzinfo is not None


@pytest.mark.parametrize(
    ("start", "end"), [(A, None), (A, A), (timedelta(days=1), None), (timedelta(days=1), A)]
)
def test_validate_window_args_accepts(start, end):
    assert validate_window_args(start, end, timedelta(hours=1)) is None


@pytest.mark.parametrize(
    ("args", "name"),
    [
        (("2026-01-01", None, timedelta(hours=1)), "start"),
        ((None, None, timedelta(hours=1)), "start"),
        ((A, timedelta(days=1), timedelta(hours=1)), "end"),
        ((A, "x", timedelta(hours=1)), "end"),
        ((A, None, 3600), "interval"),
        ((A, None, None), "interval"),
    ],
)
def test_validate_window_args_rejects(args, name):
    with pytest.raises(ConfigurationError, match=f"{name} must be"):
        validate_window_args(*args)


RID = (
    "/subscriptions/22222222-2222-2222-2222-222222222222/resourceGroups/rg"
    "/providers/Microsoft.OperationalInsights/workspaces/sentinel-ws"
)


def _sentinel_client():
    with mock.patch.object(_sentinel, "LogsQueryClient"):
        client = _sentinel.SentinelClient(
            "11111111-1111-1111-1111-111111111111", credential=mock.Mock(), resource_id=RID
        )
    return client


@pytest.fixture
def retention_client():
    policy = TablePolicy(
        customer_id="11111111-1111-1111-1111-111111111111",
        tables={"syslog": ("Syslog", "Analytics")},
        retention={"syslog": (90, 365)},
    )
    with mock.patch.object(_sentinel, "get_policy", return_value=policy) as gp:
        client = _sentinel_client()
        client.get_policy = gp
        yield client


def test_warn_retention_warns_when_the_range_starts_before_retention(retention_client):
    with pytest.warns(UserWarning, match="Syslog") as record:
        retention_client.warn_retention("Syslog | take 1", timedelta(days=200))
    assert record[0].filename == __file__


@pytest.mark.parametrize("timespan", [None, timedelta(days=10)])
def test_warn_retention_is_quiet_within_retention_or_without_a_range(
    retention_client, timespan, recwarn
):
    retention_client.warn_retention("Syslog | take 1", timespan)
    assert len(recwarn) == 0


def test_warn_retention_never_raises_when_the_policy_fails(retention_client, recwarn):
    retention_client.get_policy.side_effect = RuntimeError("no ARM")
    retention_client.warn_retention("Syslog | take 1", timedelta(days=200))
    assert len(recwarn) == 0


def test_normalize_timespan_none_and_timedelta_pass_through():
    assert normalize_timespan(None) is None
    span = timedelta(hours=2)
    assert normalize_timespan(span) is span


def test_normalize_timespan_reads_naive_datetimes_as_utc():
    start, end = datetime(2026, 10, 1), datetime(2026, 10, 2)
    assert normalize_timespan((start, end)) == (start.replace(tzinfo=UTC), end.replace(tzinfo=UTC))


def test_normalize_timespan_keeps_a_timedelta_end():
    start = datetime(2026, 10, 1)
    out = normalize_timespan((start, timedelta(hours=1)))
    assert out == (start.replace(tzinfo=UTC), timedelta(hours=1))


def test_normalize_timespan_keeps_aware_datetimes_unchanged():
    zone = timezone(timedelta(hours=2))
    start, end = datetime(2026, 10, 1, tzinfo=zone), datetime(2026, 10, 2, tzinfo=UTC)
    out = normalize_timespan((start, end))
    assert out == (start, end)
    assert out[0].utcoffset() == timedelta(hours=2)


def test_normalize_timespan_equal_instants_compare_equal():
    naive = normalize_timespan((datetime(2026, 10, 1), datetime(2026, 10, 2)))
    aware = normalize_timespan(
        (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC))
    )
    assert naive == aware
