import logging
import threading
import time
import warnings
from datetime import UTC, datetime, timedelta
from unittest import mock

import pandas as pd
import pytest
from azure.monitor.query import LogsQueryPartialResult, LogsTable
from conftest import (
    _big_frame,
    _partial_sentinel,
    _retention_warnings,
    _sdk_calls,
)

import security_notebook_tools as snt
from security_notebook_tools import _auth, _query, _sentinel
from security_notebook_tools._auth import account_key
from security_notebook_tools._exceptions import (
    ConfigurationError,
    PartialResultError,
    QueryError,
    QueryTimeoutError,
)
from security_notebook_tools._query import _copies
from security_notebook_tools._tablepolicy import TablePolicy

D0 = datetime(2026, 1, 1, tzinfo=UTC)

PUBLIC = {
    "clear_cache",
    "compare_performance",
    "exec_batch_query",
    "exec_query",
    "exec_query_file",
    "exec_query_file_replace",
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


@pytest.fixture
def sentinel_env(monkeypatch):
    for name, value in (
        ("SENTINEL_WORKSPACE_ID", "11111111-1111-1111-1111-111111111111"),
        ("SENTINEL_SUBSCRIPTION_ID", "22222222-2222-2222-2222-222222222222"),
        ("SENTINEL_RESOURCE_GROUP", "rg"),
        ("SENTINEL_WORKSPACE_NAME", "sentinel-ws"),
    ):
        monkeypatch.setenv(name, value)


RID = (
    "/subscriptions/22222222-2222-2222-2222-222222222222/resourceGroups/rg"
    "/providers/Microsoft.OperationalInsights/workspaces/sentinel-ws"
)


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


# --- result cache -------------------------------------------------------------------------------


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


def _other_workspace(monkeypatch):
    monkeypatch.setenv("SENTINEL_WORKSPACE_ID", "33333333-3333-3333-3333-333333333333")
    monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "other")
    rid = RID.replace("sentinel-ws", "other")
    monkeypatch.setattr("security_notebook_tools._query.resolve_workspace_resource_id", lambda: rid)
    snt.exec_query("T")


@pytest.mark.parametrize(
    "different_call",
    [
        lambda mp: snt.exec_query("T2"),
        lambda mp: snt.exec_query("T", timedelta(days=2)),
        lambda mp: snt.exec_query("T", timeout=60),
        _other_workspace,
    ],
    ids=["kql", "timespan", "timeout", "workspace"],
)
def test_different_inputs_miss(sentinel, monkeypatch, different_call):
    cls, _ = sentinel
    snt.exec_query("T")
    different_call(monkeypatch)
    assert _sdk_calls(cls) == 2


def test_naive_and_utc_datetimes_for_one_instant_share_a_cache_entry(sentinel):
    cls, _ = sentinel
    start, end = datetime(2026, 1, 1), datetime(2026, 1, 2)
    snt.exec_query("T", (start, end))
    snt.exec_query("T", (start.replace(tzinfo=UTC), end.replace(tzinfo=UTC)))
    assert _sdk_calls(cls) == 1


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


def test_partial_results_are_not_cached_and_warn(sentinel_env):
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


# --- retention warning --------------------------------------------------------------------------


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
    with mock.patch.object(_sentinel, "get_policy", side_effect=RuntimeError("boom")):
        # The query itself (check_sentinel_query is mocked here) still runs.
        df = snt.exec_query("Syslog", timedelta(days=120))
    assert list(df.columns) == ["a"]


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
    stack, sdk = _partial_sentinel(monkeypatch)
    with stack:
        for _ in range(2):
            with pytest.raises(PartialResultError, match="partial results: boom") as ei:
                snt.exec_query("T", raise_on_partial=True)
            assert ei.value.partial_error == "boom"
            assert ei.value.partial_data[0].loc[0, "a"] == 1
        assert sdk.return_value.query_workspace.call_count == 2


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


def test_partial_result_with_no_tables(monkeypatch):
    stack, sdk = _partial_sentinel(monkeypatch)
    sdk.return_value.query_workspace.return_value = LogsQueryPartialResult(
        partial_data=[], partial_error="boom"
    )
    with stack, pytest.warns(UserWarning, match="boom"):
        df = snt.exec_query("T")
    assert df.empty
    assert df.attrs["partial"] is True


def test_raise_on_partial_passes_a_complete_adx_result(adx):
    assert snt.exec_query("T", target="adx", raise_on_partial=True).attrs["partial"] is False


def test_detach_containers_with_a_non_range_index_and_kql_types():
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
    pd.testing.assert_frame_equal(snt.exec_query("T | take 1"), plain)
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


def test_unknown_account_remembers_no_timed_out_window(sentinel, azure_profile):
    azure_profile(None)
    key = _query.window_key("sentinel", "T", None, 300)
    assert key[0] is None
    _query.remember_timed_out(key, 42.0, _query._generation)
    assert not _query._timed_out
    azure_profile()
    assert _query.timed_out_before(_query.window_key("sentinel", "T", None, 300)) is None


def test_clear_cache_reads_the_profile_again(azure_profile):
    key = _auth.account_key()
    assert _auth._account[1] == key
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
    with mock.patch.object(_sentinel, "LogsQueryClient") as sdk:
        client = _sentinel.SentinelClient(
            "11111111-1111-1111-1111-111111111111", mock.Mock(), resource_id=RID
        )
        _query._clients[("real",)] = client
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
    assert len(_query._clients) == 0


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


def test_append_is_checked_by_the_cost_guard(sentinel_env):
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


# --- review fixes ------------------------------------------------------------------------------


def test_exec_query_replace_requires_each_placeholder_as_the_substitution_sees_it(sentinel):
    # "TEST" only occurs inside "TEST1", which the substitution reads as the longer placeholder.
    with pytest.raises(ConfigurationError, match="must appear"):
        snt.exec_query_replace("T | where a == 'TEST1'", ["TEST", "TEST1"], ["x", "y"])
    sentinel[0].return_value.query_tables.assert_not_called()


def test_exec_query_replace_never_rereads_a_substituted_value(sentinel):
    backend = sentinel[0].return_value.query_tables
    snt.exec_query_replace(
        "T | where a == 'A' and b == 'AB'", ["A", "AB"], [["1", "AB"], ["2", "A"]]
    )
    assert _kql_sent(backend) == [
        "T | where a == '1' and b == '2'",
        "T | where a == 'AB' and b == 'A'",
    ]


def test_exec_query_replace_rejects_a_placeholder_missing_from_the_kql(sentinel):
    with pytest.raises(ConfigurationError, match="must appear"):
        snt.exec_query_replace("T", ["A", "B"], ["x", "y"])
    sentinel[0].return_value.query_tables.assert_not_called()


def test_nbytes_counts_nested_dynamic_values():
    flat = pd.DataFrame({"P": ["x"] * 50})
    nested = pd.DataFrame({"P": [{"k": ["v" * 100] * 10} for _ in range(50)]})
    assert _query._nbytes((nested,)) > 10 * _query._nbytes((flat,))


def test_client_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(_query, "MAX_CLIENTS", 2)
    built = [object() for _ in range(3)]
    for index, client in enumerate(built):
        _query._cached_client(f"acct{index}", lambda *args, client=client: client, index)
    assert len(_query._clients) == 2


def test_clear_cache_runs_every_step_and_raises_the_first_error(sentinel, monkeypatch):
    steps = []

    def failing(name):
        def step():
            steps.append(name)
            raise RuntimeError(name)

        return step

    with (
        mock.patch.object(_query, "clear_credential_cache", failing("credential")),
        mock.patch.object(_query, "clear_policy_cache", failing("policy")),
        mock.patch.object(_query, "clear_root_cache", lambda: steps.append("root")),
        pytest.raises(RuntimeError, match="credential"),
    ):
        snt.clear_cache()
    assert steps == ["credential", "policy", "root"]


def test_one_account_key_serves_every_cache_key_of_a_call(sentinel, azure_profile, monkeypatch):
    real = _query.account_key
    seen = []

    def key():
        seen.append(real())
        return seen[-1]

    monkeypatch.setattr(_query, "account_key", key)
    first = snt.exec_query("T")
    assert len(seen) == 2  # once for the call's key, once to check the account did not change
    assert snt.exec_query("T").equals(first)
    assert _sdk_calls(sentinel[0]) == 1


def test_a_call_keys_its_client_by_the_account_read_when_it_started(sentinel, monkeypatch):
    # Exactly two reads are allowed: the call's key, then the did-the-account-change check. A
    # third (say, a retention or client lookup reading the key again) raises StopIteration.
    monkeypatch.setattr(_query, "account_key", mock.Mock(side_effect=["start", "changed"]))
    snt.exec_query("T")
    assert {key[0] for key in _query._clients} == {"start"}
    assert not _query._results  # the account changed mid-call, so the result is not cached


@pytest.mark.parametrize(
    "call",
    [
        lambda: snt.exec_query("SigninLogs", append="| union Basic_CL"),
        lambda: snt.exec_query("Basic_CL"),
        lambda: snt.exec_query_runs("Basic_CL", 1, warmup=0),
        lambda: snt.exec_query_replace("Basic_CL | where a == 'X'", "X", "y"),
        lambda: snt.exec_batch_query(
            "Basic_CL | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd",
            datetime(2026, 1, 1, tzinfo=UTC),
        ),
    ],
    ids=["exec_query", "exec_query_basic", "exec_query_runs", "exec_query_replace", "batch"],
)
def test_every_entry_point_is_checked_by_the_cost_guard(sentinel_env, call):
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
        call()
    sdk.return_value.query_workspace.assert_not_called()


def _dynamic_frame():
    frame = pd.DataFrame({"P": ['{"a": [1, 2]}', "plain", None, {"b": 1}], "S": ['{"a": 1}'] * 4})
    frame.attrs["kql_types"] = {"P": "dynamic", "S": "string"}
    return frame


def test_parse_dynamic_loads_json_text_in_dynamic_columns_only(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.return_value = [_dynamic_frame()]
    df = snt.exec_query("T", parse_dynamic=True)
    assert df["P"].tolist() == [{"a": [1, 2]}, "plain", None, {"b": 1}]
    assert df["S"].tolist() == ['{"a": 1}'] * 4


def test_parse_dynamic_is_off_by_default_and_leaves_the_cache_as_text(sentinel):
    cls, _ = sentinel
    cls.return_value.query_tables.return_value = [_dynamic_frame()]
    snt.exec_query("T", parse_dynamic=True)
    df = snt.exec_query("T")
    assert _sdk_calls(cls) == 1
    assert df.loc[0, "P"] == '{"a": [1, 2]}'


def test_parse_dynamic_must_be_a_bool(sentinel):
    with pytest.raises(ConfigurationError, match="parse_dynamic must be a bool"):
        snt.exec_query("T", parse_dynamic=1)


def test_parse_dynamic_reaches_file_and_replace_runs(sentinel, tmp_path):
    cls, _ = sentinel
    cls.return_value.query_tables.return_value = [_dynamic_frame()]
    path = tmp_path / "q.kql"
    path.write_text("T | where x == 'X'")
    frames = [
        snt.exec_query_file(path, parse_dynamic=True),
        *snt.exec_query_replace("T | where x == 'X'", "X", ["1"], parse_dynamic=True),
        *snt.exec_query_file_replace(path, "X", ["2"], parse_dynamic=True),
    ]
    assert [df.loc[0, "P"] for df in frames] == [{"a": [1, 2]}] * 3
