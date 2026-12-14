import contextlib
import logging
import time
import warnings
from datetime import UTC, date, datetime, timedelta
from unittest import mock

import pandas as pd
import pytest

import security_notebook_tools as snt
from security_notebook_tools import _query
from security_notebook_tools._auth import account_key
from security_notebook_tools._error_display import error_html
from security_notebook_tools._exceptions import ConfigurationError
from security_notebook_tools._tablepolicy import TablePolicy

PUBLIC = {
    "clear_cache",
    "compare_performance",
    "exec_batch_query",
    "exec_query",
    "exec_query_file",
    "exec_query_replace",
    "exec_query_runs",
    "display_dataframe",
    "display_dataframe_by",
    "display_dataframes",
    "merge_dataframe",
    "pivot_dataframe",
    "render_dataframe",
    "render_dataframes",
    "transpose_dataframe",
}


def test_public_surface():
    assert set(snt.__all__) == PUBLIC
    assert set(dir(snt)) == PUBLIC | {"__version__"}


RID = (
    "/subscriptions/22222222-2222-2222-2222-222222222222/resourceGroups/rg"
    "/providers/Microsoft.OperationalInsights/workspaces/sentinel-ws"
)


@pytest.fixture
def sentinel(monkeypatch):
    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("SENTINEL_SUBSCRIPTION_ID", "22222222-2222-2222-2222-222222222222")
    monkeypatch.setenv("SENTINEL_RESOURCE_GROUP", "rg")
    monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "sentinel-ws")
    with (
        mock.patch("security_notebook_tools._query.SentinelClient") as cls,
        mock.patch("security_notebook_tools._query.get_credential") as cred,
    ):
        cls.return_value.query_tables.return_value = [pd.DataFrame({"a": [1]}), pd.DataFrame()]
        yield cls, cred


@pytest.fixture
def adx(monkeypatch):
    monkeypatch.setenv("ADX_CLUSTER_URI", "https://env.kusto.windows.net")
    monkeypatch.setenv("ADX_DATABASE", "db1")
    with (
        mock.patch("security_notebook_tools._query.ADXClient") as cls,
        mock.patch("security_notebook_tools._query.get_credential") as cred,
    ):
        cls.return_value.query_tables.return_value = [pd.DataFrame({"a": [1]})]
        cls.return_value.show.return_value = pd.DataFrame({"t": ["x"]})
        yield cls, cred


def test_defaults_to_sentinel(sentinel, monkeypatch):
    cls, cred = sentinel
    monkeypatch.setenv("AZURE_TENANT_ID", "env-tenant")
    df = snt.exec_query("T")
    assert list(df.columns) == ["a"]
    cls.return_value.query_tables.assert_called_with(
        "T", timedelta(days=1), raise_on_partial=True, server_timeout=300
    )
    snt.exec_query("T | where TimeGenerated > ago(7d)")
    cls.return_value.query_tables.assert_called_with(
        "T | where TimeGenerated > ago(7d)", None, raise_on_partial=True, server_timeout=300
    )
    snt.exec_query("T", timedelta(days=7), timeout=60)
    cls.return_value.query_tables.assert_called_with(
        "T", timedelta(days=7), raise_on_partial=True, server_timeout=60
    )
    cls.assert_called_once_with(
        "11111111-1111-1111-1111-111111111111",
        cred.return_value,
        resource_id=RID,
        tenant_id="env-tenant",
    )  # client reused
    cred.assert_called_once_with("env-tenant")


def test_sentinel_missing_workspace(sentinel, monkeypatch):
    monkeypatch.delenv("SENTINEL_WORKSPACE_ID")
    with pytest.raises(ConfigurationError, match="SENTINEL_WORKSPACE_ID"):
        snt.exec_query("T")


@pytest.mark.parametrize(
    "var", ["SENTINEL_SUBSCRIPTION_ID", "SENTINEL_RESOURCE_GROUP", "SENTINEL_WORKSPACE_NAME"]
)
def test_sentinel_missing_or_invalid_resource_part(sentinel, monkeypatch, var):
    cls, _ = sentinel
    monkeypatch.delenv(var)
    with pytest.raises(ConfigurationError, match=var):
        snt.exec_query("T")
    monkeypatch.setenv(var, "a/b")
    with pytest.raises(ConfigurationError, match=f"Invalid .{var}"):
        snt.exec_query("T")
    cls.assert_not_called()


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("SENTINEL_SUBSCRIPTION_ID", "33333333-3333-3333-3333-333333333333"),
        ("SENTINEL_RESOURCE_GROUP", "other-rg"),
        ("SENTINEL_WORKSPACE_NAME", "other-ws"),
    ],
)
def test_sentinel_changed_resource_var_gets_new_client(sentinel, monkeypatch, var, value):
    cls, _ = sentinel
    snt.exec_query("T")
    monkeypatch.setenv(var, value)
    snt.exec_query("T")
    assert cls.call_count == 2


def _adx_options(call):
    return call.kwargs["properties"]


def test_adx_query_asks_for_untruncated_results_but_a_command_does_not(adx):
    cls, _ = adx
    snt.exec_query("T", target="adx")
    options = _adx_options(cls.return_value.query_tables.call_args)
    assert options["truncationmaxrecords"] == 10_000_000
    assert options["truncationmaxsize"] == 2 * 1024**3
    assert "notruncation" not in options
    snt.exec_query(".show tables", target="adx")
    assert set(_adx_options(cls.return_value.show.call_args)) == {"servertimeout"}


def test_adx_workspace_url_gets_the_same_options(adx, monkeypatch):
    cls, _ = adx
    monkeypatch.setenv("ADX_CLUSTER_URI", WORKSPACE_URL)
    monkeypatch.delenv("ADX_DATABASE")
    monkeypatch.setattr(_query, "_cleared_at", None)
    snt.exec_query("T", target="adx")
    assert set(_adx_options(cls.return_value.query_tables.call_args)) == {
        "servertimeout",
        "truncationmaxrecords",
        "truncationmaxsize",
        "query_results_cache_max_age",
    }


def test_adx_server_results_cache_never_predates_clear_cache(adx, monkeypatch):
    cls, _ = adx
    age = "query_results_cache_max_age"
    query_tables = cls.return_value.query_tables
    monkeypatch.setattr(_query, "_cleared_at", None)  # a new kernel
    snt.exec_query("A", target="adx")
    assert _adx_options(query_tables.call_args)[age] == timedelta(minutes=5)

    monkeypatch.setattr(_query, "_cleared_at", time.monotonic() - 90)
    snt.exec_query("B", target="adx")
    assert timedelta(seconds=90) <= _adx_options(query_tables.call_args)[age] < timedelta(minutes=2)

    snt.clear_cache()
    snt.exec_query("C", target="adx")
    assert age not in _adx_options(query_tables.call_args)


def test_adx_cache_false_skips_the_server_results_cache(adx, monkeypatch):
    cls, _ = adx
    monkeypatch.setattr(_query, "_cleared_at", None)
    snt.exec_query("T", target="adx", cache=False)
    options = _adx_options(cls.return_value.query_tables.call_args)
    assert "query_results_cache_max_age" not in options
    assert options["truncationmaxrecords"] == 10_000_000


def test_adx_query_and_command(adx, monkeypatch):
    cls, _ = adx
    assert list(snt.exec_query("T", target="adx").columns) == ["a"]
    args, kwargs = cls.return_value.query_tables.call_args
    assert args == ("T", "db1")
    assert kwargs["properties"]["servertimeout"] == timedelta(seconds=300)

    monkeypatch.setenv("ADX_DATABASE", "db2")  # read per call, not pinned by the cached client
    assert list(snt.exec_query("  .show tables", target="adx", timeout=30).columns) == ["t"]
    args, kwargs = cls.return_value.show.call_args
    assert args == ("  .show tables", "db2")
    assert kwargs["properties"]["servertimeout"] == timedelta(seconds=30)
    cls.assert_called_once_with(
        "https://env.kusto.windows.net", credential=mock.ANY, tenant_id=None
    )


def test_adx_missing_config(adx, monkeypatch):
    monkeypatch.delenv("ADX_DATABASE")
    with pytest.raises(ConfigurationError, match="ADX_DATABASE"):
        snt.exec_query("T", target="adx")
    monkeypatch.delenv("ADX_CLUSTER_URI")
    with pytest.raises(ConfigurationError, match="ADX_CLUSTER_URI"):
        snt.exec_query("T", target="adx")


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"kql": 5}, "kql must be a string"),
        ({"kql": None}, "kql must be a string"),
        ({"kql": "  \n"}, "blank"),
        ({"append": 5}, "append must be a string"),
        ({"append": "  "}, "append must not be blank"),
        ({"timeout": "60"}, "timeout"),
        ({"timeout": 1.5}, "timeout"),
        ({"timeout": True}, "timeout"),
        ({"timeout": float("nan")}, "timeout"),
        ({"timeout": -1}, "timeout"),
        ({"cache": 1}, "cache must be a bool"),
        ({"debug": "yes"}, "debug must be a bool"),
        ({"profile": "yes"}, "profile must be a bool"),
        ({"timespan": [datetime(2026, 1, 1), datetime(2026, 1, 2)]}, "timespan"),
        ({"timespan": timedelta(0)}, "timespan"),
        ({"timespan": (datetime(2026, 1, 1),)}, "timespan"),
        ({"timespan": "1d"}, "timespan"),
    ],
)
def test_exec_query_validation(sentinel, kwargs, match):
    cls, _ = sentinel
    args = {"kql": "T", **kwargs}
    with pytest.raises(ConfigurationError, match=match):
        snt.exec_query(**args)
    cls.return_value.query_tables.assert_not_called()


def test_invalid_arguments(adx):
    with pytest.raises(ConfigurationError, match="timespan"):
        snt.exec_query("T", timedelta(days=1), target="adx")
    with pytest.raises(ConfigurationError, match="timeout"):
        snt.exec_query("T", timeout=0)
    with pytest.raises(ConfigurationError, match="target"):
        snt.exec_query("T", target="splunk")


def test_adx_blocked_command_does_not_reach_service(monkeypatch):
    monkeypatch.setenv("ADX_CLUSTER_URI", "https://env.kusto.windows.net")
    monkeypatch.setenv("ADX_DATABASE", "db1")
    with (
        mock.patch("security_notebook_tools._adx.KustoClient") as kc,
        mock.patch("security_notebook_tools._adx.KustoConnectionStringBuilder"),
        mock.patch("security_notebook_tools._query.get_credential"),
    ):
        with pytest.raises(ConfigurationError, match=r"\.show"):
            snt.exec_query(".drop table X", target="adx")
        kc.return_value.execute_mgmt.assert_not_called()


def test_invalid_config_values(sentinel, adx, monkeypatch):
    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "not-a-guid")
    with pytest.raises(ConfigurationError, match="SENTINEL_WORKSPACE_ID"):
        snt.exec_query("T")
    monkeypatch.setenv("AZURE_TENANT_ID", "bad tenant")
    with pytest.raises(ConfigurationError, match="AZURE_TENANT_ID"):
        snt.exec_query("T", target="adx")
    monkeypatch.delenv("AZURE_TENANT_ID")
    monkeypatch.setenv("ADX_CLUSTER_URI", "http://env.kusto.windows.net")
    with pytest.raises(ConfigurationError, match="ADX_CLUSTER_URI"):
        snt.exec_query("T", target="adx")


# --- exec_batch_query ---------------------------------------------------------------------------


from security_notebook_tools._exceptions import QueryError  # noqa: E402

D0 = datetime(2026, 1, 1, tzinfo=UTC)
FILTER = "T | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"


def _sent_windows(cls):
    return [c.args[1] for c in cls.return_value.query_tables.call_args_list]


def test_batch_windows_and_prefix(sentinel):
    cls, _ = sentinel
    end = datetime(2026, 1, 3, 12, tzinfo=UTC)
    snt.exec_batch_query(FILTER, D0, end)
    calls = cls.return_value.query_tables.call_args_list
    assert _sent_windows(cls) == [
        (D0, datetime(2026, 1, 2, tzinfo=UTC)),
        (datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC)),
        (datetime(2026, 1, 3, tzinfo=UTC), end),  # clipped
    ]
    assert calls[0].args[0] == (
        'let BatchStart = datetime("2026-01-01T00:00:00.000000Z"); '
        'let BatchEnd = datetime("2026-01-02T00:00:00.000000Z");\n' + FILTER
    )
    assert all(c.kwargs == {"raise_on_partial": True, "server_timeout": 300} for c in calls)


def test_batch_timedelta_start_and_default_end(sentinel):
    cls, _ = sentinel
    fake_now = datetime(2026, 1, 10, 6, tzinfo=UTC)
    with mock.patch("security_notebook_tools._batch.datetime") as dt:
        dt.now.return_value = fake_now
        snt.exec_batch_query(FILTER, timedelta(hours=5), interval=timedelta(hours=2))
    # Relative to now: cut on the 2-hour grid from the epoch, first and last windows clipped.
    assert _sent_windows(cls) == [
        (datetime(2026, 1, 10, 1, tzinfo=UTC), datetime(2026, 1, 10, 2, tzinfo=UTC)),
        (datetime(2026, 1, 10, 2, tzinfo=UTC), datetime(2026, 1, 10, 4, tzinfo=UTC)),
        (datetime(2026, 1, 10, 4, tzinfo=UTC), fake_now),
    ]


def test_batch_timedelta_start_with_end_is_not_aligned(sentinel):
    cls, _ = sentinel
    end = datetime(2026, 1, 10, 6, tzinfo=UTC)
    snt.exec_batch_query(FILTER, timedelta(hours=5), end, interval=timedelta(hours=2))
    assert _sent_windows(cls) == [
        (datetime(2026, 1, 10, 1, tzinfo=UTC), datetime(2026, 1, 10, 3, tzinfo=UTC)),
        (datetime(2026, 1, 10, 3, tzinfo=UTC), datetime(2026, 1, 10, 5, tzinfo=UTC)),
        (datetime(2026, 1, 10, 5, tzinfo=UTC), end),
    ]


def test_batch_relative_rerun_reuses_all_but_the_edge_windows(sentinel):
    cls, _ = sentinel
    with mock.patch("security_notebook_tools._batch.datetime") as dt:
        dt.now.return_value = datetime(2026, 1, 10, 6, 15, 30, 123456, tzinfo=UTC)
        snt.exec_batch_query(FILTER, timedelta(days=30))
        assert _sdk_calls(cls) == 31  # 29 whole days plus the clipped first and last
        dt.now.return_value = datetime(2026, 1, 10, 6, 47, 2, 654321, tzinfo=UTC)
        snt.exec_batch_query(FILTER, timedelta(days=30))
    assert _sdk_calls(cls) == 33  # only the first and last windows ran again
    windows = _sent_windows(cls)
    assert windows[1] == (datetime(2025, 12, 12, tzinfo=UTC), datetime(2025, 12, 13, tzinfo=UTC))
    assert windows[-1] == (
        datetime(2026, 1, 10, tzinfo=UTC),
        datetime(2026, 1, 10, 6, 47, 2, 654321, tzinfo=UTC),
    )


def test_batch_relative_start_on_the_grid_has_no_sliver_window(sentinel):
    cls, _ = sentinel
    with mock.patch("security_notebook_tools._batch.datetime") as dt:
        dt.now.return_value = datetime(2026, 1, 3, tzinfo=UTC)
        snt.exec_batch_query(FILTER, timedelta(days=2))
    assert _sent_windows(cls) == [
        (D0, datetime(2026, 1, 2, tzinfo=UTC)),
        (datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC)),
    ]


def test_batch_naive_datetimes_are_utc(sentinel):
    cls, _ = sentinel
    snt.exec_batch_query(FILTER, datetime(2026, 1, 1), datetime(2026, 1, 2))
    assert _sent_windows(cls) == [(D0, datetime(2026, 1, 2, tzinfo=UTC))]


def test_batch_adx_sends_prefixed_windows(adx):
    cls, _ = adx
    kql = "T | where Timestamp >= BatchStart and Timestamp < BatchEnd"
    snt.exec_batch_query(kql, D0, D0 + timedelta(days=2), target="adx", timeout=60)
    calls = cls.return_value.query_tables.call_args_list
    assert len(calls) == 2
    assert (
        calls[1]
        .args[0]
        .startswith(
            'let BatchStart = datetime("2026-01-02T00:00:00.000000Z"); '
            'let BatchEnd = datetime("2026-01-03T00:00:00.000000Z");\n'
        )
    )


@pytest.fixture(params=["sentinel", "adx"])
def either(request, sentinel, adx):
    """(target, query_tables mock) for each target."""
    cls, _ = sentinel if request.param == "sentinel" else adx
    return request.param, cls.return_value.query_tables


_ACCEPTED = [
    "T | where x >= BatchStart and x < BatchEnd",
    "T | where BatchStart <= x and BatchEnd > x",
    "T | where x >= BatchStart and BatchEnd > x",
    "T | where BatchStart <= x and x < BatchEnd",
    "T | where x>=BatchStart and x<BatchEnd",
    "T | where x >= BatchStart | where x < BatchEnd",
    "T | where bin(x, 1h) >= BatchStart and (x < BatchEnd)",
    FILTER + " | extend WindowStart = BatchStart, WindowEnd = BatchEnd",
    FILTER + " | summarize n = count() by bin(x, 1h), W = bin(BatchStart, 1d)",
    FILTER + " | where d <= BatchEnd - BatchStart",
    FILTER + " // where x > BatchStart or x == BatchEnd",
    FILTER + " | where s == 'x <= BatchEnd'",
    "T | where ['x'] >= BatchStart and ['x'] < BatchEnd",
    "T | where (x >= BatchStart and x < BatchEnd) and isnotempty(y)",
    "T | where isnotempty(y) and ((x >= BatchStart) and x < BatchEnd)",
    "T | filter x >= BatchStart and x < BatchEnd",
    "union (A | where x >= BatchStart and x < BatchEnd), (B | where y == 1 or y == 2)",
    "let base = T | where x >= BatchStart and x < BatchEnd; base | where a == 1 or b == 2",
    "A | join (B | where x >= BatchStart and x < BatchEnd) on k",
]


@pytest.mark.parametrize("kql", _ACCEPTED)
def test_batch_filter_accepted(either, kql):
    target, query_tables = either
    snt.exec_batch_query(kql, D0, _days(2), target=target)
    assert query_tables.call_count == 2


_REJECTED = [
    ("T", "BatchStart"),
    ("T | where x >= BatchStart", "BatchEnd"),
    ("T | where x < BatchEnd", "BatchStart"),
    ("T | where BatchStart <= x", "BatchEnd"),
    ("T | where BatchEnd > x", "BatchStart"),
    ("T | where x > BatchStart and x < BatchEnd", r"`\.\.\. > BatchStart` is not allowed"),
    ("T | where x >= BatchStart and x <= BatchEnd", r"`\.\.\. <= BatchEnd` is not allowed"),
    ("T | where x == BatchStart and x < BatchEnd", r"`\.\.\. == BatchStart` is not allowed"),
    ("T | where x >= BatchStart and x != BatchEnd", r"`\.\.\. != BatchEnd` is not allowed"),
    ("T | where x >= BatchStart and x <> BatchEnd", r"`\.\.\. <> BatchEnd` is not allowed"),
    ("T | where x >= BatchEnd and x < BatchEnd", r"`\.\.\. >= BatchEnd` is not allowed"),
    ("T | where x < BatchStart and x < BatchEnd", r"`\.\.\. < BatchStart` is not allowed"),
    ("T | where BatchEnd >= x and x >= BatchStart", r"`BatchEnd >= \.\.\.` is not allowed"),
    ("T | where BatchStart < x and x < BatchEnd", r"`BatchStart < \.\.\.` is not allowed"),
    ("T | where BatchStart > x and x < BatchEnd", r"`BatchStart > \.\.\.` is not allowed"),
    ("T | where BatchEnd < x and x >= BatchStart", r"`BatchEnd < \.\.\.` is not allowed"),
    ("T | where BatchEnd == x and x >= BatchStart", r"`BatchEnd == \.\.\.` is not allowed"),
    ("T | where x between (BatchStart .. BatchEnd)", "`between` includes both ends"),
    ("T | where x !between (BatchStart .. BatchEnd)", "`between` includes both ends"),
    (FILTER + " | where x between (BatchStart .. 1d)", "`between` includes both ends"),
    ("let BatchStart = ago(1d); " + FILTER, "defines BatchStart itself"),
    ("let BatchEnd = now(); " + FILTER, "defines BatchEnd itself"),
    (FILTER + " | extend BatchEnd = now()", "defines BatchEnd itself"),
    ("let f = (BatchStart: datetime) { 1 }; " + FILTER, "defines BatchStart itself"),
    ("T // x >= BatchStart and x < BatchEnd", "BatchStart"),
    ("T | where s == 'x >= BatchStart and x < BatchEnd'", "BatchStart"),
    ('T | where s == "x >= BatchStart" and x < BatchEnd', "BatchStart"),
    ("T | where x >= BatchStart - 1h and x < BatchEnd", "BatchStart"),
    ("T | extend a = BatchStart, b = BatchEnd", "BatchStart"),
    ("T | extend ok = x >= BatchStart and x < BatchEnd", "counts only as a condition"),
    ("T | summarize countif(x >= BatchStart and x < BatchEnd)", "counts only as a condition"),
    ("T | where x >= BatchStart or x < BatchEnd", "counts only as a condition"),
    ("T | where y == 1 or (x >= BatchStart and x < BatchEnd)", "counts only as a condition"),
    ("T | where (x >= BatchStart and x < BatchEnd) or y == 1", "counts only as a condition"),
    ("T | where not(x >= BatchStart and x < BatchEnd)", "counts only as a condition"),
    ("T | where iff(y, x >= BatchStart and x < BatchEnd, true)", "counts only as a condition"),
    ("T | where x >= BatchStart | extend b = x < BatchEnd", "BatchEnd.*counts only"),
]


@pytest.mark.parametrize(("kql", "match"), _REJECTED)
def test_batch_filter_rejected(either, kql, match):
    target, query_tables = either
    with pytest.raises(ConfigurationError, match=match):
        snt.exec_batch_query(kql, D0, _days(2), target=target)
    query_tables.assert_not_called()


def test_batch_rejects_too_many_windows(either):
    target, query_tables = either
    with pytest.raises(ConfigurationError, match="525600 windows; the most is 10000"):
        snt.exec_batch_query(FILTER, D0, _days(365), interval=timedelta(minutes=1), target=target)
    query_tables.assert_not_called()


def test_batch_filter_error_shows_expected_form(either):
    target, _ = either
    with pytest.raises(ConfigurationError) as info:
        snt.exec_batch_query("T", D0, _days(2), target=target)
    assert "filter with `TimeGenerated >= BatchStart and TimeGenerated < BatchEnd`" in str(
        info.value
    )


def test_batch_adx_rejects_management_command(adx):
    cls, _ = adx
    with pytest.raises(ConfigurationError, match="Management commands"):
        snt.exec_batch_query(" .show tables", D0, D0 + timedelta(days=1), target="adx")
    cls.return_value.show.assert_not_called()


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"interval": timedelta(0)}, "interval"),
        ({"interval": timedelta(days=-1)}, "interval"),
        ({"timeout": 0}, "timeout"),
        ({"timeout": 1.5}, "timeout"),
        ({"timeout": True}, "timeout"),
        ({"interval": 86400}, "interval must be a timedelta"),
        ({"end": "2026-01-02"}, "end must be"),
        ({"end": date(2026, 1, 2)}, "end must be"),
        ({"cache": 0}, "cache must be a bool"),
        ({"debug": None}, "debug must be a bool"),
        ({"target": "other"}, "Unknown target"),
        ({"end": D0}, "before end"),
        ({"end": D0 - timedelta(days=1)}, "before end"),
    ],
)
def test_batch_validation(sentinel, kwargs, match):
    cls, _ = sentinel
    kwargs = {"end": D0 + timedelta(days=1), **kwargs}
    with pytest.raises(ConfigurationError, match=match):
        snt.exec_batch_query(FILTER, D0, **kwargs)
    cls.return_value.query_tables.assert_not_called()


@pytest.mark.parametrize(
    ("args", "match"),
    [
        ((5, D0), "kql must be a string"),
        (("  ", D0), "blank"),
        ((FILTER, "2026-01-01"), "start must be"),
        ((FILTER, date(2026, 1, 1)), "start must be"),
        ((FILTER, None), "start must be"),
    ],
)
def test_batch_argument_types(sentinel, args, match):
    cls, _ = sentinel
    with pytest.raises(ConfigurationError, match=match):
        snt.exec_batch_query(*args)
    cls.return_value.query_tables.assert_not_called()


def test_batch_timedelta_start_must_be_positive(sentinel):
    with pytest.raises(ConfigurationError, match="before end"):
        snt.exec_batch_query(FILTER, timedelta(0))


def test_batch_concat_order_types_and_index(sentinel):
    cls, _ = sentinel
    first = pd.DataFrame({"a": [1, 2]})
    first.attrs["kql_types"] = {"a": "long"}
    second = pd.DataFrame()
    third = pd.DataFrame({"a": [3], "b": ["x"]})
    third.attrs["kql_types"] = {"a": "long", "b": "string"}
    cls.return_value.query_tables.side_effect = [[first], [second], [third]]
    df = snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=3))
    assert df["a"].tolist() == [1, 2, 3]
    assert list(df.index) == [0, 1, 2]
    assert df.attrs["kql_types"] == {"a": "long", "b": "string"}


def test_batch_all_empty(sentinel):
    cls, _ = sentinel
    empty = pd.DataFrame({"a": pd.Series([], dtype="int64")})
    empty.attrs["kql_types"] = {"a": "long"}
    cls.return_value.query_tables.side_effect = [[empty], [pd.DataFrame()]]
    df = snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=2))
    assert df.empty
    assert list(df.columns) == ["a"]
    assert df.attrs["kql_types"] == {"a": "long"}
    cls.return_value.query_tables.side_effect = [[], []]
    assert snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=2)).empty


def test_batch_error_names_window(sentinel):
    cls, _ = sentinel
    boom = QueryError("bad things")
    cls.return_value.query_tables.side_effect = [[pd.DataFrame({"a": [1]})], boom]
    with pytest.raises(QueryError, match=r"window 2/3 .*2026-01-02.*bad things") as info:
        snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=3))
    assert info.value.__cause__ is boom
    assert cls.return_value.query_tables.call_count == 2  # fail fast


def test_batch_prefix_passes_cost_guard():
    from test_tablepolicy import _policy

    from security_notebook_tools._batch import _literal
    from security_notebook_tools._kql import reject_adx_constructs
    from security_notebook_tools._tablepolicy import check_sentinel_query

    prefix = f"let BatchStart = {_literal(D0)}; let BatchEnd = {_literal(D0)};\n"
    kql = prefix + "SigninLogs | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    check_sentinel_query(kql, _policy())
    reject_adx_constructs(kql)
    with pytest.raises(ConfigurationError):
        check_sentinel_query(prefix + "Aux_CL | take 1", _policy())


# --- exec_batch_query: parallel windows and throttling retries ----------------------------------

import errno  # noqa: E402
import threading  # noqa: E402

from security_notebook_tools import _batch  # noqa: E402
from security_notebook_tools._exceptions import (  # noqa: E402
    QueryConnectionError,
    QueryThrottledError,
    QueryTimeoutError,
    QueryTransientError,
)


def _window_no(timespan) -> int:
    """The 1-based window number of a (start, end) timespan sent by the batch."""
    return (timespan[0] - D0).days + 1


def _days(n):
    return D0 + timedelta(days=n)


@pytest.fixture
def backoff():
    """Patch the retry wait and jitter: no real sleeping, jitter is half the cap."""
    sleeps, caps = [], []

    def uniform(low, high):
        caps.append(high)
        return high / 2

    def fake_sleep(delay, stop):
        sleeps.append(delay)
        return False

    with (
        mock.patch.object(_batch, "_sleep", side_effect=fake_sleep),
        mock.patch.object(_batch, "random") as rnd,
    ):
        rnd.uniform.side_effect = uniform
        yield sleeps, caps


def test_batch_max_workers_is_never_exceeded(sentinel):
    cls, _ = sentinel
    lock = threading.Lock()
    barrier = threading.Barrier(3, timeout=10)  # proves 3 windows really run at once
    state = {"now": 0, "peak": 0}

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        if _window_no(timespan) > 1:  # window 1 runs alone, before the pool starts
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            barrier.wait()
            time.sleep(0.01)
            with lock:
                state["now"] -= 1
        return [pd.DataFrame({"a": [_window_no(timespan)]})]

    cls.return_value.query_tables.side_effect = query
    df = snt.exec_batch_query(FILTER, D0, _days(7), max_workers=3)
    assert state["peak"] == 3
    assert df["a"].tolist() == [1, 2, 3, 4, 5, 6, 7]


def test_batch_first_window_runs_alone_on_the_calling_thread(sentinel):
    cls, _ = sentinel
    events = []

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        n = _window_no(timespan)
        events.append(("start", n, threading.current_thread()))
        time.sleep(0.02)
        events.append(("end", n, threading.current_thread()))
        return [pd.DataFrame({"a": [n]})]

    cls.return_value.query_tables.side_effect = query
    snt.exec_batch_query(FILTER, D0, _days(5), max_workers=4)
    assert [e[:2] for e in events[:2]] == [("start", 1), ("end", 1)]
    assert events[0][2] is threading.main_thread() is events[1][2]
    assert {e[2] for e in events[2:]} != {threading.main_thread()}  # the rest ran in the pool


def test_batch_results_in_window_order_when_completion_is_reversed(sentinel):
    cls, _ = sentinel
    done = {n: threading.Event() for n in range(1, 5)}

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        n = _window_no(timespan)
        if n in (2, 3):  # finish after the window behind them
            assert done[n + 1].wait(10)
        done[n].set()
        return [pd.DataFrame({"a": [n]})]

    cls.return_value.query_tables.side_effect = query
    df = snt.exec_batch_query(FILTER, D0, _days(4), max_workers=3)
    assert df["a"].tolist() == [1, 2, 3, 4]
    assert df.index.tolist() == [0, 1, 2, 3]


def test_batch_default_is_sequential(sentinel):
    cls, _ = sentinel
    threads = set()

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        threads.add(threading.current_thread())
        return [pd.DataFrame({"a": [1]})]

    cls.return_value.query_tables.side_effect = query
    snt.exec_batch_query(FILTER, D0, _days(4))
    assert threads == {threading.main_thread()}


def test_batch_logs_max_workers(sentinel, caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    snt.exec_batch_query(FILTER, D0, _days(2), max_workers=2)
    assert any("max_workers=2" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("bad", [0, -1, 6, True, False, 1.5, "2", None])
def test_batch_max_workers_validation(sentinel, bad):
    cls, _ = sentinel
    with pytest.raises(ConfigurationError, match="max_workers"):
        snt.exec_batch_query(FILTER, D0, _days(2), max_workers=bad)
    cls.return_value.query_tables.assert_not_called()


@pytest.mark.parametrize("ok", [1, 2, 5])
def test_batch_max_workers_accepted(sentinel, ok):
    assert not snt.exec_batch_query(FILTER, D0, _days(3), max_workers=ok).empty


@pytest.mark.parametrize("workers", [1, 3])
def test_batch_throttled_window_is_retried(sentinel, backoff, caplog, workers):
    cls, _ = sentinel
    sleeps, caps = backoff
    throttled = []

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        n = _window_no(timespan)
        if n == 2 and len(throttled) < 2:
            throttled.append(n)
            raise QueryThrottledError("Sentinel query failed: slow down")
        return [pd.DataFrame({"a": [n]})]

    cls.return_value.query_tables.side_effect = query
    caplog.set_level(logging.WARNING, logger="security_notebook_tools")
    df = snt.exec_batch_query(FILTER, D0, _days(3), max_workers=workers)
    assert df["a"].tolist() == [1, 2, 3]
    assert caps == [2, 4]
    assert sleeps == [1.0, 2.0]  # jittered values, within each cap
    warnings_ = [r.getMessage() for r in caplog.records if "throttled" in r.getMessage()]
    assert len(warnings_) == 2
    assert "Batch 2/3 throttled; retrying in 1.0 s (attempt 1/4)" in warnings_[0]
    assert "(attempt 2/4)" in warnings_[1]


def test_batch_throttled_first_window_is_retried(sentinel, backoff):
    cls, _ = sentinel
    ok = [pd.DataFrame({"a": [1]})]
    cls.return_value.query_tables.side_effect = [QueryThrottledError("slow"), ok]
    assert snt.exec_batch_query(FILTER, D0, _days(1)).shape == (1, 1)
    assert backoff[0] == [1.0]


def test_batch_retries_are_exhausted(sentinel, backoff):
    cls, _ = sentinel
    sleeps, caps = backoff
    boom = QueryThrottledError("Sentinel query failed: 429")
    cls.return_value.query_tables.side_effect = boom
    with pytest.raises(QueryError, match=r"window 1/2 .*429") as info:
        snt.exec_batch_query(FILTER, D0, _days(2))
    assert info.value.__cause__ is boom
    assert caps == [2, 4, 8, 16]
    assert len(sleeps) == 4
    assert cls.return_value.query_tables.call_count == 5  # 1 try + 4 retries


def test_batch_connection_error_is_retried(sentinel, backoff, caplog):
    cls, _ = sentinel
    reset = ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")
    boom = QueryConnectionError("Sentinel query failed: could not reach the service: [Errno 104]")
    boom.__cause__ = reset
    ok = [pd.DataFrame({"a": [1]})]
    cls.return_value.query_tables.side_effect = [boom, ok]
    caplog.set_level(logging.WARNING, logger="security_notebook_tools")
    assert snt.exec_batch_query(FILTER, D0, _days(1)).shape == (1, 1)
    assert backoff[0] == [1.0]
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "Batch 1/1 failed with a transient error (connection reset by peer); retrying in 1.0 s"
        " (attempt 1/4)" in m
        for m in messages
    )


def test_batch_transient_error_is_retried_then_exhausted(sentinel, backoff):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = QueryTransientError("503")
    with pytest.raises(QueryError, match=r"window 1/1 .*failed after 4 retries: 503"):
        snt.exec_batch_query(FILTER, D0, _days(1))
    assert cls.return_value.query_tables.call_count == 5


def test_batch_backoff_is_capped(sentinel, backoff):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = QueryThrottledError("429")
    with (
        mock.patch.object(_batch, "_MAX_RETRIES", 7),
        pytest.raises(QueryError, match="window 1/1"),
    ):
        snt.exec_batch_query(FILTER, D0, _days(1))
    assert backoff[1] == [2, 4, 8, 16, 30, 30, 30]


def test_batch_other_errors_are_not_retried(sentinel, backoff):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = QueryError("syntax error")
    with pytest.raises(QueryError, match="syntax error"):
        snt.exec_batch_query(FILTER, D0, _days(3), max_workers=2)
    assert cls.return_value.query_tables.call_count == 1
    assert backoff[0] == []


def test_batch_first_window_failure_stops_before_the_pool(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = QueryError("bad")
    with pytest.raises(QueryError, match="window 1/6"):
        snt.exec_batch_query(FILTER, D0, _days(6), max_workers=5)
    assert cls.return_value.query_tables.call_count == 1


def test_batch_fail_fast_cancels_pending_and_raises_first_failure(sentinel):
    cls, _ = sentinel
    called = []
    release = threading.Event()

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        n = _window_no(timespan)
        called.append(n)
        if n == 3:
            raise QueryError("w3 failed")
        if n == 2:  # still running when 3 fails; the batch does not wait for it
            assert release.wait(10)
            raise QueryError("w2 failed")
        if n > 3:
            time.sleep(0.2)  # keeps a freed worker busy while the batch cancels the rest
        return [pd.DataFrame({"a": [n]})]

    cls.return_value.query_tables.side_effect = query
    try:
        with pytest.raises(QueryError, match=r"window 3/20 .*w3 failed") as info:
            snt.exec_batch_query(FILTER, D0, _days(20), max_workers=2)
    finally:
        release.set()
    assert isinstance(info.value.__cause__, QueryError)
    assert set(called) <= {1, 2, 3, 4}
    assert len(called) < 20


def test_batch_configuration_error_in_a_window_is_not_wrapped(sentinel):
    cls, _ = sentinel
    bad = ConfigurationError("no")

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        if _window_no(timespan) == 3:
            raise bad
        return [pd.DataFrame({"a": [1]})]

    cls.return_value.query_tables.side_effect = query
    with pytest.raises(ConfigurationError) as info:
        snt.exec_batch_query(FILTER, D0, _days(5), max_workers=3)
    assert info.value is bad


def test_batch_failure_interrupts_a_waiting_retry(sentinel):
    """A window waiting to retry gives up when another window fails; it does not sleep it out."""
    cls, _ = sentinel
    two_throttled = threading.Event()

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        n = _window_no(timespan)
        if n == 2:
            two_throttled.set()
            raise QueryThrottledError("429")
        if n == 3:
            assert two_throttled.wait(10)
            time.sleep(0.05)  # window 2 is now in its (30 s) backoff
            raise QueryError("w3 failed")
        return [pd.DataFrame({"a": [n]})]

    cls.return_value.query_tables.side_effect = query
    started = time.monotonic()
    with (
        mock.patch.object(_batch.random, "uniform", return_value=30.0),
        pytest.raises(QueryError, match=r"window 3/4 .*w3 failed"),
    ):
        snt.exec_batch_query(FILTER, D0, _days(4), max_workers=2)
    assert time.monotonic() - started < 10


def test_batch_keyboard_interrupt_propagates(sentinel):
    with (
        mock.patch.object(_batch, "wait", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        snt.exec_batch_query(FILTER, D0, _days(5), max_workers=3)


def test_batch_adx_throttling_is_retried(adx, backoff):
    cls, _ = adx
    ok = [pd.DataFrame({"a": [1]})]
    cls.return_value.query_tables.side_effect = [QueryThrottledError("ADX query failed: 429"), ok]
    kql = "T | where Timestamp >= BatchStart and Timestamp < BatchEnd"
    assert not snt.exec_batch_query(kql, D0, _days(1), target="adx").empty
    assert backoff[0] == [1.0]


# --- exec_batch_query: merge_on / agg_column / agg_func -----------------------------------------


def _win(users, counts, **types):
    df = pd.DataFrame({"User": users, "n": counts, "v": [float(c) for c in counts]})
    df.attrs["kql_types"] = {"User": "string", "n": "long", "v": "real", **types}
    return df


@pytest.fixture
def two_days(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = lambda *a, **k: [
        _win(["a", "b"], [1, 2])
        if len(cls.return_value.query_tables.call_args_list) == 1
        else _win(["b", "c"], [10, 20])
    ]
    return cls


@pytest.mark.parametrize("merge_on", ["User", ["User"], ("User",)])
@pytest.mark.parametrize("agg_column", ["n", ["n"]])
def test_batch_agg_sums_across_windows(two_days, merge_on, agg_column):
    df = snt.exec_batch_query(FILTER, D0, _days(2), merge_on=merge_on, agg_column=agg_column)
    assert list(df.columns) == ["User", "n"]
    assert df["User"].tolist() == ["a", "b", "c"]
    assert df["n"].tolist() == [1, 12, 20]
    assert list(df.index) == [0, 1, 2]
    assert df.attrs["kql_types"] == {"User": "string", "n": "long"}


def test_batch_agg_multiple_columns_and_func(two_days):
    df = snt.exec_batch_query(
        FILTER, D0, _days(2), merge_on="User", agg_column=["n", "v"], agg_func="max"
    )
    assert list(df.columns) == ["User", "n", "v"]
    assert df["n"].tolist() == [1, 10, 20]
    assert df["v"].tolist() == [1.0, 10.0, 20.0]
    assert df.attrs["kql_types"] == {"User": "string", "n": "long", "v": "real"}


def test_batch_agg_keeps_null_key(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = [
        [_win(["a", None], [1, 2])],
        [_win([None, "a"], [5, 7])],
    ]
    df = snt.exec_batch_query(FILTER, D0, _days(2), merge_on="User", agg_column="n")
    assert len(df) == 2
    assert df.loc[df["User"].isna(), "n"].item() == 7
    assert df.loc[df["User"] == "a", "n"].item() == 8


def test_batch_agg_callable(two_days):
    df = snt.exec_batch_query(
        FILTER, D0, _days(2), merge_on="User", agg_column="n", agg_func=lambda s: s.max() - s.min()
    )
    assert df["n"].tolist() == [0, 8, 0]
    assert "n" not in df.attrs["kql_types"]
    assert df.attrs["kql_types"]["User"] == "string"


@pytest.mark.parametrize(
    ("func", "expected"),
    [
        ("sum", "long"),
        ("count", "long"),
        ("nunique", "long"),
        ("mean", "real"),
        ("median", "real"),
        ("min", "long"),
        ("last", "long"),
        ("prod", None),
    ],
)
def test_batch_agg_kql_types(two_days, func, expected):
    df = snt.exec_batch_query(FILTER, D0, _days(2), merge_on="User", agg_column="n", agg_func=func)
    assert df.attrs["kql_types"].get("n") == expected


def test_batch_agg_logs(two_days, caplog):
    with caplog.at_level(logging.INFO, logger="security_notebook_tools.batch"):
        snt.exec_batch_query(FILTER, D0, _days(2), merge_on="User", agg_column="n")
    assert "Re-aggregated 4 rows into 3 by 1 key column(s) (sum of 1 column(s))" in caplog.text


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"merge_on": "User"}, "together"),
        ({"agg_column": "n"}, "together"),
        ({"agg_func": "sum"}, "needs merge_on"),
        ({"merge_on": [], "agg_column": "n"}, "merge_on must not be empty"),
        ({"merge_on": "User", "agg_column": []}, "agg_column must not be empty"),
        ({"merge_on": "", "agg_column": "n"}, "non-empty column names"),
        ({"merge_on": "User", "agg_column": ["n", 3]}, "non-empty column names"),
        ({"merge_on": ["User", "User"], "agg_column": "n"}, "repeat"),
        ({"merge_on": ["User", "n"], "agg_column": "n"}, "both"),
        ({"merge_on": "User", "agg_column": "n", "agg_func": ""}, "agg_func"),
        ({"merge_on": "User", "agg_column": "n", "agg_func": 3}, "agg_func"),
    ],
)
def test_batch_agg_validation_before_any_query(sentinel, kwargs, match):
    cls, _ = sentinel
    with pytest.raises(ConfigurationError, match=match):
        snt.exec_batch_query(FILTER, D0, _days(3), **kwargs)
    cls.return_value.query_tables.assert_not_called()


def test_batch_agg_missing_column_stops_after_first_window(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = lambda *a, **k: [_win(["a"], [1])]
    with pytest.raises(ConfigurationError, match=r"\['Nope'\].*available columns.*User"):
        snt.exec_batch_query(FILTER, D0, _days(6), max_workers=3, merge_on="Nope", agg_column="n")
    assert cls.return_value.query_tables.call_count == 1


def test_batch_agg_missing_column_found_after_merge(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = [[pd.DataFrame()], [_win(["a"], [1])]]
    with pytest.raises(ConfigurationError, match="Nope"):
        snt.exec_batch_query(FILTER, D0, _days(2), merge_on="Nope", agg_column="n")


def test_batch_agg_all_empty_is_returned_unaggregated(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = [[pd.DataFrame()], []]
    df = snt.exec_batch_query(FILTER, D0, _days(2), merge_on="User", agg_column="n")
    assert df.empty
    assert len(df.columns) == 0


def test_batch_agg_bad_function_is_wrapped(two_days):
    with pytest.raises(ConfigurationError, match="nonsense") as info:
        snt.exec_batch_query(
            FILTER, D0, _days(2), merge_on="User", agg_column="n", agg_func="nonsense"
        )
    assert info.value.__cause__ is not None


def test_batch_without_merge_on_is_unchanged(two_days):
    df = snt.exec_batch_query(FILTER, D0, _days(2))
    assert len(df) == 4
    assert list(df.columns) == ["User", "n", "v"]


# --- result cache -------------------------------------------------------------------------------


def _sdk_calls(cls):
    return cls.return_value.query_tables.call_count


def test_sentinel_second_call_hits_cache(sentinel, caplog):
    cls, _ = sentinel
    with caplog.at_level(logging.INFO, logger="security_notebook_tools.query"):
        snt.exec_query("T")
        assert "cached" not in caplog.text
        snt.exec_query("T")
    assert _sdk_calls(cls) == 1
    assert "Returning cached result" in caplog.text


def test_adx_query_and_show_hit_cache(adx):
    cls, _ = adx
    for kql in ("T", ".show tables"):
        snt.exec_query(kql, target="adx")
        snt.exec_query(kql, target="adx")
    assert cls.return_value.query_tables.call_count == 1
    assert cls.return_value.show.call_count == 1


@pytest.mark.parametrize("fixture", ["sentinel", "adx"])
def test_cache_false_bypasses_and_keeps_cache(fixture, request):
    cls, _ = request.getfixturevalue(fixture)
    kw = {"target": "adx"} if fixture == "adx" else {}
    snt.exec_query("T", **kw)
    snt.exec_query("T", cache=False, **kw)
    assert _sdk_calls(cls) == 2
    snt.exec_query("T", cache=False, **kw)
    assert _sdk_calls(cls) == 3
    snt.exec_query("T", **kw)  # the first result is still cached
    assert _sdk_calls(cls) == 3


def test_cache_false_skips_the_defensive_copy(sentinel):
    with mock.patch.object(snt._query, "_copies") as copies:
        snt.exec_query("T", cache=False)
    copies.assert_not_called()


def test_cache_false_does_not_store(sentinel):
    cls, _ = sentinel
    snt.exec_query("T", cache=False)
    snt.exec_query("T")
    assert _sdk_calls(cls) == 2


def test_clear_cache_forces_refetch(sentinel):
    cls, _ = sentinel
    snt.exec_query("T")
    snt.clear_cache()
    snt.exec_query("T")
    assert _sdk_calls(cls) == 2


def test_different_inputs_miss(sentinel, monkeypatch):
    cls, _ = sentinel
    snt.exec_query("T")
    snt.exec_query("T2")
    snt.exec_query("T", timedelta(days=2))
    snt.exec_query("T", timeout=60)
    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "33333333-3333-3333-3333-333333333333")
    monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "other")
    monkeypatch.setenv("SENTINEL_RESOURCE_GROUP", "rg")
    rid = RID.replace("sentinel-ws", "other")
    monkeypatch.setattr("security_notebook_tools._query.resolve_workspace_resource_id", lambda: rid)
    snt.exec_query("T")
    assert _sdk_calls(cls) == 5


def test_adx_different_database_and_cluster_miss(adx, monkeypatch):
    cls, _ = adx
    snt.exec_query("T", target="adx")
    monkeypatch.setenv("ADX_DATABASE", "db2")
    snt.exec_query("T", target="adx")
    monkeypatch.setenv("ADX_CLUSTER_URI", "https://other.kusto.windows.net")
    snt.exec_query("T", target="adx")
    assert cls.return_value.query_tables.call_count == 3


def test_mutating_result_does_not_change_cache(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.return_value[0].attrs["kql_types"] = {"a": "long"}
    first = snt.exec_query("T")
    first.loc[0, "a"] = 99
    first.attrs["kql_types"]["a"] = "string"
    second = snt.exec_query("T")
    assert second.loc[0, "a"] == 1
    assert second.attrs["kql_types"] == {"a": "long"}
    assert _sdk_calls(cls) == 1


def test_errors_are_not_cached(sentinel):
    cls, _ = sentinel
    ok = cls.return_value.query_tables.return_value
    cls.return_value.query_tables.side_effect = [QueryError("boom"), ok]
    with pytest.raises(QueryError):
        snt.exec_query("T")
    assert snt.exec_query("T").loc[0, "a"] == 1
    assert _sdk_calls(cls) == 2


def test_partial_results_are_not_cached_and_warn(monkeypatch):
    import warnings

    from azure.monitor.query import LogsQueryPartialResult, LogsTable

    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("SENTINEL_SUBSCRIPTION_ID", "22222222-2222-2222-2222-222222222222")
    monkeypatch.setenv("SENTINEL_RESOURCE_GROUP", "rg")
    monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "sentinel-ws")
    table = LogsTable(name="T", columns=["a"], columns_types=["long"], rows=[[1]])
    with (
        mock.patch("security_notebook_tools._query.get_credential"),
        mock.patch("security_notebook_tools._sentinel.LogsQueryClient") as sdk,
        mock.patch("security_notebook_tools._sentinel.get_policy"),
        mock.patch("security_notebook_tools._sentinel.check_sentinel_query"),
    ):
        sdk.return_value.query_workspace.return_value = LogsQueryPartialResult(
            partial_data=[table], partial_error="boom"
        )
        for _ in range(2):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                df = snt.exec_query("T")
            assert [str(w.message) for w in caught if "partial" in str(w.message)] == [
                "Sentinel query returned partial results: boom"
            ]
            assert df.loc[0, "a"] == 1
            assert df.attrs["kql_types"] == {"a": "long"}
        assert sdk.return_value.query_workspace.call_count == 2
        # Under the default filter a repeat from another line is still shown, and every
        # warning points at the caller rather than a package frame.
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("default")
            snt.exec_query("T")
            snt.exec_query("T")
        partial = [w for w in caught if "partial" in str(w.message)]
        assert len(partial) == 2
        assert {w.filename for w in partial} == {__file__}


def test_batch_rerun_reuses_succeeded_windows(sentinel):
    cls, _ = sentinel
    ok = cls.return_value.query_tables.return_value
    cls.return_value.query_tables.side_effect = [ok, QueryError("boom"), ok, ok, ok]
    with pytest.raises(QueryError, match="window 2/2"):
        snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=2))
    assert _sdk_calls(cls) == 2
    snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=2))
    assert _sdk_calls(cls) == 3  # only the failed window ran again
    snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=2), cache=False)
    assert _sdk_calls(cls) == 5


def test_batch_unexpected_error_is_wrapped_logged_and_not_retried(sentinel, backoff, caplog):
    cls, _ = sentinel
    boom = RuntimeError("boom")
    cls.return_value.query_tables.side_effect = boom
    caplog.set_level(logging.ERROR, logger="security_notebook_tools")
    with pytest.raises(QueryError, match=r"window 1/2 .*unexpected RuntimeError: boom") as ei:
        snt.exec_batch_query(FILTER, D0, _days(2))
    assert ei.value.__cause__ is boom
    assert "Unknown error" in error_html(ei.value)
    assert cls.return_value.query_tables.call_count == 1
    assert backoff[0] == []
    records = [r for r in caplog.records if r.exc_info]
    assert records[0].exc_info[1] is boom
    assert "Batch window 1/2" in records[0].getMessage()


def test_batch_configuration_error_passes_through_unchanged(sentinel, backoff):
    cls, _ = sentinel
    config = ConfigurationError("cost guard")
    cls.return_value.query_tables.side_effect = config
    with pytest.raises(ConfigurationError) as ei:
        snt.exec_batch_query(FILTER, D0, _days(2))
    assert ei.value is config


# --- exec_batch_query: timeouts and late connection resets --------------------------------------


class FakeClock:
    """A clock the test moves forward by hand: queries "run" for as long as the test says."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    fake = FakeClock()
    with mock.patch.object(_batch, "_clock", fake):
        yield fake


def _reset(message="Sentinel query failed: could not reach the service: [Errno 104]"):
    error = QueryConnectionError(message)
    error.__cause__ = ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")
    return error


def test_batch_late_connection_reset_is_a_timeout_and_not_retried(sentinel, backoff, clock, caplog):
    cls, _ = sentinel
    reset = _reset()

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        clock.now += 270
        raise reset

    cls.return_value.query_tables.side_effect = query
    caplog.set_level(logging.WARNING, logger="security_notebook_tools")
    with pytest.raises(
        QueryTimeoutError, match=r"window 1/2 .*ran 270 s before the connection"
    ) as ei:
        snt.exec_batch_query(FILTER, D0, _days(2))
    message = str(ei.value)
    assert "smaller `interval`" in message
    assert "`min_interval`" in message
    assert "raise `timeout`" in message
    assert ei.value.__cause__ is reset
    assert isinstance(ei.value, QueryError)
    assert not isinstance(ei.value, QueryTransientError)
    assert cls.return_value.query_tables.call_count == 1
    assert backoff[0] == []  # nothing was waited for
    warnings_ = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("Batch 1/2 was cut off after 270 s" in m and "not retried" in m for m in warnings_)
    assert not any("retrying" in m for m in warnings_)


def test_batch_early_connection_reset_is_still_retried(sentinel, backoff, clock):
    cls, _ = sentinel
    ok = [pd.DataFrame({"a": [1]})]
    calls = []

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        calls.append(1)
        clock.now += 5
        if len(calls) == 1:
            raise _reset()
        return ok

    cls.return_value.query_tables.side_effect = query
    assert snt.exec_batch_query(FILTER, D0, _days(1)).shape == (1, 1)
    assert len(calls) == 2
    assert backoff[0] == [1.0]


def test_batch_late_reset_threshold_is_half_of_timeout(sentinel, backoff, clock):
    assert _batch._LATE_RESET_FRACTION == 0.5
    cls, _ = sentinel
    ok = [pd.DataFrame({"a": [1]})]
    ran = {"for": 149.9}

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        clock.now += ran["for"]
        if cls.return_value.query_tables.call_count == 1:
            raise _reset()
        return ok

    cls.return_value.query_tables.side_effect = query
    snt.exec_batch_query(FILTER, D0, _days(1), timeout=300)  # 149.9 s < 150 s: retried
    assert cls.return_value.query_tables.call_count == 2
    cls.return_value.query_tables.reset_mock()
    ran["for"] = 150
    with pytest.raises(QueryTimeoutError):
        snt.exec_batch_query(FILTER, D0, _days(1), timeout=300, cache=False)
    assert cls.return_value.query_tables.call_count == 1  # exactly half: not retried


def test_batch_late_reset_threshold_follows_the_timeout_argument(sentinel, backoff, clock):
    cls, _ = sentinel

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        clock.now += 40
        raise _reset()

    cls.return_value.query_tables.side_effect = query
    with pytest.raises(QueryTimeoutError):
        snt.exec_batch_query(FILTER, D0, _days(1), timeout=60)  # 40 s >= 30 s
    assert cls.return_value.query_tables.call_count == 1
    cls.return_value.query_tables.reset_mock()
    with pytest.raises(QueryError, match="after 4 retries") as ei:
        snt.exec_batch_query(FILTER, D0, _days(1), timeout=100)  # 40 s < 50 s: retried
    assert not isinstance(ei.value, QueryTimeoutError)
    assert cls.return_value.query_tables.call_count == 5


def test_batch_reset_after_an_early_retry_can_still_be_late(sentinel, backoff, clock):
    cls, _ = sentinel
    durations = iter([2, 280])

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        clock.now += next(durations)
        raise _reset()

    cls.return_value.query_tables.side_effect = query
    with pytest.raises(QueryTimeoutError, match="ran 280 s"):
        snt.exec_batch_query(FILTER, D0, _days(1))
    assert cls.return_value.query_tables.call_count == 2
    assert backoff[0] == [1.0]


@pytest.mark.parametrize("workers", [1, 3])
def test_batch_late_reset_in_a_later_window_stops_the_batch(sentinel, backoff, clock, workers):
    cls, _ = sentinel

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        if _window_no(timespan) == 3:
            clock.now += 270
            raise _reset()
        return [pd.DataFrame({"a": [1]})]

    cls.return_value.query_tables.side_effect = query
    with pytest.raises(QueryTimeoutError, match="window 3/4"):
        snt.exec_batch_query(FILTER, D0, _days(4), max_workers=workers)
    assert backoff[0] == []


def test_batch_timeout_error_is_not_retried_and_names_the_window(sentinel, backoff):
    cls, _ = sentinel
    boom = QueryTimeoutError("Sentinel query failed: GatewayTimeout (set `min_interval`)")
    cls.return_value.query_tables.side_effect = [[pd.DataFrame({"a": [1]})], boom]
    with pytest.raises(QueryTimeoutError, match=r"window 2/3 .*2026-01-02.*GatewayTimeout") as ei:
        snt.exec_batch_query(FILTER, D0, _days(3))
    assert ei.value.__cause__ is boom
    assert isinstance(ei.value, QueryError)
    assert cls.return_value.query_tables.call_count == 2
    assert backoff[0] == []


# --- exec_batch_query: min_interval splits windows that time out -------------------------------

HOUR = timedelta(hours=1)


def _hourly_rows(timespan):
    """The hours (since D0) that start inside the window, so any split has the same rows."""
    start, end = timespan
    first = -(-(start - D0) // HOUR)  # ceiling
    last = -(-(end - D0) // HOUR)
    df = pd.DataFrame({"h": list(range(first, last))})
    df.attrs["kql_types"] = {"h": "long"}
    return df


def _slow_over(limit, seen=None):
    """A query_tables fake: a window longer than ``limit`` times out, the rest returns rows."""

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        if seen is not None:
            seen.append((timespan, kql))
        if timespan[1] - timespan[0] > limit:
            raise QueryTimeoutError("Sentinel query failed: GatewayTimeout (ADX query timed out)")
        return [_hourly_rows(timespan)]

    return query


def _unsplit(cls, days, **kwargs):
    """The reference result: the same rows from a service that never times out."""
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(days=999))
    return snt.exec_batch_query(FILTER, D0, _days(days), cache=False, **kwargs)


@pytest.mark.parametrize("workers", [1, 3])
def test_batch_min_interval_splits_a_timed_out_window_and_matches_the_unsplit_result(
    sentinel, workers
):
    cls, _ = sentinel
    expected = _unsplit(cls, 8, interval=timedelta(days=4), max_workers=workers)
    seen = []
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(days=1), seen)
    df = snt.exec_batch_query(
        FILTER,
        D0,
        _days(8),
        interval=timedelta(days=4),
        min_interval=timedelta(hours=6),
        max_workers=workers,
        cache=False,
    )
    pd.testing.assert_frame_equal(df, expected)
    assert df["h"].tolist() == list(range(8 * 24))
    assert df.attrs["kql_types"] == {"h": "long"}
    assert list(df.index) == list(range(8 * 24))
    spans = sorted((span[1] - span[0] for span, _ in seen), reverse=True)
    assert spans[0] == timedelta(days=4)
    assert spans[-1] == timedelta(days=1)
    assert len(seen) == 2 * (1 + 2 + 4)  # two 4-day windows, each tried as 4d, 2d, 2d, 1d x 4


def test_batch_min_interval_halves_run_in_time_order_with_their_own_bounds(sentinel):
    cls, _ = sentinel
    seen = []
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(days=1), seen)
    snt.exec_batch_query(
        FILTER, D0, _days(2), interval=timedelta(days=2), min_interval=timedelta(hours=12)
    )
    assert [span for span, _ in seen] == [
        (D0, _days(2)),  # times out
        (D0, _days(1)),  # first half
        (_days(1), _days(2)),  # second half
    ]
    for (start, end), kql in seen:
        assert kql.startswith(
            f'let BatchStart = datetime("{start:%Y-%m-%dT%H:%M:%S.%fZ}"); '
            f'let BatchEnd = datetime("{end:%Y-%m-%dT%H:%M:%S.%fZ}");\n'
        )
        assert kql.endswith(FILTER)


def test_batch_min_interval_uneven_window_splits_at_the_middle_without_a_gap(sentinel):
    cls, _ = sentinel
    seen = []
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(hours=5), seen)
    end = D0 + timedelta(hours=9)  # the last window is clipped to 9 h
    df = snt.exec_batch_query(
        FILTER, D0, end, interval=timedelta(hours=9), min_interval=timedelta(hours=1), cache=False
    )
    assert df["h"].tolist() == list(range(9))
    spans = [span for span, _ in seen]
    assert spans[0] == (D0, end)
    assert spans[1][1] == spans[2][0]  # the halves share the middle: no gap, no overlap
    assert spans[1][0] == D0
    assert spans[2][1] == end


def test_batch_min_interval_stops_at_the_minimum_and_names_the_smallest_window(sentinel, caplog):
    cls, _ = sentinel
    seen = []
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(0), seen)
    caplog.set_level(logging.WARNING, logger="security_notebook_tools")
    with pytest.raises(QueryTimeoutError, match=r"window 1/1\.1\.1 \(2026-01-01") as ei:
        snt.exec_batch_query(
            FILTER, D0, _days(4), interval=timedelta(days=4), min_interval=timedelta(days=1)
        )
    message = str(ei.value)
    assert "smallest window tried was 1 day, 0:00:00" in message
    assert "min_interval=1 day, 0:00:00" in message
    assert "Use a smaller `min_interval` or raise `timeout`" in message
    assert "set `min_interval`" not in message  # the inner hint would contradict the user
    assert "use a smaller `interval`" not in message
    inner = ei.value.__cause__.__cause__  # _WindowTimeout, then the service's error
    assert "GatewayTimeout" in str(inner)
    assert isinstance(ei.value, QueryError)
    # 4 days -> 2 days -> 1 day; the first half failed, so the second was never tried
    assert [span[1] - span[0] for span, _ in seen] == [timedelta(days=d) for d in (4, 2, 1)]
    assert [m for m in (r.getMessage() for r in caplog.records) if "cannot be split" in m]


def test_batch_min_interval_equal_to_interval_never_splits(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(0))
    with pytest.raises(QueryTimeoutError, match="smallest window tried was 1 day"):
        snt.exec_batch_query(FILTER, D0, _days(2), min_interval=timedelta(days=1))
    assert cls.return_value.query_tables.call_count == 1


def test_batch_without_min_interval_a_timeout_fails_the_batch_as_before(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(0))
    with pytest.raises(QueryTimeoutError, match=r"window 1/2 \(2026-01-01.*GatewayTimeout") as ei:
        snt.exec_batch_query(FILTER, D0, _days(2))
    assert "smallest window" not in str(ei.value)
    assert cls.return_value.query_tables.call_count == 1


def test_batch_min_interval_logs_each_split_without_kql(sentinel, caplog):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(days=1))
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    snt.exec_batch_query(
        FILTER, D0, _days(4), interval=timedelta(days=4), min_interval=timedelta(days=1)
    )
    splits = [r for r in caplog.records if "splitting it into two" in r.getMessage()]
    assert [r.levelno for r in splits] == [logging.WARNING] * 3  # 4d, then each 2d half
    first = splits[0].getMessage()
    assert "Batch 1/1 (2026-01-01 00:00:00+00:00 to 2026-01-05 00:00:00+00:00)" in first
    assert "timed out after" in first
    assert "two windows of 2 days, 0:00:00" in first
    assert "Batch 1/1.1 " in splits[1].getMessage()
    assert "Batch 1/1.2 " in splits[2].getMessage()
    assert not any("TimeGenerated" in r.getMessage() for r in caplog.records)
    assert not any("BatchStart" in r.getMessage() for r in caplog.records)


def test_batch_min_interval_late_connection_reset_splits_too(sentinel, backoff, clock):
    cls, _ = sentinel

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        if timespan[1] - timespan[0] > timedelta(days=1):
            clock.now += 270
            raise _reset()
        return [_hourly_rows(timespan)]

    cls.return_value.query_tables.side_effect = query
    df = snt.exec_batch_query(
        FILTER, D0, _days(2), interval=timedelta(days=2), min_interval=timedelta(days=1)
    )
    assert df["h"].tolist() == list(range(48))
    assert backoff[0] == []  # the late reset was not retried, it was split


def test_batch_min_interval_early_reset_is_retried_not_split(sentinel, backoff, clock):
    cls, _ = sentinel
    seen = []
    ok = [_hourly_rows((D0, _days(1)))]

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        seen.append(timespan)
        if len(seen) == 1:
            clock.now += 3
            raise _reset()
        return ok

    cls.return_value.query_tables.side_effect = query
    snt.exec_batch_query(FILTER, D0, _days(1), min_interval=timedelta(hours=1))
    assert seen == [(D0, _days(1)), (D0, _days(1))]  # same window again after the backoff
    assert backoff[0] == [1.0]


def test_batch_min_interval_other_errors_are_not_split(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = QueryError("syntax error")
    with pytest.raises(QueryError, match="syntax error") as ei:
        snt.exec_batch_query(FILTER, D0, _days(2), min_interval=timedelta(hours=1))
    assert not isinstance(ei.value, QueryTimeoutError)
    assert cls.return_value.query_tables.call_count == 1


def test_batch_min_interval_error_in_a_half_names_that_half(sentinel):
    cls, _ = sentinel

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        if timespan[1] - timespan[0] > timedelta(days=1):
            raise QueryTimeoutError("slow")
        if timespan[0] >= _days(1):
            raise QueryError("boom")
        return [_hourly_rows(timespan)]

    cls.return_value.query_tables.side_effect = query
    with pytest.raises(QueryError, match=r"window 1/1\.2 \(2026-01-02.*boom") as ei:
        snt.exec_batch_query(
            FILTER, D0, _days(2), interval=timedelta(days=2), min_interval=timedelta(hours=6)
        )
    assert not isinstance(ei.value, QueryTimeoutError)


def test_batch_min_interval_a_half_is_retried_when_throttled(sentinel, backoff):
    cls, _ = sentinel
    calls = []

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        calls.append(timespan)
        if timespan[1] - timespan[0] > timedelta(days=1):
            raise QueryTimeoutError("slow")
        if timespan[0] == _days(1) and calls.count(timespan) == 1:
            raise QueryThrottledError("429")
        return [_hourly_rows(timespan)]

    cls.return_value.query_tables.side_effect = query
    df = snt.exec_batch_query(
        FILTER, D0, _days(2), interval=timedelta(days=2), min_interval=timedelta(days=1)
    )
    assert df["h"].tolist() == list(range(48))
    assert backoff[0] == [1.0]


def test_batch_min_interval_stop_is_honoured_between_halves(sentinel):
    stop = threading.Event()
    seen = []

    def attempt(label, bounds, *args):
        seen.append(label)
        if label == "1/1":
            raise _batch._WindowTimeout("slow", 100.0)
        stop.set()  # another window failed while the first half ran
        return pd.DataFrame({"h": [1]})

    with (
        mock.patch.object(_batch, "_attempt_window", side_effect=attempt),
        pytest.raises(_batch._Stopped),
    ):
        _batch._run_or_split(
            "1/1",
            (D0, _days(2)),
            FILTER,
            "sentinel",
            300,
            True,
            stop,
            min_interval=timedelta(hours=1),
        )
    assert seen == ["1/1", "1/1.1"]  # the second half never started


def test_batch_min_interval_stop_set_before_the_first_half(sentinel):
    stop = threading.Event()
    stop.set()
    with (
        mock.patch.object(_batch, "_attempt_window", side_effect=_batch._WindowTimeout("x", 1.0)),
        pytest.raises(_batch._Stopped),
    ):
        _batch._run_or_split(
            "1/1", (D0, _days(2)), FILTER, "sentinel", 300, True, stop, timedelta(hours=1)
        )


def test_batch_min_interval_parallel_failure_of_one_window_stops_the_others(sentinel):
    cls, _ = sentinel

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        if timespan[0] == D0 and timespan[1] - timespan[0] > timedelta(days=1):
            return [_hourly_rows(timespan)]
        if timespan[1] - timespan[0] > timedelta(days=1):
            raise QueryTimeoutError("slow")
        if timespan[0] == _days(2):
            raise QueryError("boom")
        return [_hourly_rows(timespan)]

    cls.return_value.query_tables.side_effect = query
    with pytest.raises(QueryError, match="boom"):
        snt.exec_batch_query(
            FILTER,
            D0,
            _days(8),
            interval=timedelta(days=2),
            min_interval=timedelta(days=1),
            max_workers=3,
        )


def test_batch_min_interval_halves_with_no_rows_and_mixed_types(sentinel):
    cls, _ = sentinel
    first = pd.DataFrame({"a": [1]})
    first.attrs["kql_types"] = {"a": "long"}
    second = pd.DataFrame({"a": [2], "b": ["x"]})
    second.attrs["kql_types"] = {"a": "long", "b": "string"}
    cls.return_value.query_tables.side_effect = [
        QueryTimeoutError("slow"),
        [pd.DataFrame()],
        [second],
        [first],
    ]
    df = snt.exec_batch_query(
        FILTER, D0, _days(2), interval=timedelta(days=2), min_interval=timedelta(days=1)
    )
    assert df["a"].tolist() == [2]
    assert df.attrs["kql_types"] == {"a": "long", "b": "string"}
    # all windows empty: still the first (empty) frame, as for an unsplit batch
    cls.return_value.query_tables.side_effect = [QueryTimeoutError("slow"), [], []]
    assert snt.exec_batch_query(
        FILTER,
        D0,
        _days(2),
        interval=timedelta(days=2),
        min_interval=timedelta(days=1),
        cache=False,
    ).empty


def test_batch_min_interval_halves_are_cached_like_windows(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(days=1))
    args = (FILTER, D0, _days(2))
    kwargs = {"interval": timedelta(days=2), "min_interval": timedelta(days=1)}
    df = snt.exec_batch_query(*args, **kwargs)
    assert cls.return_value.query_tables.call_count == 3  # timed out, then two halves
    again = snt.exec_batch_query(*args, **kwargs)
    # The window that timed out is remembered: it is not tried whole (and not waited for) again.
    assert cls.return_value.query_tables.call_count == 3
    pd.testing.assert_frame_equal(again, df)


def test_batch_a_rerun_goes_straight_to_the_halves_of_a_timed_out_window(sentinel, caplog):
    cls, _ = sentinel
    seen = []
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(days=1), seen)
    kwargs = {"interval": timedelta(days=2), "min_interval": timedelta(days=1)}
    with pytest.raises(QueryTimeoutError):  # no min_interval: the timeout is only remembered
        snt.exec_batch_query(FILTER, D0, _days(2), interval=timedelta(days=2))
    assert [span for span, _ in seen] == [(D0, _days(2))]
    seen.clear()
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    df = snt.exec_batch_query(FILTER, D0, _days(2), **kwargs)
    assert [span for span, _ in seen] == [(D0, _days(1)), (_days(1), _days(2))]
    assert df["h"].tolist() == list(range(48))
    messages = [r.getMessage() for r in caplog.records]
    assert any("in an earlier run; splitting it without trying it whole" in m for m in messages)
    assert any("splitting it into two windows" in m for m in messages)


def test_batch_timed_out_windows_are_only_remembered_for_the_same_query_and_timeout(sentinel):
    cls, _ = sentinel
    seen = []
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(days=1), seen)
    kwargs = {"interval": timedelta(days=2), "min_interval": timedelta(days=1)}
    snt.exec_batch_query(FILTER, D0, _days(2), **kwargs)
    seen.clear()
    snt.exec_batch_query(FILTER, D0, _days(2), timeout=200, **kwargs)  # other timeout
    assert (D0, _days(2)) in [span for span, _ in seen]
    seen.clear()
    snt.exec_batch_query(FILTER + " | take 5", D0, _days(2), **kwargs)  # other query
    assert (D0, _days(2)) in [span for span, _ in seen]
    seen.clear()
    snt.exec_batch_query(FILTER, D0, _days(2), **kwargs)
    assert (D0, _days(2)) not in [span for span, _ in seen]


def test_batch_cache_false_neither_remembers_nor_consults_timed_out_windows(sentinel):
    cls, _ = sentinel
    seen = []
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(days=1), seen)
    kwargs = {"interval": timedelta(days=2), "min_interval": timedelta(days=1)}
    snt.exec_batch_query(FILTER, D0, _days(2), cache=False, **kwargs)
    seen.clear()
    snt.exec_batch_query(FILTER, D0, _days(2), cache=False, **kwargs)
    assert (D0, _days(2)) in [span for span, _ in seen]  # tried whole again
    seen.clear()
    snt.exec_batch_query(FILTER, D0, _days(2), **kwargs)  # cache=True: nothing was remembered
    assert (D0, _days(2)) in [span for span, _ in seen]


def test_clear_cache_forgets_timed_out_windows(sentinel):
    cls, _ = sentinel
    seen = []
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(days=1), seen)
    kwargs = {"interval": timedelta(days=2), "min_interval": timedelta(days=1)}
    snt.exec_batch_query(FILTER, D0, _days(2), **kwargs)
    snt.clear_cache()
    seen.clear()
    snt.exec_batch_query(FILTER, D0, _days(2), **kwargs)
    assert (D0, _days(2)) in [span for span, _ in seen]


def test_batch_remembers_a_timeout_in_the_ingestion_lag_though_its_result_is_not_cached(sentinel):
    cls, _ = sentinel
    seen = []
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(days=1), seen)
    end = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    whole = (end - timedelta(days=2), end)
    kwargs = {"interval": timedelta(days=2), "min_interval": timedelta(hours=1)}
    snt.exec_batch_query(FILTER, *whole, **kwargs)
    assert [span for span, _ in seen][0] == whole
    seen.clear()
    snt.exec_batch_query(FILTER, *whole, **kwargs)
    spans = [span for span, _ in seen]
    assert whole not in spans  # split at once, not tried whole at full timeout again
    assert len(spans) == 2  # the recent halves are not cached: they are fetched again
    seen.clear()
    snt.exec_batch_query(FILTER, *whole, cache=False, **kwargs)
    assert whole in [span for span, _ in seen]  # cache=False ignores the memory


@pytest.mark.parametrize("outcome", ["timeout", "rows"])
def test_batch_straggler_after_clear_cache_stores_and_remembers_nothing(sentinel, outcome):
    cls, _ = sentinel
    started, release = threading.Event(), threading.Event()

    def query(kql, timespan, server_timeout=None, raise_on_partial=False):
        if timespan[0] == _days(1):
            started.wait(5)
            raise QueryError("boom")
        if timespan[0] == _days(2):  # the straggler: still running when the batch has failed
            started.set()
            release.wait(5)
            if outcome == "timeout":
                raise QueryTimeoutError("slow")
        return [_hourly_rows(timespan)]

    cls.return_value.query_tables.side_effect = query
    with pytest.raises(QueryError, match="boom"):
        snt.exec_batch_query(FILTER, D0, _days(3), interval=timedelta(days=1), max_workers=2)
    snt.clear_cache()
    release.set()
    for thread in threading.enumerate():
        if thread.name.startswith("snt"):
            thread.join(5)
    assert not _query._batch_results
    assert not _query._results
    assert not _query._timed_out


def test_remember_timed_out_ignores_an_older_generation():
    key = ("sentinel", "k")
    generation = _query._generation
    snt.clear_cache()
    _query.remember_timed_out(key, 42.0, generation)
    assert _query.timed_out_before(key) is None


def test_batch_remembered_timeout_at_the_minimum_fails_without_a_request(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(0))
    kwargs = {"min_interval": timedelta(days=1)}
    with pytest.raises(QueryTimeoutError, match="smallest window tried was 1 day"):
        snt.exec_batch_query(FILTER, D0, _days(1), **kwargs)
    cls.return_value.query_tables.reset_mock()
    with pytest.raises(QueryTimeoutError, match="timed out after .* s in an earlier run"):
        snt.exec_batch_query(FILTER, D0, _days(1), **kwargs)
    cls.return_value.query_tables.assert_not_called()


def test_batch_adx_timed_out_windows_are_remembered_too(adx):
    cls, _ = adx
    calls = []

    def query(kql, database, properties=None):
        calls.append(kql)
        if 'BatchStart = datetime("2026-01-01' in kql and 'BatchEnd = datetime("2026-01-03' in kql:
            raise QueryTimeoutError("ADX query failed: Request_Timeout")
        return [pd.DataFrame({"a": [len(calls)]})]

    cls.return_value.query_tables.side_effect = query
    kwargs = {"interval": timedelta(days=2), "min_interval": timedelta(days=1), "target": "adx"}
    snt.exec_batch_query(FILTER, D0, _days(2), **kwargs)
    assert len(calls) == 3  # whole (timed out), then the two halves
    snt.exec_batch_query(FILTER, D0, _days(2), **kwargs)
    assert len(calls) == 3  # the halves come from the result cache, the whole is not retried


@pytest.mark.parametrize(
    ("min_interval", "match"),
    [
        (timedelta(0), "min_interval must be a positive"),
        (timedelta(hours=-1), "min_interval must be a positive"),
        (3600, "min_interval must be a positive"),
        ("1h", "min_interval must be a positive"),
        (timedelta(days=2), r"min_interval .* must not be longer than interval"),
    ],
)
def test_batch_min_interval_validation(sentinel, min_interval, match):
    cls, _ = sentinel
    with pytest.raises(ConfigurationError, match=match):
        snt.exec_batch_query(
            FILTER, D0, _days(3), interval=timedelta(days=1), min_interval=min_interval
        )
    cls.return_value.query_tables.assert_not_called()


def test_batch_min_interval_equal_to_interval_is_valid(sentinel):
    snt.exec_batch_query(
        FILTER, D0, _days(1), interval=timedelta(days=1), min_interval=timedelta(days=1)
    )


def test_batch_min_interval_is_keyword_only_and_defaults_to_none():
    import inspect

    param = inspect.signature(snt.exec_batch_query).parameters["min_interval"]
    assert param.default is None
    assert param.kind is inspect.Parameter.KEYWORD_ONLY


def test_batch_min_interval_works_for_adx_late_resets(adx, backoff, clock):
    # ADX raises no QueryTimeoutError itself, but a late reset is a timeout there too.
    cls, _ = adx
    calls = []

    def query(kql, database, properties=None):
        calls.append(kql)
        if len(calls) == 1:
            clock.now += 280
            raise _reset("ADX query failed: could not reach the service")
        return [pd.DataFrame({"a": [len(calls)]})]

    cls.return_value.query_tables.side_effect = query
    df = snt.exec_batch_query(
        FILTER,
        D0,
        _days(2),
        interval=timedelta(days=2),
        min_interval=timedelta(days=1),
        target="adx",
    )
    assert df["a"].tolist() == [2, 3]


# --- retention warning --------------------------------------------------------------------------


@pytest.fixture
def retention(monkeypatch):
    from security_notebook_tools import _sentinel
    from security_notebook_tools._tablepolicy import TablePolicy

    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("SENTINEL_SUBSCRIPTION_ID", "22222222-2222-2222-2222-222222222222")
    monkeypatch.setenv("SENTINEL_RESOURCE_GROUP", "rg")
    monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "sentinel-ws")
    policy = TablePolicy(
        customer_id="11111111-1111-1111-1111-111111111111",
        tables={"syslog": ("Syslog", "Analytics")},
        retention={"syslog": (90, 365)},
    )
    with (
        mock.patch.object(_sentinel, "get_policy", return_value=policy),
        mock.patch.object(_sentinel, "check_sentinel_query"),
        mock.patch("security_notebook_tools._query.get_credential"),
        mock.patch.object(
            _sentinel.SentinelClient, "query_tables", return_value=[pd.DataFrame({"a": [1]})]
        ),
    ):
        yield


def _retention_warnings(func, *args, **kwargs):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        func(*args, **kwargs)
    return [str(w.message) for w in caught if "Analytics" in str(w.message)]


def test_exec_query_warns_beyond_retention(retention, caplog):
    with caplog.at_level(logging.WARNING):
        got = _retention_warnings(snt.exec_query, "Syslog", timedelta(days=120))
    assert len(got) == 1
    assert got[0].startswith("Syslog keeps 90 days in Analytics (365 in total): rows before ")
    assert "Syslog" in caplog.text
    assert "\nSyslog\n" not in caplog.text


def test_exec_query_does_not_warn_within_retention(retention):
    assert _retention_warnings(snt.exec_query, "Syslog", timedelta(days=30)) == []


def test_exec_query_does_not_warn_without_timespan(retention):
    kql = "Syslog | where TimeGenerated > ago(400d)"
    assert _retention_warnings(snt.exec_query, kql) == []


def test_exec_query_warns_that_data_is_gone_beyond_total(retention):
    got = _retention_warnings(snt.exec_query, "Syslog", timedelta(days=400))
    assert len(got) == 1
    assert "gone entirely" in got[0]


def test_retention_warning_repeats_for_cached_results(retention):
    start = datetime.now(UTC) - timedelta(days=120)
    span = (start, start + timedelta(days=1))
    assert len(_retention_warnings(snt.exec_query, "Syslog", span)) == 1
    assert len(_retention_warnings(snt.exec_query, "Syslog", span)) == 1


def test_retention_check_failure_does_not_break_the_query(retention):
    from security_notebook_tools import _sentinel

    with mock.patch.object(_sentinel, "get_policy", side_effect=RuntimeError("boom")):
        # The query itself (check_sentinel_query is mocked here) still runs.
        df = snt.exec_query("Syslog", timedelta(days=120))
    assert list(df.columns) == ["a"]


def test_batch_warns_once_for_the_whole_range(retention):
    kql = "Syslog | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    got = _retention_warnings(
        snt.exec_batch_query, kql, timedelta(days=120), interval=timedelta(days=30)
    )
    assert len(got) == 1


def test_batch_does_not_warn_within_retention(retention):
    kql = "Syslog | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    assert (
        _retention_warnings(
            snt.exec_batch_query, kql, timedelta(days=60), interval=timedelta(days=20)
        )
        == []
    )


def test_exact_retention_range_does_not_warn(retention):
    kql = "Syslog | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    assert _retention_warnings(snt.exec_query, "Syslog", timedelta(days=90)) == []
    assert _retention_warnings(snt.exec_batch_query, kql, timedelta(days=90)) == []
    assert len(_retention_warnings(snt.exec_query, "Syslog", timedelta(days=92))) == 1
    assert len(_retention_warnings(snt.exec_batch_query, kql, timedelta(days=92))) == 1


def test_retention_warning_points_at_the_caller(retention):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        snt.exec_query("Syslog", timedelta(days=120))
        kql = "Syslog | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
        snt.exec_batch_query(kql, timedelta(days=120), interval=timedelta(days=60))
    files = [w.filename for w in caught if "Analytics" in str(w.message)]
    assert files == [__file__, __file__]


def test_batch_min_interval_splits_adx_server_timeouts(adx):
    cls, _ = adx
    calls = []

    def query(kql, database, properties=None):
        calls.append(kql)
        if len(calls) == 1:
            raise QueryTimeoutError("ADX query failed: Request_Timeout")
        return [pd.DataFrame({"a": [len(calls)]})]

    cls.return_value.query_tables.side_effect = query
    df = snt.exec_batch_query(
        FILTER,
        D0,
        _days(2),
        interval=timedelta(days=2),
        min_interval=timedelta(days=1),
        target="adx",
    )
    assert df["a"].tolist() == [2, 3]


# --- exec_batch_query: the cost guard runs once per batch ---------------------------------------


@pytest.mark.parametrize("workers", [1, 4])
def test_batch_checks_the_cost_guard_once(monkeypatch, workers):
    from azure.monitor.query import LogsQueryResult, LogsTable

    from security_notebook_tools import _sentinel
    from security_notebook_tools._tablepolicy import TablePolicy, check_sentinel_query

    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("SENTINEL_SUBSCRIPTION_ID", "22222222-2222-2222-2222-222222222222")
    monkeypatch.setenv("SENTINEL_RESOURCE_GROUP", "rg")
    monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "sentinel-ws")
    policy = TablePolicy(
        customer_id="11111111-1111-1111-1111-111111111111",
        tables={"t": ("T", "Analytics")},
        account=account_key(),
    )
    table = LogsTable(name="T", columns=["a"], columns_types=["long"], rows=[[1]])
    with (
        mock.patch("security_notebook_tools._query.get_credential"),
        mock.patch.object(_sentinel, "LogsQueryClient") as sdk,
        mock.patch.object(_sentinel, "get_policy", return_value=policy) as get,
        mock.patch.object(_sentinel, "check_sentinel_query", wraps=check_sentinel_query) as check,
    ):
        sdk.return_value.query_workspace.return_value = LogsQueryResult(tables=[table])
        df = snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=5), max_workers=workers)
        assert len(df) == 5
        assert sdk.return_value.query_workspace.call_count == 5
        assert check.call_count == 1
        assert get.call_count == 2  # the retention warning and the first window
        # A new batch checks again (table plans may have changed in between).
        snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=5), cache=False)
        assert check.call_count == 2


def test_batch_cost_guard_rejection_still_stops_the_batch(monkeypatch):
    from security_notebook_tools import _sentinel
    from security_notebook_tools._tablepolicy import TablePolicy

    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("SENTINEL_SUBSCRIPTION_ID", "22222222-2222-2222-2222-222222222222")
    monkeypatch.setenv("SENTINEL_RESOURCE_GROUP", "rg")
    monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "sentinel-ws")
    policy = TablePolicy(
        customer_id="11111111-1111-1111-1111-111111111111", tables={"t": ("T", "Basic")}
    )
    with (
        mock.patch("security_notebook_tools._query.get_credential"),
        mock.patch.object(_sentinel, "LogsQueryClient") as sdk,
        mock.patch.object(_sentinel, "get_policy", return_value=policy),
        pytest.raises(ConfigurationError, match="T"),
    ):
        snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=3), max_workers=4)
    sdk.return_value.query_workspace.assert_not_called()


def _partial_sentinel(monkeypatch):
    """Patch the SDK so every query_workspace call returns a partial result."""
    from azure.monitor.query import LogsQueryPartialResult, LogsTable

    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("SENTINEL_SUBSCRIPTION_ID", "22222222-2222-2222-2222-222222222222")
    monkeypatch.setenv("SENTINEL_RESOURCE_GROUP", "rg")
    monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "sentinel-ws")
    table = LogsTable(name="T", columns=["a"], columns_types=["long"], rows=[[1]])
    stack = contextlib.ExitStack()
    stack.enter_context(mock.patch("security_notebook_tools._query.get_credential"))
    sdk = stack.enter_context(mock.patch("security_notebook_tools._sentinel.LogsQueryClient"))
    stack.enter_context(mock.patch("security_notebook_tools._sentinel.get_policy"))
    stack.enter_context(mock.patch("security_notebook_tools._sentinel.check_sentinel_query"))
    sdk.return_value.query_workspace.return_value = LogsQueryPartialResult(
        partial_data=[table], partial_error="boom"
    )
    return stack, sdk


def test_partial_result_is_marked_in_attrs(monkeypatch):
    stack, _ = _partial_sentinel(monkeypatch)
    with stack, pytest.warns(UserWarning, match="partial"):
        df = snt.exec_query("T")
    assert df.attrs["partial"] is True


def test_complete_results_are_marked_not_partial(sentinel, adx):
    assert snt.exec_query("T").attrs["partial"] is False
    assert snt.exec_query("T", target="adx").attrs["partial"] is False
    cls, _ = sentinel
    cls.return_value.query_tables.return_value = []
    assert snt.exec_query("T2").attrs["partial"] is False


def test_raise_on_partial_raises_with_data_and_is_not_cached(monkeypatch):
    from security_notebook_tools._exceptions import PartialResultError

    stack, sdk = _partial_sentinel(monkeypatch)
    with stack:
        for _ in range(2):
            with pytest.raises(PartialResultError, match="partial results: boom") as ei:
                snt.exec_query("T", raise_on_partial=True)
            assert ei.value.partial_error == "boom"
            assert ei.value.partial_data[0].loc[0, "a"] == 1
        assert sdk.return_value.query_workspace.call_count == 2


def test_raise_on_partial_must_be_a_bool(sentinel):
    with pytest.raises(ConfigurationError, match="raise_on_partial"):
        snt.exec_query("T", raise_on_partial="yes")
    with pytest.raises(ConfigurationError, match="raise_on_partial"):
        snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=1), raise_on_partial=1)


def test_batch_partial_windows_are_summarised_and_marked(monkeypatch):
    stack, sdk = _partial_sentinel(monkeypatch)
    monkeypatch.setattr("security_notebook_tools._batch._in_ipython", lambda: False)
    with stack, warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("default")  # the default filter dedupes repeats
        df = snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=3))
    assert sdk.return_value.query_workspace.call_count == 3
    assert df.attrs["partial"] is True
    assert df.attrs["partial_windows"] == [
        (D0 + timedelta(days=i), D0 + timedelta(days=i + 1)) for i in range(3)
    ]
    summary = [str(w.message) for w in caught if str(w.message).startswith("Partial results:")]
    assert len(summary) == 1
    assert "3 of 3 windows" in summary[0]
    assert "  2026-01-01 00:00 to 2026-01-02 00:00 UTC\n" in summary[0]


def test_batch_partial_summary_in_ipython_is_plain_text(monkeypatch, capsys):
    stack, _ = _partial_sentinel(monkeypatch)
    monkeypatch.setattr("security_notebook_tools._batch._in_ipython", lambda: True)
    with stack, warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=7))
    assert not [w for w in caught if str(w.message).startswith("Partial results:")]
    err = capsys.readouterr().err
    assert err.startswith("Partial results: 7 of 7 windows returned incomplete data,\n")
    assert "UserWarning" not in err
    assert "  ... and 2 more\n" in err
    assert err.endswith(
        'Windows: df.attrs["partial_windows"]. Pass raise_on_partial=True to fail instead.\n'
    )


def test_batch_partial_survives_aggregation(monkeypatch):
    from azure.monitor.query import LogsQueryPartialResult, LogsTable

    stack, sdk = _partial_sentinel(monkeypatch)
    monkeypatch.setattr("security_notebook_tools._batch._in_ipython", lambda: False)
    table = LogsTable(
        name="T", columns=["k", "n"], columns_types=["string", "long"], rows=[["x", 2]]
    )
    sdk.return_value.query_workspace.return_value = LogsQueryPartialResult(
        partial_data=[table], partial_error="boom"
    )
    with stack, pytest.warns(UserWarning, match="2 of 2 windows"):
        df = snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=2), merge_on="k", agg_column="n")
    assert df["n"].tolist() == [4]
    assert df.attrs["partial"] is True
    assert len(df.attrs["partial_windows"]) == 2


def test_batch_complete_is_marked_not_partial(sentinel):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        df = snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=2))
    assert df.attrs["partial"] is False
    assert df.attrs["partial_windows"] == []


def test_batch_raise_on_partial_names_the_window_and_does_not_retry(monkeypatch):
    from security_notebook_tools._exceptions import PartialResultError

    stack, sdk = _partial_sentinel(monkeypatch)
    with stack, pytest.raises(PartialResultError, match="window 1/2") as ei:
        snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=2), raise_on_partial=True)
    assert sdk.return_value.query_workspace.call_count == 1
    assert ei.value.partial_error == "boom"
    assert ei.value.partial_data[0].loc[0, "a"] == 1


def test_mutating_nested_dynamic_values_does_not_change_the_cache(sentinel):
    cls, _ = sentinel
    frame = pd.DataFrame({"Props": [{"x": {"y": 1}}, ["l"], None, "s"], "n": [1, 2, 3, 4]})
    cls.return_value.query_tables.return_value = [frame]
    first = snt.exec_query("T")
    first.loc[0, "Props"]["x"]["y"] = 99
    first.loc[1, "Props"].append("evil")
    second = snt.exec_query("T")
    assert _sdk_calls(cls) == 1  # the second call came from the cache
    assert second.loc[0, "Props"] == {"x": {"y": 1}}
    assert second.loc[1, "Props"] == ["l"]
    assert second.loc[3, "Props"] == "s"
    assert second.loc[0, "Props"] is not first.loc[0, "Props"]
    # and the very first result is not the cached object either
    assert frame.loc[0, "Props"] == {"x": {"y": 1}}


def test_batch_nested_dynamic_values_are_protected_on_cache_hits(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.return_value = [pd.DataFrame({"P": [{"a": 1}]})]
    first = snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=1))
    first.loc[0, "P"]["a"] = 2
    second = snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=1))
    assert second.loc[0, "P"] == {"a": 1}


def test_partial_result_with_no_tables(sentinel):
    from security_notebook_tools import _query

    with mock.patch.object(_query, "_cached_call", side_effect=_query._PartialResult((), "boom")):
        with pytest.warns(UserWarning, match="boom"):
            df = snt.exec_query("T")
        assert df.empty
        assert df.attrs["partial"] is True


def test_raise_on_partial_is_ignored_on_adx(adx):
    assert snt.exec_query("T", target="adx", raise_on_partial=True).attrs["partial"] is False


def test_detach_containers_with_a_non_range_index_and_kql_types():
    from security_notebook_tools._query import _copies

    frame = pd.DataFrame(
        {"P": [{"a": 1}, {"a": 2}], "S": ["x", "y"], "U": [{"u": 1}, {"u": 2}]},
        index=[10, 20],
    )
    frame.attrs["kql_types"] = {"P": "dynamic", "S": "string"}  # U unknown: still scanned
    (copy,) = _copies([frame])
    copy.loc[10, "P"]["a"] = 99
    copy.loc[20, "U"]["u"] = 99
    assert frame.loc[10, "P"] == {"a": 1}
    assert frame.loc[20, "U"] == {"u": 2}
    assert copy.index.tolist() == [10, 20]


# --- batch window store -------------------------------------------------------------------------


def _fail_window(cls, n, error=None):
    """Make the SDK fail every call for the 1-based window ``n`` of a daily batch from D0."""
    ok = cls.return_value.query_tables.return_value

    def query_tables(kql, timespan, **kwargs):
        if _window_no(timespan) == n:
            raise error or QueryError("boom")
        return ok

    cls.return_value.query_tables.side_effect = query_tables
    return ok


def _heal(cls, ok):
    cls.return_value.query_tables.side_effect = None
    cls.return_value.query_tables.return_value = ok


def _batch_n(n, days=2, **kwargs):
    """Run a distinct batch query (its KQL ends in a comment ``n``) over ``days`` daily windows."""
    return snt.exec_batch_query(f"{FILTER} // {n}", D0, _days(days), **kwargs)


def test_long_batch_rerun_after_late_failure_sends_only_the_rest(sentinel):
    from security_notebook_tools._query import RESULT_CACHE_SIZE

    cls, _ = sentinel
    days = RESULT_CACHE_SIZE + 8
    ok = _fail_window(cls, days - 4)
    with pytest.raises(QueryError, match=f"window {days - 4}/{days}"):
        snt.exec_batch_query(FILTER, D0, _days(days))
    assert _sdk_calls(cls) == days - 4
    _heal(cls, ok)
    snt.exec_batch_query(FILTER, D0, _days(days))
    assert [_window_no(w) for w in _sent_windows(cls)[days - 4 :]] == list(
        range(days - 4, days + 1)
    )
    assert _sdk_calls(cls) == days - 4 + 5


def test_long_adx_batch_rerun_after_late_failure_sends_only_the_rest(adx):
    from security_notebook_tools._query import RESULT_CACHE_SIZE

    cls, _ = adx
    days = RESULT_CACHE_SIZE + 8
    kql = "T | where Timestamp >= BatchStart and Timestamp < BatchEnd"
    ok = cls.return_value.query_tables.return_value
    cls.return_value.query_tables.side_effect = [ok] * (days - 5) + [QueryError("boom")]
    with pytest.raises(QueryError, match=f"window {days - 4}/{days}"):
        snt.exec_batch_query(kql, D0, _days(days), target="adx")
    cls.return_value.query_tables.side_effect = None
    before = cls.return_value.query_tables.call_count
    snt.exec_batch_query(kql, D0, _days(days), target="adx")
    assert cls.return_value.query_tables.call_count - before == 5


def test_batch_windows_survive_many_intervening_queries(sentinel):
    from security_notebook_tools._query import RESULT_CACHE_SIZE

    cls, _ = sentinel
    _batch_n(0, days=3)
    for i in range(RESULT_CACHE_SIZE + 5):
        snt.exec_query(f"T | take {i + 1}")
    sent = _sdk_calls(cls)
    _batch_n(0, days=3)
    assert _sdk_calls(cls) == sent


def test_batch_store_keeps_the_four_most_recent_batch_queries(sentinel, caplog):
    cls, _ = sentinel
    for n in range(4):
        _batch_n(n, days=3)
    assert _sdk_calls(cls) == 12
    with caplog.at_level(logging.INFO, logger="security_notebook_tools.query"):
        _batch_n(4, days=3)  # drops batch 0, the least recently used
    assert "Dropped 3 stored window(s) of an older batch query" in caplog.text
    assert _sdk_calls(cls) == 15
    for n in (1, 2, 3, 4):
        _batch_n(n, days=3)
    assert _sdk_calls(cls) == 15
    _batch_n(0, days=3)
    assert _sdk_calls(cls) == 18


def test_reusing_a_batch_query_makes_it_the_most_recent(sentinel):
    cls, _ = sentinel
    for n in range(4):
        _batch_n(n)
    _batch_n(0)  # batch 1 is now the least recently used
    _batch_n(4)
    assert _sdk_calls(cls) == 10
    _batch_n(0)
    assert _sdk_calls(cls) == 10
    _batch_n(1)
    assert _sdk_calls(cls) == 12


def test_batch_cache_false_neither_reads_nor_writes_the_store(sentinel):
    cls, _ = sentinel
    _batch_n(0, cache=False)
    assert _sdk_calls(cls) == 2
    _batch_n(0)  # nothing was written
    assert _sdk_calls(cls) == 4
    _batch_n(0, cache=False)  # stored windows are not read
    assert _sdk_calls(cls) == 6
    _batch_n(0)
    assert _sdk_calls(cls) == 6


def test_clear_cache_empties_the_batch_store(sentinel, caplog):
    cls, _ = sentinel
    _batch_n(0, days=3)
    with caplog.at_level(logging.INFO, logger="security_notebook_tools"):
        snt.clear_cache()
    assert "clear_cache: dropped 3 stored result(s)" in caplog.text
    _batch_n(0, days=3)
    assert _sdk_calls(cls) == 6


def test_batch_hit_is_logged_and_returns_independent_copies(sentinel, caplog):
    _batch_n(0)
    with caplog.at_level(logging.INFO, logger="security_notebook_tools.query"):
        first = _batch_n(0)
    assert "Returning cached window" in caplog.text
    first.loc[0, "a"] = 99
    assert _batch_n(0).loc[0, "a"] == 1


def test_batch_partial_window_is_not_kept(monkeypatch):
    from azure.monitor.query import LogsQueryPartialResult, LogsQueryResult, LogsTable

    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("SENTINEL_SUBSCRIPTION_ID", "22222222-2222-2222-2222-222222222222")
    monkeypatch.setenv("SENTINEL_RESOURCE_GROUP", "rg")
    monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "sentinel-ws")
    table = LogsTable(name="T", columns=["a"], columns_types=["long"], rows=[[1]])
    full = LogsQueryResult(tables=[table])
    partial = LogsQueryPartialResult(partial_data=[table], partial_error="boom")

    def query_workspace(workspace_id, kql, timespan=None, **kwargs):
        return partial if _window_no(timespan) == 2 else full

    with (
        mock.patch("security_notebook_tools._query.get_credential"),
        mock.patch("security_notebook_tools._sentinel.LogsQueryClient") as sdk,
        mock.patch("security_notebook_tools._sentinel.get_policy"),
        mock.patch("security_notebook_tools._sentinel.check_sentinel_query"),
        warnings.catch_warnings(),
    ):
        warnings.simplefilter("ignore")
        sdk.return_value.query_workspace.side_effect = query_workspace
        snt.exec_batch_query(FILTER, D0, _days(3))
        assert sdk.return_value.query_workspace.call_count == 3
        snt.exec_batch_query(FILTER, D0, _days(3))
        sent = [
            _window_no(c.kwargs.get("timespan") or c.args[2])
            for c in sdk.return_value.query_workspace.call_args_list
        ]
    assert sent[3:] == [2]  # only the partial window ran again


def test_batch_parallel_failure_keeps_the_windows_that_finished(sentinel):
    cls, _ = sentinel
    days = 6
    ok = cls.return_value.query_tables.return_value
    others_done = threading.Semaphore(0)

    def query_tables(kql, timespan, **kwargs):
        n = _window_no(timespan)
        if n == days:
            for _ in range(days - 2):  # windows 2..5 have all finished
                assert others_done.acquire(timeout=10)
            raise QueryError("boom")
        if n > 1:
            others_done.release()
        return ok

    cls.return_value.query_tables.side_effect = query_tables
    with pytest.raises(QueryError, match=f"window {days}/{days}"):
        snt.exec_batch_query(FILTER, D0, _days(days), max_workers=3)
    assert _sdk_calls(cls) == days
    _heal(cls, ok)
    snt.exec_batch_query(FILTER, D0, _days(days), max_workers=3)
    assert [_window_no(w) for w in _sent_windows(cls)[days:]] == [days]


def test_a_successful_batch_keeps_only_the_windows_of_its_run(sentinel):
    cls, _ = sentinel
    snt.exec_batch_query(FILTER, D0, _days(2))  # windows 1-2
    snt.exec_batch_query(FILTER, _days(2), _days(4))  # windows 3-4, same query: 1-2 dropped
    assert _sdk_calls(cls) == 4
    snt.exec_batch_query(FILTER, _days(2), _days(4))
    assert _sdk_calls(cls) == 4
    snt.exec_batch_query(FILTER, D0, _days(2))
    assert _sdk_calls(cls) == 6


def test_a_failed_batch_does_not_drop_earlier_windows_of_the_query(sentinel):
    cls, _ = sentinel
    ok = cls.return_value.query_tables.return_value
    snt.exec_batch_query(FILTER, D0, _days(2))  # windows 1-2
    _fail_window(cls, 4)
    with pytest.raises(QueryError, match="window 2/2"):
        snt.exec_batch_query(FILTER, _days(2), _days(4))
    _heal(cls, ok)
    sent = _sdk_calls(cls)
    snt.exec_batch_query(FILTER, D0, _days(2))
    assert _sdk_calls(cls) == sent  # windows 1-2 still stored


# --- ADX on a workspace URL: the cost guard covers the whole public path --------------------------

WORKSPACE_URL = (
    "https://adx.monitor.azure.com/subscriptions/22222222-2222-2222-2222-222222222222"
    "/resourcegroups/rg/providers/microsoft.operationalinsights/workspaces/sentinel-ws"
)
ANOMALY_KQL = (
    "SigninLogs | where TimeGenerated > ago(7d)"
    " | make-series n=count() on TimeGenerated step 1h"
    " | extend (a, s, b) = series_decompose_anomalies(n)"
    " | render anomalychart with (anomalycolumns=a)"
)


@pytest.fixture
def workspace(monkeypatch):
    """A real ADXClient on a workspace URL; only the SDK and the ARM policy read are mocked."""
    monkeypatch.setenv("ADX_CLUSTER_URI", WORKSPACE_URL)
    monkeypatch.delenv("ADX_DATABASE", raising=False)
    monkeypatch.delenv("AZURE_TENANT_ID", raising=False)
    policy = TablePolicy(
        customer_id="11111111-1111-1111-1111-111111111111",
        tables={
            "signinlogs": ("SigninLogs", "Analytics"),
            "aux_cl": ("Aux_CL", "Auxiliary"),
        },
        account=account_key(),
    )
    with (
        mock.patch("security_notebook_tools._adx.KustoClient") as kusto,
        mock.patch("security_notebook_tools._adx.KustoConnectionStringBuilder"),
        mock.patch("security_notebook_tools._adx._table_to_df") as convert,
        mock.patch("security_notebook_tools._adx.get_policy", return_value=policy) as get_policy,
        mock.patch("security_notebook_tools._query.get_credential"),
    ):
        convert.side_effect = lambda _table: pd.DataFrame({"a": [1]})
        client = kusto.return_value
        client.execute_query.return_value.primary_results = ["t"]
        client.execute_query.return_value.tables = []
        client.execute_mgmt.return_value.primary_results = ["t"]
        client.execute_mgmt.return_value.tables = []
        yield client, get_policy


def test_workspace_url_runs_anomaly_query_on_the_workspace(workspace):
    client, get_policy = workspace
    assert list(snt.exec_query(ANOMALY_KQL, target="adx").columns) == ["a"]
    database, text, props = client.execute_query.call_args.args
    assert (database, text) == ("sentinel-ws", ANOMALY_KQL)
    assert props.get_option("request_readonly", None) is True
    resource_id = WORKSPACE_URL.removeprefix("https://adx.monitor.azure.com")
    get_policy.assert_called_once_with(resource_id, None, mock.ANY, None)


def test_workspace_url_rejects_billed_table_end_to_end(workspace):
    client, _ = workspace
    with pytest.raises(ConfigurationError, match="Auxiliary"):
        snt.exec_query("Aux_CL | take 1", target="adx")
    client.execute_query.assert_not_called()


def test_workspace_url_rejects_another_database_end_to_end(workspace, monkeypatch):
    client, get_policy = workspace
    monkeypatch.setenv("ADX_DATABASE", "other-workspace")
    with pytest.raises(ConfigurationError, match="ADX_DATABASE"):
        snt.exec_query("SigninLogs | take 1", target="adx")
    client.execute_query.assert_not_called()
    get_policy.assert_not_called()


def test_workspace_url_database_mismatch_keeps_names_out_of_the_log(workspace, monkeypatch, caplog):
    monkeypatch.setenv("ADX_DATABASE", "other-workspace")
    with pytest.raises(ConfigurationError, match="sentinel-ws") as caught:
        snt.exec_query("SigninLogs | take 1", target="adx")
    assert "other-workspace" in str(caught.value)
    logged = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert any("not the workspace" in message for message in logged)
    assert not any("sentinel-ws" in m or "other-workspace" in m for m in logged)


def test_workspace_url_accepts_database_naming_it(workspace, monkeypatch):
    client, _ = workspace
    monkeypatch.setenv("ADX_DATABASE", "SENTINEL-WS")
    snt.exec_query("SigninLogs | take 1", target="adx")
    assert client.execute_query.call_args.args[0] == "sentinel-ws"


def test_workspace_url_show_is_not_cost_checked_but_must_be_plain(workspace):
    client, get_policy = workspace
    snt.exec_query(".show functions", target="adx")
    assert client.execute_mgmt.call_args.args[:2] == ("sentinel-ws", ".show functions")
    get_policy.assert_not_called()
    client.execute_mgmt.reset_mock()
    with pytest.raises(ConfigurationError, match="plain words"):
        snt.exec_query(".show functions | join (Aux_CL) on x", target="adx")
    client.execute_mgmt.assert_not_called()


def test_workspace_url_batch_checks_the_guard_once(workspace):
    client, get_policy = workspace
    kql = "SigninLogs | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    snt.exec_batch_query(kql, D0, D0 + timedelta(days=2), target="adx", max_workers=1)
    assert client.execute_query.call_count == 2
    assert get_policy.call_count == 1


def test_workspace_url_batch_rejects_billed_table_before_sending(workspace):
    client, _ = workspace
    kql = "Aux_CL | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    with pytest.raises(ConfigurationError, match="Auxiliary"):
        snt.exec_batch_query(kql, D0, D0 + timedelta(days=2), target="adx")
    client.execute_query.assert_not_called()


def test_workspace_url_clear_cache_rereads_nothing_stale(workspace):
    client, _ = workspace
    snt.exec_query("SigninLogs | take 1", target="adx")
    snt.exec_query("SigninLogs | take 1", target="adx")
    assert client.execute_query.call_count == 1
    snt.clear_cache()
    snt.exec_query("SigninLogs | take 1", target="adx")
    assert client.execute_query.call_count == 2


def test_profile_runs_fresh_and_shows_statistics(sentinel, monkeypatch):
    _, _ = sentinel
    cls = sentinel[0]
    stats = {"query": {"executionTime": 0.5}}

    def tables(*args, profile=False, **kwargs):
        df = pd.DataFrame({"a": [1]})
        if profile:
            df.attrs["_statistics"] = stats
        return [df]

    cls.return_value.query_tables.side_effect = tables
    shown = []
    monkeypatch.setattr(
        _query, "show_profile", lambda profile, shape: shown.append((profile, shape))
    )
    plain = snt.exec_query("T | take 1")
    assert snt.exec_query("T | take 1") is not None
    assert cls.return_value.query_tables.call_count == 1  # second call was cached
    df = snt.exec_query("T | take 1", profile=True)
    assert cls.return_value.query_tables.call_count == 2
    assert len(shown) == 1
    assert "query.executionTime" in shown[0][0]
    assert shown[0][1] == (1, 1)
    pd.testing.assert_frame_equal(df, plain)
    assert "_statistics" not in df.attrs
    assert "profile" not in plain.attrs
    assert list(df.attrs["profile"]) == ["client_elapsed_seconds", "query.executionTime"]
    assert df.attrs["profile"]["query.executionTime"] == 0.5
    snt.exec_query("T | take 1", profile=True)
    assert cls.return_value.query_tables.call_count == 3


def test_profile_false_shows_nothing(sentinel, monkeypatch):
    shown = []
    monkeypatch.setattr(
        _query, "show_profile", lambda profile, shape: shown.append((profile, shape))
    )
    snt.exec_query("T | take 1")
    assert shown == []


def test_profile_adx_without_statistics_still_shows(adx, capsys, monkeypatch):
    monkeypatch.setattr("security_notebook_tools._profile._in_ipython", lambda: False)
    snt.exec_query("T | take 1", target="adx", profile=True)
    err = capsys.readouterr().err
    assert "Query profile" in err
    assert "no statistics" in err


def _stats_tables(cls, stats_for):
    """Make the mocked client return one row per call, with statistics when profiling."""

    def tables(kql, *args, profile=False, **kwargs):
        df = pd.DataFrame({"a": [1]})
        if profile:
            df.attrs["_statistics"] = stats_for()
        return [df]

    cls.return_value.query_tables.side_effect = tables


def _batch_stats():
    return {"rows": 2, "cpu": "00:00:01", "peakMem": 5}


def test_batch_profile_lists_windows_and_shows_the_total(sentinel, monkeypatch):
    cls, _ = sentinel
    peaks = iter([5, 9])
    _stats_tables(cls, lambda: {"rows": 2, "cpu": "00:00:01", "peakMem": next(peaks)})
    shown = []
    monkeypatch.setattr(
        "security_notebook_tools._batch.show_batch_profile",
        lambda windows, total, shape: shown.append((windows, total, shape)),
    )
    df = snt.exec_batch_query(FILTER, D0, _days(2), profile=True)
    entries = df.attrs["profile"]
    assert [e["window_start"] for e in entries] == [D0, _days(1)]
    assert entries[0]["window_end"] == _days(1)
    assert entries[0]["rows"] == 2
    assert len(shown) == 1
    windows, table, shape = shown[0]
    assert windows == entries
    assert table["windows"] == 2
    assert table["rows"] == 4
    assert table["cpu"] == "00:00:02"
    assert table["peakMem"] == 9
    assert "client_elapsed_seconds" in table
    assert shape == df.shape


def test_batch_profile_forces_fresh_runs(sentinel, monkeypatch):
    cls, _ = sentinel
    _stats_tables(cls, _batch_stats)
    monkeypatch.setattr("security_notebook_tools._batch.show_batch_profile", lambda *a: None)
    snt.exec_batch_query(FILTER, D0, _days(2))
    assert cls.return_value.query_tables.call_count == 2
    snt.exec_batch_query(FILTER, D0, _days(2), profile=True)
    assert cls.return_value.query_tables.call_count == 4


def test_batch_profile_must_be_a_bool(sentinel):
    with pytest.raises(ConfigurationError, match="profile must be a bool"):
        snt.exec_batch_query(FILTER, D0, _days(2), profile="yes")


def test_batch_without_profile_has_no_attr_and_shows_nothing(sentinel, capsys):
    df = snt.exec_batch_query(FILTER, D0, _days(2))
    assert "profile" not in df.attrs
    assert "Query profile" not in capsys.readouterr().err


def _backend(target, sentinel_fixture, adx_fixture):
    return (sentinel_fixture if target == "sentinel" else adx_fixture)[0].return_value.query_tables


@pytest.mark.parametrize("target", ["sentinel", "adx"])
def test_exec_query_runs_runs_fresh_and_profiled(target, sentinel, adx, monkeypatch):
    backend = _backend(target, sentinel, adx)
    backend.side_effect = lambda *a, **k: [pd.DataFrame({"a": [1]})]
    shown = []
    monkeypatch.setattr(_query, "show_profile", lambda *a: shown.append(a))
    frames = snt.exec_query_runs("T | take 1", 3, warmup=0, target=target)
    assert backend.call_count == 3
    assert len({id(f) for f in frames}) == 3
    assert [f.attrs["run"] for f in frames] == [1, 2, 3]
    assert all("client_elapsed_seconds" in f.attrs["profile"] for f in frames)
    assert shown == []
    snt.exec_query_runs("T | take 1", 1, warmup=0, target=target)
    assert backend.call_count == 4  # not served from the result cache


def test_exec_query_runs_does_not_fill_the_cache(sentinel):
    backend = sentinel[0].return_value.query_tables
    snt.exec_query_runs("T | take 1", 2, warmup=0)
    snt.exec_query("T | take 1")
    assert backend.call_count == 3


def test_exec_query_profile_still_shows(sentinel, monkeypatch):
    shown = []
    monkeypatch.setattr(_query, "show_profile", lambda *a: shown.append(a))
    snt.exec_query("T | take 1", profile=True)
    assert len(shown) == 1


@pytest.mark.parametrize("runs", [0, -1, 101, True, 2.0, "3", None])
def test_exec_query_runs_rejects_bad_runs(sentinel, runs):
    with pytest.raises(ConfigurationError, match="runs must be an int from 1 to 100") as err:
        snt.exec_query_runs("T | take 1", runs)
    assert isinstance(err.value, ValueError)
    assert sentinel[0].return_value.query_tables.call_count == 0


@pytest.mark.parametrize("runs", [1, 100])
def test_exec_query_runs_accepts_bounds(sentinel, runs):
    assert len(snt.exec_query_runs("T | take 1", runs)) == runs


def test_exec_query_runs_validates_like_exec_query(sentinel):
    with pytest.raises(ConfigurationError):
        snt.exec_query_runs("T | take 1", 2, timeout="5")
    with pytest.raises(ConfigurationError):
        snt.exec_query_runs("", 2)
    assert sentinel[0].return_value.query_tables.call_count == 0


def test_exec_query_runs_adx_rejects_timespan(adx):
    with pytest.raises(ConfigurationError, match="timespan only applies to Sentinel"):
        snt.exec_query_runs("T | take 1", 2, timespan="1d", target="adx")


def test_exec_query_runs_error_on_second_run_propagates(sentinel):
    backend = sentinel[0].return_value.query_tables
    backend.side_effect = [[pd.DataFrame({"a": [1]})], RuntimeError("boom"), AssertionError]
    with pytest.raises(Exception, match="boom"):
        snt.exec_query_runs("T | take 1", 3, warmup=0)
    assert backend.call_count == 2


def _numbered_frames(backend, count):
    backend.side_effect = [[pd.DataFrame({"n": [k]})] for k in range(count)]


@pytest.mark.parametrize(("warmup", "calls"), [(None, 5), (0, 3), (1, 4), (4, 7)])
def test_exec_query_runs_warmup_count(sentinel, warmup, calls):
    backend = sentinel[0].return_value.query_tables
    _numbered_frames(backend, calls)
    kwargs = {} if warmup is None else {"warmup": warmup}
    frames = snt.exec_query_runs("T | take 1", 3, **kwargs)
    assert backend.call_count == calls
    assert [f.attrs["run"] for f in frames] == [1, 2, 3]
    assert [f["n"][0] for f in frames] == list(range(calls - 3, calls))


@pytest.mark.parametrize("warmup", [-1, 101, True, 1.0, "2", None])
def test_exec_query_runs_rejects_bad_warmup(sentinel, warmup):
    with pytest.raises(ConfigurationError, match="warmup must be an int from 0 to 100") as err:
        snt.exec_query_runs("T | take 1", 2, warmup=warmup)
    assert isinstance(err.value, ValueError)
    assert sentinel[0].return_value.query_tables.call_count == 0


def test_exec_query_runs_raises_on_first_partial_by_default(monkeypatch):
    from security_notebook_tools._exceptions import PartialResultError

    stack, sdk = _partial_sentinel(monkeypatch)
    with stack:
        with pytest.raises(PartialResultError):
            snt.exec_query_runs("T", 3)
        assert sdk.return_value.query_workspace.call_count == 1
        with pytest.warns(UserWarning, match="partial"):
            frames = snt.exec_query_runs("T", 2, warmup=0, raise_on_partial=False)
        assert [f.attrs["partial"] for f in frames] == [True, True]


def test_exec_query_runs_error_in_warmup_propagates(sentinel):
    backend = sentinel[0].return_value.query_tables
    backend.side_effect = [[pd.DataFrame({"a": [1]})], RuntimeError("boom"), AssertionError]
    with pytest.raises(Exception, match="boom"):
        snt.exec_query_runs("T | take 1", 3, warmup=2)
    assert backend.call_count == 2


def test_exec_query_runs_logs_warmup_and_runs_without_kql(sentinel, caplog):
    kql = "SecretTable | take 1"
    with caplog.at_level(logging.INFO, logger="security_notebook_tools.query"):
        snt.exec_query_runs(kql, 2, warmup=2)
    messages = [r.getMessage() for r in caplog.records if "exec_query_runs:" in r.getMessage()]
    prefixes = [m.split(" took")[0] for m in messages if " took " in m]
    assert prefixes == [
        "exec_query_runs: warm-up run 1 of 2",
        "exec_query_runs: warm-up run 2 of 2",
        "exec_query_runs: run 1 of 2",
        "exec_query_runs: run 2 of 2",
    ]
    assert "SecretTable" not in caplog.text


# --- memory bounds, timeout range, client close, timeout memory ------------------------------


def _big_frame(rows=200):
    return pd.DataFrame({"s": ["x" * 100] * rows})


def test_result_over_the_entry_limit_is_returned_but_not_cached(sentinel, monkeypatch, caplog):
    cls, _ = sentinel
    cls.return_value.query_tables.return_value = [_big_frame()]
    size = _query._nbytes((_big_frame(),))
    monkeypatch.setattr(_query, "MAX_ENTRY_BYTES", size - 1)
    with caplog.at_level(logging.INFO, logger="security_notebook_tools.query"):
        first = snt.exec_query("T")
    assert len(first) == 200
    assert "is over the" in caplog.text
    assert "x" * 20 not in caplog.text
    snt.exec_query("T")
    assert _sdk_calls(cls) == 2
    monkeypatch.setattr(_query, "MAX_ENTRY_BYTES", size)
    snt.exec_query("T")
    snt.exec_query("T")
    assert _sdk_calls(cls) == 3


def test_result_store_drops_the_oldest_past_the_byte_budget(sentinel, monkeypatch):
    cls, _ = sentinel
    cls.return_value.query_tables.return_value = [_big_frame()]
    size = _query._nbytes((_big_frame(),))
    monkeypatch.setattr(_query, "MAX_STORE_BYTES", 2 * size + size // 2)
    for kql in ("A", "B", "C"):
        snt.exec_query(kql)
    assert _sdk_calls(cls) == 3
    snt.exec_query("B")
    snt.exec_query("C")
    assert _sdk_calls(cls) == 3
    snt.exec_query("A")  # A is evicted for C
    assert _sdk_calls(cls) == 4


def test_batch_store_keeps_earlier_windows_past_the_byte_budget(sentinel, monkeypatch):
    cls, _ = sentinel
    cls.return_value.query_tables.return_value = [_big_frame()]
    size = _query._nbytes((_big_frame(),))
    monkeypatch.setattr(_query, "MAX_STORE_BYTES", 2 * size + size // 2)
    _batch_n(0, days=3)
    assert _sdk_calls(cls) == 3
    assert sum(len(w) for w in _query._batch_results.values()) == 2
    _batch_n(0, days=3)
    assert _sdk_calls(cls) == 4  # only the window that did not fit is fetched again


def test_batch_store_drops_older_batches_for_the_byte_budget(sentinel, monkeypatch):
    cls, _ = sentinel
    cls.return_value.query_tables.return_value = [_big_frame()]
    size = _query._nbytes((_big_frame(),))
    monkeypatch.setattr(_query, "MAX_STORE_BYTES", 2 * size + size // 2)
    _batch_n(0, days=2)
    _batch_n(1, days=2)
    assert _sdk_calls(cls) == 4
    _batch_n(1, days=2)
    assert _sdk_calls(cls) == 4
    _batch_n(0, days=2)  # batch 0 is evicted for batch 1
    assert _sdk_calls(cls) == 6


def test_clear_cache_empties_the_byte_bounded_stores(sentinel):
    snt.exec_query("T")
    _batch_n(0)
    assert _query._results
    assert _query._batch_results
    snt.clear_cache()
    assert not _query._results
    assert not _query._batch_results


@pytest.mark.parametrize("target", ["sentinel", "adx"])
@pytest.mark.parametrize(
    "timeout", [10**15, 10**5000, _query.MAX_TIMEOUT + 1], ids=["1e15", "huge", "max-plus-1"]
)
def test_timeout_too_large_for_a_timedelta_is_a_configuration_error(sentinel, adx, target, timeout):
    with pytest.raises(ConfigurationError, match="timeout must be at most"):
        snt.exec_query("T", target=target, timeout=timeout)


def test_largest_timeout_that_fits_still_works(adx):
    cls, _ = adx
    snt.exec_query("T", target="adx", timeout=_query.MAX_TIMEOUT)
    props = cls.return_value.query_tables.call_args.kwargs["properties"]
    assert props["servertimeout"] == timedelta(seconds=_query.MAX_TIMEOUT)


def test_clear_cache_closes_the_cached_clients(adx):
    cls, _ = adx
    snt.exec_query("T", target="adx")
    cls.return_value.close.assert_not_called()
    snt.clear_cache()
    cls.return_value.close.assert_called_once_with()
    snt.clear_cache()  # already closed and forgotten
    cls.return_value.close.assert_called_once_with()


def test_clear_cache_ignores_a_client_that_fails_to_close(adx, sentinel):
    cls, _ = adx
    cls.return_value.close.side_effect = OSError("boom")
    snt.exec_query("T", target="adx")
    snt.clear_cache()
    cls.return_value.close.assert_called_once_with()
    snt.exec_query("T", target="adx")  # a new client is made
    assert cls.call_count == 2


def test_remembered_timeouts_expire():
    key = ("sentinel", "k")
    with mock.patch.object(_query.time, "monotonic", return_value=1000.0):
        _query.remember_timed_out(key, 42.0, _query._generation)
        assert _query.timed_out_before(key) == 42.0
    with mock.patch.object(_query.time, "monotonic", return_value=1000.0 + _query.TIMED_OUT_TTL):
        assert _query.timed_out_before(key) == 42.0
    with mock.patch.object(
        _query.time, "monotonic", return_value=1000.0 + _query.TIMED_OUT_TTL + 1
    ):
        assert _query.timed_out_before(key) is None
    assert key not in _query._timed_out


def test_raise_on_partial_with_profile_leaves_no_statistics_in_partial_data(monkeypatch):
    from azure.monitor.query import LogsQueryPartialResult, LogsTable

    from security_notebook_tools._exceptions import PartialResultError

    stack, sdk = _partial_sentinel(monkeypatch)
    table = LogsTable(name="T", columns=["a"], columns_types=["long"], rows=[[1]])
    sdk.return_value.query_workspace.return_value = LogsQueryPartialResult(
        partial_data=[table], partial_error="boom", statistics={"query": {"executionTime": 0.5}}
    )
    with stack, pytest.raises(PartialResultError) as error:
        snt.exec_query("T", profile=True, raise_on_partial=True)
    assert "_statistics" not in error.value.partial_data[0].attrs
    assert error.value.partial_data[0].attrs["partial"] is True


def test_a_query_with_no_tables_returns_an_empty_frame_marked_not_partial(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.return_value = []
    df = snt.exec_query("T")
    assert df.empty
    assert df.attrs["partial"] is False


def test_a_result_fetched_across_clear_cache_is_not_stored(sentinel):
    cls, _ = sentinel
    ok = cls.return_value.query_tables.return_value

    def clear_during_fetch(*args, **kwargs):
        snt.clear_cache()
        return ok

    cls.return_value.query_tables.side_effect = clear_during_fetch
    assert len(snt.exec_query("T")) == 1
    assert _sdk_calls(cls) == 1
    cls.return_value.query_tables.side_effect = None
    snt.exec_query("T")  # not served from a result fetched before the clear
    assert _sdk_calls(cls) == 2
    snt.exec_query("T")
    assert _sdk_calls(cls) == 2


def test_a_batch_window_fetched_across_clear_cache_is_not_stored(sentinel):
    cls, _ = sentinel
    ok = cls.return_value.query_tables.return_value

    def clear_during_fetch(*args, **kwargs):
        snt.clear_cache()
        return ok

    cls.return_value.query_tables.side_effect = clear_during_fetch
    _batch_n(0, days=1)
    assert not _query._batch_results
    cls.return_value.query_tables.side_effect = None
    _batch_n(0, days=1)
    assert _sdk_calls(cls) == 2
    _batch_n(0, days=1)
    assert _sdk_calls(cls) == 2


def test_largest_allowed_timeout_plus_the_sentinel_margin_fits_a_thread_wait():
    assert _query.MAX_TIMEOUT + _query._CLIENT_SERVER_DELTA <= threading.TIMEOUT_MAX
    assert timedelta(seconds=_query.MAX_TIMEOUT) <= timedelta.max


# --- the signed-in account is part of every cache key -----------------------------------------


@pytest.mark.parametrize("target", ["sentinel", "adx"])
def test_switching_the_signed_in_account_fetches_again(sentinel, adx, azure_profile, target):
    cls = (sentinel if target == "sentinel" else adx)[0]
    snt.exec_query("T", target=target)
    snt.exec_query("T", target=target)
    assert _sdk_calls(cls) == 1
    azure_profile("bob@example.com")
    snt.exec_query("T", target=target)
    assert _sdk_calls(cls) == 2
    snt.exec_query("T", target=target)
    assert _sdk_calls(cls) == 2
    azure_profile()  # back to the first account: its result is still cached
    snt.exec_query("T", target=target)
    assert _sdk_calls(cls) == 2


def test_switching_the_default_subscription_to_another_tenant_fetches_again(
    sentinel, azure_profile
):
    cls, _ = sentinel
    snt.exec_query("T")
    azure_profile(tenant="tenant-2")
    snt.exec_query("T")
    assert _sdk_calls(cls) == 2


@pytest.mark.parametrize("target", ["sentinel", "adx"])
def test_unknown_account_means_no_caching(sentinel, adx, azure_profile, caplog, target):
    cls = (sentinel if target == "sentinel" else adx)[0]
    snt.exec_query("T", target=target)  # cached for the known account
    azure_profile(None)
    with caplog.at_level(logging.INFO, logger="security_notebook_tools"):
        snt.exec_query("T", target=target)
        snt.exec_query("T", target=target)
    assert _sdk_calls(cls) == 3  # neither the hit for the known account nor a new entry
    assert len(_query._results) == 1
    notices = [r.getMessage() for r in caplog.records if "Caching is off" in r.getMessage()]
    assert notices == ["Caching is off: the signed-in Azure account could not be determined"]
    azure_profile()
    snt.exec_query("T", target=target)
    assert _sdk_calls(cls) == 3  # the known account's entry is back


def test_unknown_account_does_not_let_the_adx_service_answer_from_its_cache(
    adx, azure_profile, monkeypatch
):
    cls, _ = adx
    monkeypatch.setattr(_query, "_cleared_at", None)  # as in a fresh process
    snt.exec_query("T", target="adx")
    assert "query_results_cache_max_age" in _adx_options(cls.return_value.query_tables.call_args)
    azure_profile(None)
    snt.exec_query("T", target="adx")
    assert "query_results_cache_max_age" not in _adx_options(
        cls.return_value.query_tables.call_args
    )


def test_result_fetched_across_an_account_switch_is_not_cached(sentinel, azure_profile):
    cls, _ = sentinel

    def query(*args, **kwargs):
        azure_profile("bob@example.com")  # signs in as someone else while the query runs
        return [pd.DataFrame({"a": [1]})]

    cls.return_value.query_tables.side_effect = query
    snt.exec_query("T")
    assert not _query._results
    snt.exec_query("T")
    assert _sdk_calls(cls) == 2


def test_account_hash_and_name_are_never_logged_or_in_errors(sentinel, azure_profile, caplog):
    from security_notebook_tools._auth import account_key

    azure_profile("secret-user@example.com")
    key = account_key()
    cls, _ = sentinel
    caplog.set_level(logging.DEBUG, logger="security_notebook_tools")
    snt.exec_query("T")
    azure_profile(None)
    cls.return_value.query_tables.side_effect = QueryTimeoutError("slow")
    with pytest.raises(QueryTimeoutError) as error:
        snt.exec_query("T")
    assert "secret-user" not in caplog.text + str(error.value)
    assert key not in caplog.text + str(error.value)


def _auth_key():
    from security_notebook_tools._auth import account_key

    return account_key()


def test_batch_windows_are_kept_per_signed_in_account(sentinel, azure_profile):
    cls, _ = sentinel
    _batch_n(0)
    assert _sdk_calls(cls) == 2
    _batch_n(0)
    assert _sdk_calls(cls) == 2
    azure_profile("bob@example.com")
    _batch_n(0)
    assert _sdk_calls(cls) == 4
    _batch_n(0)
    assert _sdk_calls(cls) == 4
    assert all(account == _auth_key() for account, _ in next(iter(_query._batch_results.values())))


def test_batch_account_switch_during_a_run_applies_to_the_windows_after_it(sentinel, azure_profile):
    cls, _ = sentinel
    real = cls.return_value.query_tables.return_value

    def query(*args, **kwargs):
        if _sdk_calls(cls) == 1:
            azure_profile("bob@example.com")  # while the first window runs
        return real

    cls.return_value.query_tables.side_effect = query
    _batch_n(0)
    assert _sdk_calls(cls) == 2
    stored = next(iter(_query._batch_results.values()))
    assert len(stored) == 1  # the first window changed account mid-fetch: not stored
    assert {account for account, _ in stored} == {_auth_key()}  # the second one, as bob
    azure_profile()
    _batch_n(0)
    assert _sdk_calls(cls) == 4  # nothing is stored for the first account


def test_batch_unknown_account_stores_no_windows(sentinel, azure_profile):
    cls, _ = sentinel
    azure_profile(None)
    _batch_n(0)
    _batch_n(0)
    assert _sdk_calls(cls) == 4
    assert not _query._batch_results


def test_window_key_starts_with_the_account_key_and_batch_run_key_does_not(sentinel, azure_profile):
    from security_notebook_tools._auth import account_key

    key = _query.window_key("sentinel", "T", None, 300)
    assert key[0] == account_key()
    azure_profile("bob@example.com")
    assert _query.window_key("sentinel", "T", None, 300) != key
    run = _query.BatchRun("sentinel", "T", 300)
    assert run.key == key[1:]


def test_timed_out_windows_are_remembered_per_signed_in_account(sentinel, azure_profile):
    cls, _ = sentinel
    seen = []
    cls.return_value.query_tables.side_effect = _slow_over(timedelta(days=1), seen)
    kwargs = {"interval": timedelta(days=2), "min_interval": timedelta(days=1)}
    snt.exec_batch_query(FILTER, D0, _days(2), **kwargs)
    seen.clear()
    snt.exec_batch_query(FILTER, D0, _days(2), **kwargs)
    assert (D0, _days(2)) not in [span for span, _ in seen]  # remembered for the same account
    azure_profile("bob@example.com")
    seen.clear()
    snt.exec_batch_query(FILTER, D0, _days(2), **kwargs)
    assert (D0, _days(2)) in [span for span, _ in seen]  # not for another


def test_unknown_account_remembers_no_timed_out_window(sentinel, azure_profile):
    azure_profile(None)
    key = _query.window_key("sentinel", "T", None, 300)
    assert key[0] is None
    _query.remember_timed_out(key, 42.0, _query._generation)
    assert not _query._timed_out
    azure_profile()
    assert _query.timed_out_before(_query.window_key("sentinel", "T", None, 300)) is None


def test_clear_cache_reads_the_profile_again(azure_profile):
    from security_notebook_tools import _auth

    _auth.account_key()
    assert _auth._account is not None
    snt.clear_cache()
    assert _auth._account is None


def test_clear_cache_closes_the_cached_sentinel_clients(sentinel):
    cls, _ = sentinel
    snt.exec_query("T")
    cls.return_value.close.assert_not_called()
    snt.clear_cache()
    cls.return_value.close.assert_called_once_with()
    snt.clear_cache()  # already closed and forgotten
    cls.return_value.close.assert_called_once_with()
    snt.exec_query("T")  # a new client is made
    assert cls.call_count == 2


def test_clear_cache_closes_a_real_sentinel_client(monkeypatch):
    from security_notebook_tools import _sentinel

    with mock.patch.object(_sentinel, "LogsQueryClient") as sdk:
        client = _sentinel.SentinelClient(
            "11111111-1111-1111-1111-111111111111", mock.Mock(), resource_id=RID
        )
        _query._tracked(client)
        snt.clear_cache()
    sdk.return_value.close.assert_called_once_with()
    assert client._closed


def test_clear_cache_ignores_a_sentinel_client_that_fails_to_close(sentinel):
    cls, _ = sentinel
    cls.return_value.close.side_effect = OSError("boom")
    snt.exec_query("T")
    snt.clear_cache()
    cls.return_value.close.assert_called_once_with()
    snt.exec_query("T")
    assert cls.call_count == 2


# --- the cached clients are per signed-in account ----------------------------------------------


def _distinct_clients(cls, method="query_tables", frame=None):
    """Make ``cls`` return a new mock client per call; return the list they are appended to."""
    clients = []

    def make(*args, **kwargs):
        client = mock.MagicMock(name=f"client{len(clients)}")
        getattr(client, method).return_value = frame
        clients.append(client)
        return client

    cls.side_effect = make
    return clients


@pytest.mark.parametrize("target", ["sentinel", "adx"])
def test_a_client_is_built_per_signed_in_account(request, azure_profile, target):
    cls, _ = request.getfixturevalue(target)
    clients = _distinct_clients(cls, frame=[pd.DataFrame({"a": [1]})])
    snt.exec_query("T", target=target, cache=False)
    snt.exec_query("T", target=target, cache=False)
    assert len(clients) == 1
    azure_profile("bob@example.com")
    snt.exec_query("T", target=target, cache=False)
    assert len(clients) == 2  # alice's client, with its token, is not used for bob
    assert clients[0].query_tables.call_count == 2
    assert clients[1].query_tables.call_count == 1
    azure_profile()
    snt.exec_query("T", target=target, cache=False)
    assert len(clients) == 2  # alice's first client is reused
    assert clients[0].query_tables.call_count == 3
    assert clients[1].query_tables.call_count == 1


def test_the_retention_check_uses_the_client_of_the_current_account(sentinel, azure_profile):
    cls, _ = sentinel
    clients = _distinct_clients(cls, frame=[pd.DataFrame({"a": [1]})])
    snt.exec_query("T", cache=False)
    azure_profile("bob@example.com")
    snt.exec_query("T", cache=False)
    assert [c.warn_retention.call_count for c in clients] == [1, 1]


def test_clear_cache_closes_the_clients_of_every_account(sentinel, azure_profile):
    cls, _ = sentinel
    clients = _distinct_clients(cls, frame=[pd.DataFrame({"a": [1]})])
    snt.exec_query("T")
    azure_profile("bob@example.com")
    snt.exec_query("T")
    snt.clear_cache()
    assert [c.close.call_count for c in clients] == [1, 1]


@pytest.mark.parametrize("target", ["sentinel", "adx"])
def test_an_unknown_account_gets_a_single_use_client_that_is_closed(request, azure_profile, target):
    cls, _ = request.getfixturevalue(target)
    clients = _distinct_clients(cls, frame=[pd.DataFrame({"a": [1]})])
    azure_profile(None)
    snt.exec_query("T", target=target)
    snt.exec_query("T", target=target)
    # Sentinel also builds one for the retention check of each call.
    assert len(clients) == (4 if target == "sentinel" else 2)
    assert all(c.close.call_count == 1 for c in clients)
    assert _query._clients == []
    assert _query._cached_client.cache_info().currsize == 0


def test_a_single_use_client_is_closed_when_the_query_fails(sentinel, azure_profile):
    cls, _ = sentinel
    clients = _distinct_clients(cls, frame=[pd.DataFrame({"a": [1]})])
    azure_profile(None)
    with pytest.raises(QueryTimeoutError):
        cls.side_effect = None
        cls.return_value.query_tables.side_effect = QueryTimeoutError("slow")
        snt.exec_query("T")
    assert clients == []
    assert cls.return_value.close.call_count == 2  # the retention check's client and the query's


def test_a_timeout_is_remembered_for_the_account_read_when_the_window_started(
    sentinel, azure_profile
):
    key = _query.window_key("sentinel", "T", None, 300)  # alice, as the window starts
    azure_profile("bob@example.com")  # the sign-in changes while the window runs
    _query.remember_timed_out(key, 12.0, _query._generation)
    assert _query.timed_out_before(key) == 12.0
    assert _query.timed_out_before(_query.window_key("sentinel", "T", None, 300)) is None
    azure_profile()
    assert _query.timed_out_before(_query.window_key("sentinel", "T", None, 300)) == 12.0


def test_append_goes_on_a_new_line_after_kql(sentinel):
    cls, _ = sentinel
    snt.exec_query("T // note\n\n", append=" | sample 10 ")
    assert cls.return_value.query_tables.call_args.args[0] == "T // note\n| sample 10"


def test_append_to_exec_query_file_leaves_the_file_unchanged(sentinel, tmp_path):
    cls, _ = sentinel
    file = tmp_path / "q.kql"
    file.write_text("T // note\n")
    snt.exec_query_file(file, append="| sample 10")
    assert cls.return_value.query_tables.call_args.args[0] == "T // note\n| sample 10"
    assert file.read_text() == "T // note\n"


def test_append_is_part_of_the_cache_key(sentinel):
    cls, _ = sentinel
    snt.exec_query("T", append="| take 1")
    snt.exec_query("T", append="| take 2")
    snt.exec_query("T")
    assert _sdk_calls(cls) == 3
    snt.exec_query("T", append="| take 1")
    assert _sdk_calls(cls) == 3


def test_append_without_a_time_filter_keeps_the_default_timespan(sentinel):
    cls, _ = sentinel
    snt.exec_query("T", append="| take 1")
    assert cls.return_value.query_tables.call_args.args[1] == timedelta(days=1)


def test_append_with_a_time_filter_sends_no_default_timespan(sentinel):
    cls, _ = sentinel
    snt.exec_query("T", append="| where TimeGenerated > ago(1h)")
    assert cls.return_value.query_tables.call_args.args[1] is None


def test_append_is_checked_by_the_cost_guard(monkeypatch):
    from security_notebook_tools import _sentinel

    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("SENTINEL_SUBSCRIPTION_ID", "22222222-2222-2222-2222-222222222222")
    monkeypatch.setenv("SENTINEL_RESOURCE_GROUP", "rg")
    monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "sentinel-ws")
    policy = TablePolicy(
        customer_id="11111111-1111-1111-1111-111111111111",
        tables={"signinlogs": ("SigninLogs", "Analytics"), "basic_cl": ("Basic_CL", "Basic")},
    )
    with (
        mock.patch("security_notebook_tools._query.get_credential"),
        mock.patch.object(_sentinel, "LogsQueryClient") as sdk,
        mock.patch.object(_sentinel, "get_policy", return_value=policy),
        pytest.raises(ConfigurationError, match="Basic_CL"),
    ):
        snt.exec_query("SigninLogs", append="| union Basic_CL")
    sdk.return_value.query_workspace.assert_not_called()


def test_append_keeps_a_trailing_semicolon(sentinel):
    cls, _ = sentinel
    snt.exec_query("let x = 1;", append="| take 1")
    assert cls.return_value.query_tables.call_args.args[0] == "let x = 1;\n| take 1"


def test_exec_query_runs_sends_the_append_on_every_run(sentinel):
    cls, _ = sentinel
    snt.exec_query_runs("T", 2, warmup=1, append="| take 1")
    assert [c.args[0] for c in cls.return_value.query_tables.call_args_list] == ["T\n| take 1"] * 3


@pytest.mark.parametrize(
    ("append", "match"), [(5, "append must be a string"), ("  ", "append must not be blank")]
)
def test_exec_query_runs_rejects_a_bad_append(sentinel, append, match):
    cls, _ = sentinel
    with pytest.raises(ConfigurationError, match=match):
        snt.exec_query_runs("T", 2, append=append)
    cls.return_value.query_tables.assert_not_called()


def test_batch_append_ends_every_window_query(sentinel):
    cls, _ = sentinel
    snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=2), append=" | sample 10 ")
    sent = [c.args[0] for c in cls.return_value.query_tables.call_args_list]
    assert len(sent) == 2
    assert all(
        q.startswith("let BatchStart") and q.endswith(f"\n{FILTER}\n| sample 10") for q in sent
    )


def test_batch_window_filter_check_sees_the_append(sentinel):
    cls, _ = sentinel
    append = "| where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    snt.exec_batch_query("T", D0, D0 + timedelta(days=1), append=append)
    assert cls.return_value.query_tables.call_count == 1


def test_batch_rejects_a_bad_append(sentinel):
    for append in (5, "  "):
        with pytest.raises(ConfigurationError, match="append must"):
            snt.exec_batch_query(FILTER, D0, D0 + timedelta(days=1), append=append)
    sentinel[0].return_value.query_tables.assert_not_called()


def test_batch_append_is_part_of_the_cache_key(sentinel):
    cls, _ = sentinel
    end = D0 + timedelta(days=1)
    snt.exec_batch_query(FILTER, D0, end, append="| take 1")
    snt.exec_batch_query(FILTER, D0, end, append="| take 2")
    assert cls.return_value.query_tables.call_count == 2
    snt.exec_batch_query(FILTER, D0, end, append="| take 1")
    assert cls.return_value.query_tables.call_count == 2


def _kql_sent(backend):
    return [c.args[0] for c in backend.call_args_list]


def test_exec_query_replace_runs_once_per_value_set(sentinel):
    backend = sentinel[0].return_value.query_tables
    _numbered_frames(backend, 2)
    frames = snt.exec_query_replace(
        "T | where a == 'TEST' and b == 'TEST1'",
        ["TEST", "TEST1"],
        [["TESTING", "TESTER"], ["TESTING1", "TESTER1"]],
    )
    assert [f["n"][0] for f in frames] == [0, 1]
    assert _kql_sent(backend) == [
        "T | where a == 'TESTING' and b == 'TESTING1'",
        "T | where a == 'TESTER' and b == 'TESTER1'",
    ]


@pytest.mark.parametrize(
    ("replace", "values", "sent"),
    [
        ("X", "a", ["T | where c == 'a'"]),
        ("X", ["a", "b"], ["T | where c == 'a'", "T | where c == 'b'"]),
        (["X"], ["a"], ["T | where c == 'a'"]),
    ],
)
def test_exec_query_replace_accepts_single_strings(sentinel, replace, values, sent):
    backend = sentinel[0].return_value.query_tables
    assert len(snt.exec_query_replace("T | where c == 'X'", replace, values)) == len(sent)
    assert _kql_sent(backend) == sent


def test_exec_query_replace_does_not_replace_twice(sentinel):
    backend = sentinel[0].return_value.query_tables
    snt.exec_query_replace("T | where a == 'A' and b == 'B'", ["A", "B"], ["B", "C"])
    assert _kql_sent(backend) == ["T | where a == 'B' and b == 'C'"]


def test_exec_query_replace_applies_to_append(sentinel):
    backend = sentinel[0].return_value.query_tables
    snt.exec_query_replace("T", "N", "5", append="| take N")
    assert _kql_sent(backend) == ["T\n| take 5"]


@pytest.mark.parametrize(
    ("replace", "values", "message"),
    [
        ([], [], "replace must be a string or a non-empty list"),
        (["X", ""], ["a", "b"], "non-empty strings"),
        (["X", 1], ["a", "b"], "non-empty strings"),
        (["X", "X"], ["a", "b"], "must not repeat"),
        (["X", "Y"], ["a"], "one entry per string"),
        (["X", "Y"], "ab", "one entry per string"),
        (["X", "Y"], [["a", "b"], ["c"]], "same, non-zero number"),
        ("X", [], "same, non-zero number"),
        ("X", [1], "strings or lists of strings"),
        ("Z", "a", "must appear in the KQL"),
    ],
)
def test_exec_query_replace_rejects_bad_shapes(sentinel, replace, values, message):
    with pytest.raises(ConfigurationError, match=message):
        snt.exec_query_replace("T | where c == 'X' and d == 'Y'", replace, values)
    assert sentinel[0].return_value.query_tables.call_count == 0


@pytest.mark.parametrize(
    ("replace", "values"), [("X", []), (["X", "Y"], [[], []])], ids=["one", "several"]
)
def test_exec_query_replace_ignore_empty_runs_nothing(sentinel, replace, values):
    out = snt.exec_query_replace(
        "T | where c == 'X' and d == 'Y'", replace, values, ignore_empty=True
    )
    assert out == []
    assert sentinel[0].return_value.query_tables.call_count == 0


@pytest.mark.parametrize(
    ("replace", "values", "kwargs", "message"),
    [
        ([], [], {}, "non-empty list"),
        ("Z", [], {}, "must appear in the KQL"),
        (["X", "Y"], [["a"], []], {}, "same, non-zero number"),
        ("X", [], {"timeout": 0}, "timeout"),
        ("X", [], {"target": "nope"}, "Unknown target"),
        ("X", [], {"cache": 1}, "cache must be a bool"),
    ],
)
def test_exec_query_replace_ignore_empty_still_validates(
    sentinel, replace, values, kwargs, message
):
    with pytest.raises(ConfigurationError, match=message):
        snt.exec_query_replace(
            "T | where c == 'X' and d == 'Y'", replace, values, ignore_empty=True, **kwargs
        )


@pytest.mark.parametrize("bad", [1, "yes", None])
def test_exec_query_replace_ignore_empty_must_be_bool(sentinel, bad):
    with pytest.raises(ConfigurationError, match="ignore_empty must be a bool"):
        snt.exec_query_replace("T | where c == 'X'", "X", [], ignore_empty=bad)


def test_exec_query_replace_error_on_second_run_propagates(sentinel):
    backend = sentinel[0].return_value.query_tables
    backend.side_effect = [[pd.DataFrame({"a": [1]})], RuntimeError("boom")]
    with pytest.raises(Exception, match="boom"):
        snt.exec_query_replace("T | where c == 'X'", "X", ["a", "b"])
    assert backend.call_count == 2
