import contextlib
import json
import logging
import os
import sys
import types
import warnings
from unittest import mock

import pandas as pd
import pytest
from azure.monitor.query import LogsQueryPartialResult, LogsTable

from security_notebook_tools import _config as config
from security_notebook_tools import _log, _query, _sentinel
from security_notebook_tools import _tablepolicy as tp
from security_notebook_tools._tablepolicy import TablePolicy


@pytest.fixture(autouse=True)
def _log_file(tmp_path, monkeypatch):
    """Send the package's log file to a temp dir so tests never write into the repo."""
    path = tmp_path / "logs" / _log.LOG_FILE_NAME
    path.parent.mkdir()
    monkeypatch.setattr(_log, "log_file_path", lambda: path)
    yield path
    _log.close_log_file()


@pytest.fixture(autouse=True)
def azure_profile(tmp_path, monkeypatch):
    """Point ``$AZURE_CONFIG_DIR`` at a fake Azure CLI profile and return its rewriter.

    The rewriter takes ``user``, ``user_type``, ``tenant``, ``assigned`` and ``cloud``.
    The default user is ``alice@example.com``; ``user=None`` deletes the profile. Every write
    has the same mtime, so only the content tells accounts apart.
    """
    config_dir = tmp_path / "azure"
    config_dir.mkdir()
    path = config_dir / "azureProfile.json"
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(config_dir))

    def write(
        user="alice@example.com", *, user_type="user", tenant="tenant-1", assigned=None, cloud=None
    ):
        if user is None:
            path.unlink(missing_ok=True)
            return path
        subscription = {"id": "s1", "isDefault": True, "tenantId": tenant}
        subscription["user"] = {"name": user, "type": user_type}
        if assigned is not None:
            subscription["user"]["assignedIdentityInfo"] = assigned
        if cloud is not None:
            subscription["environmentName"] = cloud
        other = {"id": "s2", "isDefault": False, "tenantId": "other", "user": {"name": "x"}}
        path.write_text(json.dumps({"subscriptions": [other, subscription]}), encoding="utf-8-sig")
        os.utime(path, ns=(10**9, 10**9))  # one fixed time: a rewrite must be seen by its bytes
        return path

    write()
    return write


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, _log_file, azure_profile):
    """Keep the developer's real env vars and cached clients out of tests."""
    for var in (
        config.TENANT_ID_VAR,
        config.WORKSPACE_ID_VAR,
        config.SUBSCRIPTION_ID_VAR,
        config.RESOURCE_GROUP_VAR,
        config.WORKSPACE_NAME_VAR,
        config.CLUSTER_URI_VAR,
        config.DATABASE_VAR,
        _log._NOTEBOOK_ENV,
    ):
        monkeypatch.delenv(var, raising=False)
    _query.clear_cache()
    _log.close_log_file()
    _log_file.unlink(missing_ok=True)  # clear_cache logs; tests start with no log file
    yield
    _query.clear_cache()


@pytest.fixture(autouse=True)
def _propagate_package_logs():
    """Let ``caplog`` (a root-logger handler) see package records, unlike the package itself."""
    pkg = logging.getLogger("security_notebook_tools")
    before = pkg.propagate
    pkg.propagate = True
    yield
    pkg.propagate = before


@pytest.fixture
def displayed(monkeypatch):
    """Fake a running IPython kernel and return the list of objects passed to ``display``."""
    shown = []
    ipython = types.ModuleType("IPython")
    ipython.get_ipython = lambda: object()
    ipython_display = types.ModuleType("IPython.display")
    ipython_display.display = shown.append
    ipython_display.shown = shown
    ipython.display = ipython_display
    monkeypatch.setitem(sys.modules, "IPython", ipython)
    monkeypatch.setitem(sys.modules, "IPython.display", ipython_display)
    return shown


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


# --- result cache -------------------------------------------------------------------------------


def _sdk_calls(cls):
    return cls.return_value.query_tables.call_count


# --- retention warning --------------------------------------------------------------------------


@pytest.fixture
def retention(monkeypatch):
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


def _partial_sentinel(monkeypatch):
    """Patch the SDK so every query_workspace call returns a partial result."""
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


# --- memory bounds, timeout range, client close, timeout memory ------------------------------


def _big_frame(rows=200):
    return pd.DataFrame({"s": ["x" * 100] * rows})


WS = "11111111-1111-1111-1111-111111111111"
RID = (
    "/subscriptions/22222222-2222-2222-2222-222222222222/resourceGroups/rg"
    "/providers/Microsoft.OperationalInsights/workspaces/sentinel-ws"
)
BASE = f"https://management.azure.com{RID}"
WORKSPACE_URL = f"{BASE}?api-version=2025-07-01"
TABLES_URL = f"{BASE}/tables?api-version=2025-07-01"
SEARCHES_URL = f"{BASE}/savedSearches?api-version=2020-08-01"
TABLES = [
    ("SigninLogs", "Analytics"),
    ("AuditLogs", "Analytics"),
    ("SecurityEvent", "Analytics"),
    ("DeviceEvents", "Analytics"),  # a Defender XDR table streamed into the workspace
    ("Basic_CL", "Basic"),
    ("Aux_CL", "Auxiliary"),
    ("AuxT", "Auxiliary"),
    ("Lake_CL", "DataLake"),
    ("NoPlan_CL", None),
]
FUNCTIONS = ["MyFunc"]  # built-in parsers such as _Im_NetworkSession are NOT saved searches


def _table_item(name, plan, extra=None):
    props = ({} if plan is None else {"plan": plan}) | (extra or {})
    return {"name": name, "properties": props}


def _arm(tables=TABLES, functions=FUNCTIONS, customer_id=WS, table_pages=None, searches=None):
    """A fake ``_get_json``: URL -> payload. ``table_pages`` splits the tables over pages.

    ``searches`` are the properties of the saved searches; it replaces ``functions``.
    """
    pages = table_pages or [tables]
    if searches is None:
        searches = [{"functionAlias": f} for f in functions]
    answers = {
        WORKSPACE_URL: {"properties": {"customerId": customer_id}},
        SEARCHES_URL: {
            "value": [{"properties": props} for props in searches]
            + [{"properties": {"displayName": "plain saved search"}}]
        },
    }
    for n, page in enumerate(pages):
        url = TABLES_URL if n == 0 else f"{TABLES_URL}&$skiptoken={n}"
        payload = {"value": [_table_item(*t) for t in page]}
        if n + 1 < len(pages):
            payload["nextLink"] = f"{TABLES_URL}&$skiptoken={n + 1}"
        answers[url] = payload
    calls = []

    def get_json(client, url, deadline=None):
        calls.append(url)
        return answers[url]

    get_json.calls = calls
    return get_json


def _policy():
    with mock.patch.object(tp, "_get_json", _arm()), mock.patch.object(tp, "_arm_client"):
        return tp.get_policy(RID, WS, mock.Mock())
