"""Public functions through the real Azure SDKs, with only the HTTP layer and sign-in faked."""

import io
import json
import re
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import pandas as pd
import pytest
import requests
from azure.core.credentials import AccessToken
from azure.kusto.data._cloud_settings import CloudSettings
from conftest import RID, SEARCHES_URL, TABLES_URL, WORKSPACE_URL, WS, _arm
from urllib3 import HTTPResponse

import security_notebook_tools as snt
from security_notebook_tools import _auth
from security_notebook_tools._exceptions import (
    ConfigurationError,
    PartialResultError,
    QueryConnectionError,
    QueryError,
)

ARM_URLS = [WORKSPACE_URL, TABLES_URL, SEARCHES_URL]
LOGS_HOST = "api.loganalytics.io"
CLUSTER = "https://env.kusto.windows.net"
WORKSPACE_CLUSTER = f"https://ade.loganalytics.io{RID}"
BATCH_KQL = "SigninLogs | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
START = datetime(2024, 1, 1, tzinfo=UTC)


def _logs_answer(columns, rows, **extra):
    table = {
        "name": "PrimaryResult",
        "columns": [{"name": name, "type": kql_type} for name, kql_type in columns],
        "rows": rows,
    }
    return {"tables": [table], **extra}


def _kusto_frame(table_id, kind, columns, rows):
    return {
        "FrameType": "DataTable",
        "TableId": table_id,
        "TableKind": kind,
        "TableName": kind,
        "Columns": [{"ColumnName": name, "ColumnType": kql_type} for name, kql_type in columns],
        "Rows": rows,
    }


def _kusto_answer(columns, rows, errors=()):
    status = [("ClientRequestId", "string"), ("Level", "int"), ("Payload", "string")]
    return [
        {"FrameType": "DataSetHeader", "IsProgressive": False, "Version": "v2.0"},
        _kusto_frame(0, "PrimaryResult", columns, rows),
        _kusto_frame(1, "QueryCompletionInformation", status, [["id", 2, e] for e in errors]),
        {"FrameType": "DataSetCompletion", "HasErrors": False, "Cancelled": False},
    ]


def _window(body):
    """The start and end of the batch window that a sent query defines."""
    start, end = re.findall(r"let Batch(?:Start|End) = datetime\(\"?([^)\"]+)", body["query"])
    return pd.Timestamp(start), pd.Timestamp(end)


class FakeAzure:
    """Answers every HTTP request of the SDKs and records it.

    ``answers`` are the query services' replies: each is a JSON body, a ``(status, body)`` pair,
    an exception to raise, or a function of the request. The last one repeats.
    """

    def __init__(self):
        self.arm = _arm()
        self.arm_status = 200
        self.answers = [_logs_answer([("a", "long")], [[1]])]
        self.requests = []

    @property
    def queries(self):
        """The JSON bodies sent to a query service, in order."""
        return [json.loads(r.body) for r in self.requests if r.method == "POST"]

    @property
    def arm_urls(self):
        return [r.url for r in self.requests if r.url.startswith("https://management.azure.com/")]

    def _answer(self, request):
        if request.url in ARM_URLS:
            return self.arm_status, self.arm(None, request.url)
        if request.method != "POST":
            raise AssertionError(f"unexpected request: {request.method} {request.url}")
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if callable(answer):
            answer = answer(request)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, tuple) else (200, answer)

    def send(self, adapter, request, **kwargs):
        self.requests.append(request)
        status, body = self._answer(request)
        headers = {"Content-Type": "application/json"}
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response.url = request.url
        response.request = request
        response.connection = adapter
        response.raw = HTTPResponse(
            io.BytesIO(json.dumps(body).encode()), headers, status, preload_content=False
        )
        return response


class FakeCliCredential:
    """Stands in for ``AzureCliCredential``: the token names the scope it was asked for."""

    def __init__(self, **kwargs):
        pass

    def get_token(self, *scopes, **kwargs):
        return AccessToken(f"SECRET-{scopes[0]}", int(time.time()) + 3600)


@pytest.fixture
def azure(sentinel_env, monkeypatch):
    fake = FakeAzure()
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda adapter, request, **kwargs: fake.send(adapter, request, **kwargs),
    )
    monkeypatch.setattr(_auth, "AzureCliCredential", FakeCliCredential)
    # The Kusto SDK looks up each cluster's cloud once per process.
    known = dict.fromkeys((CLUSTER, "https://ade.loganalytics.io"), CloudSettings.DEFAULT_CLOUD)
    monkeypatch.setattr(CloudSettings, "_cloud_cache", known)
    return fake


@pytest.fixture
def cluster(azure, monkeypatch):
    monkeypatch.setenv("ADX_CLUSTER_URI", CLUSTER)
    monkeypatch.setenv("ADX_DATABASE", "db1")
    azure.answers = [_kusto_answer([("a", "long")], [[1]])]
    return azure


# --- Sentinel -------------------------------------------------------------------------------------


def test_sentinel_query_checks_the_plans_then_returns_typed_columns(azure):
    azure.answers = [
        _logs_answer(
            [("t", "datetime"), ("n", "long"), ("s", "string"), ("d", "dynamic")],
            [["2024-01-01T00:00:00Z", 2**53 + 1, "x", '{"k": 1}'], [None, None, None, None]],
        )
    ]
    df = snt.exec_query("SigninLogs", timedelta(hours=1), timeout=120, parse_dynamic=True)

    assert df["t"][0] == pd.Timestamp("2024-01-01", tz="UTC")
    assert df["n"][0] == 2**53 + 1 and df["n"].isna()[1]
    assert df["d"][0] == {"k": 1}
    assert [r.url for r in azure.requests[:3]] == ARM_URLS
    [query] = azure.requests[3:]
    assert urlsplit(query.url).hostname == LOGS_HOST and WS in query.url
    assert "wait=120" in query.headers["Prefer"]
    [body] = azure.queries
    assert body["query"] == "SigninLogs"
    assert body["timespan"] == "PT3600.0S"


def test_each_service_gets_a_token_for_its_own_scope(azure):
    snt.exec_query("SigninLogs")
    tokens = {urlsplit(r.url).hostname: r.headers["Authorization"] for r in azure.requests}
    assert tokens == {
        "management.azure.com": "Bearer SECRET-https://management.azure.com/.default",
        LOGS_HOST: f"Bearer SECRET-https://{LOGS_HOST}/.default",
    }


@pytest.mark.parametrize("target", ["sentinel", "adx"])
@pytest.mark.parametrize(
    "kql", ["Basic_CL", "SigninLogs | join (Aux_CL) on a", "union Sign*", "Unknown_CL"]
)
def test_cost_guard_stops_a_query_before_it_is_sent(azure, monkeypatch, target, kql):
    monkeypatch.setenv("ADX_CLUSTER_URI", WORKSPACE_CLUSTER)
    with pytest.raises(ConfigurationError, match="not sent"):
        snt.exec_query(kql, target=target)
    assert azure.arm_urls == ARM_URLS
    assert azure.queries == []


def test_nothing_is_sent_when_the_plans_cannot_be_read(azure):
    azure.arm_status = 403
    with pytest.raises(QueryError, match="HTTP 403"):
        snt.exec_query("SigninLogs")
    assert azure.queries == []


def test_a_batch_rejected_by_the_cost_guard_sends_no_window(azure):
    with pytest.raises(ConfigurationError, match="Basic_CL"):
        snt.exec_batch_query(
            BATCH_KQL.replace("SigninLogs", "Basic_CL"), START, START + timedelta(days=3)
        )
    assert azure.queries == []


def test_results_and_plans_are_cached_until_cleared(azure):
    first = snt.exec_query("SigninLogs")
    first["a"] = 99  # a caller's change must not reach the cache
    assert snt.exec_query("SigninLogs")["a"].tolist() == [1]
    assert len(azure.queries) == 1

    snt.exec_query("SigninLogs", cache=False)
    assert len(azure.queries) == 2
    assert azure.arm_urls == ARM_URLS

    snt.clear_cache()
    snt.exec_query("SigninLogs")
    assert len(azure.queries) == 3
    assert azure.arm_urls == ARM_URLS * 2


def test_another_signed_in_account_does_not_see_cached_results(azure, azure_profile):
    snt.exec_query("SigninLogs")
    azure_profile("bob@example.com")
    snt.exec_query("SigninLogs")
    assert len(azure.queries) == 2
    assert azure.arm_urls == ARM_URLS * 2


@pytest.mark.parametrize("max_workers", [1, 3])
def test_batch_sends_adjoining_windows_and_merges_them_in_order(azure, max_workers):
    def one_row(request):
        start, _ = _window(json.loads(request.body))
        return _logs_answer([("day", "datetime")], [[start.isoformat()]])

    azure.answers = [one_row]
    end = START + timedelta(days=3)
    df = snt.exec_batch_query(BATCH_KQL, START, end, max_workers=max_workers)

    assert df["day"].tolist() == [pd.Timestamp(START) + timedelta(days=n) for n in range(3)]
    assert sorted(map(_window, azure.queries)) == [
        (pd.Timestamp(START) + timedelta(days=n), pd.Timestamp(START) + timedelta(days=n + 1))
        for n in range(3)
    ]
    assert azure.arm_urls == ARM_URLS  # the plans are read once for the whole batch


def test_batch_aggregates_rows_across_windows(azure):
    azure.answers = [_logs_answer([("u", "string"), ("n", "long")], [["alice", 2], ["bob", 1]])]
    df = snt.exec_batch_query(
        f"{BATCH_KQL} | summarize n=count() by u",
        START,
        START + timedelta(days=3),
        merge_on="u",
        agg_column="n",
    )
    assert dict(zip(df["u"], df["n"], strict=True)) == {"alice": 6, "bob": 3}


def test_kql_error_shows_the_message_and_position(azure):
    inner = {"code": "SYN0002", "message": "Query could not be parsed", "line": 1, "pos": 13}
    azure.answers = [
        (
            400,
            {
                "error": {
                    "code": "BadArgumentError",
                    "message": "The request had some invalid properties",
                    "innererror": {
                        "code": "SyntaxError",
                        "message": "A syntax error",
                        "innererror": inner,
                    },
                }
            },
        )
    ]
    with pytest.raises(QueryError, match="Query could not be parsed") as info:
        snt.exec_query("SigninLogs | where a ==")
    assert "line 1" in str(info.value)
    assert len(azure.queries) == 1


def test_a_transient_failure_is_retried(azure):
    azure.answers = [(503, {"error": {"code": "ServiceUnavailable", "message": "busy"}})]
    azure.answers.append(_logs_answer([("a", "long")], [[7]]))
    assert snt.exec_query("SigninLogs")["a"].tolist() == [7]
    assert len(azure.queries) == 2


def test_partial_result_warns_is_flagged_and_is_not_cached(azure):
    error = {"code": "PartialError", "message": "limit reached", "details": []}
    azure.answers = [_logs_answer([("a", "long")], [[1]], error=error)]
    with pytest.warns(UserWarning, match="partial"):
        df = snt.exec_query("SigninLogs")
    assert df["a"].tolist() == [1] and df.attrs["partial"] is True

    with pytest.raises(PartialResultError) as info:
        snt.exec_query("SigninLogs", raise_on_partial=True)
    assert info.value.partial_data[0]["a"].tolist() == [1]
    assert len(azure.queries) == 2


def test_log_file_has_no_token_query_text_or_result_values(azure, _log_file):
    azure.answers = [_logs_answer([("a", "string")], [["SECRET-result"]])]
    snt.exec_query("SigninLogs | where a == 'SECRET-literal'")
    azure.answers = [(400, {"error": {"code": "BadRequest", "message": "'SECRET-echo'"}})]
    with pytest.raises(QueryError):
        snt.exec_query("SigninLogs | where a == 'SECRET-other'")
    log = _log_file.read_text(encoding="utf-8")
    assert "exec_query" in log
    assert "SECRET" not in log and WS not in log


# --- Azure Data Explorer --------------------------------------------------------------------------


def test_adx_query_is_read_only_and_returns_typed_columns(cluster):
    cluster.answers = [
        _kusto_answer(
            [("t", "datetime"), ("n", "long"), ("d", "dynamic")],
            [["2024-01-01T00:00:00Z", 5, {"k": [1]}]],
        )
    ]
    df = snt.exec_query("T", target="adx", timeout=90)

    assert df["t"][0] == pd.Timestamp("2024-01-01", tz="UTC")
    assert df["n"].tolist() == [5]
    [request] = cluster.requests  # a real cluster has no table plans to check
    assert request.url == f"{CLUSTER}/v2/rest/query"
    [body] = cluster.queries
    assert (body["db"], body["csl"]) == ("db1", "T")
    options = json.loads(body["properties"])["Options"]
    assert options["request_readonly"] is True
    assert options["servertimeout"] == "0:01:30"


def test_adx_management_command_other_than_show_is_not_sent(cluster):
    with pytest.raises(ConfigurationError, match="read-only"):
        snt.exec_query(".drop table T", target="adx")
    assert cluster.requests == []


def test_adx_workspace_url_is_cost_checked_then_queried(cluster, monkeypatch):
    monkeypatch.setenv("ADX_CLUSTER_URI", WORKSPACE_CLUSTER)
    monkeypatch.delenv("ADX_DATABASE")
    assert snt.exec_query("SigninLogs", target="adx")["a"].tolist() == [1]
    assert [r.url for r in cluster.requests[:3]] == ARM_URLS
    assert cluster.requests[3].url.startswith(WORKSPACE_CLUSTER)
    assert cluster.queries[0]["db"] == "sentinel-ws"


def test_adx_truncated_result_warns_and_is_flagged(cluster):
    cluster.answers = [_kusto_answer([("a", "long")], [[1]], errors=["too many records"])]
    with pytest.warns(UserWarning, match="partial"):
        df = snt.exec_query("T", target="adx")
    assert df.attrs["partial"] is True


def test_adx_kql_error_shows_the_message(cluster):
    message = "Semantic error: SEM0100: 'where' operator: Failed to resolve column 'x'"
    error = {"code": "General_BadRequest", "message": "Request is invalid", "@message": message}
    error["@type"] = "Kusto.Data.Exceptions.SemanticException"
    cluster.answers = [(400, {"error": error})]
    with pytest.raises(QueryError, match="Failed to resolve column 'x'"):
        snt.exec_query("T | where x == 1", target="adx")


def test_adx_network_failure_is_a_connection_error(cluster):
    cluster.answers = [requests.exceptions.ConnectionError("reset")]
    with pytest.raises(QueryConnectionError, match="could not reach the service"):
        snt.exec_query("T", target="adx")


# --- query files ----------------------------------------------------------------------------------


def test_query_file_runs_once_per_value_and_the_results_can_be_merged(azure, tmp_path):
    path = tmp_path / "signins.kql"
    path.write_text("SigninLogs | where Region == '{R}' | summarize n=count() by u, Region")

    def by_region(request):
        region = re.search(r"'(\w+)'", json.loads(request.body)["query"])[1]
        rows = [["alice", region, 2], ["bob", region, 1]]
        return _logs_answer([("u", "string"), ("Region", "string"), ("n", "long")], rows)

    azure.answers = [by_region]
    frames = snt.exec_query_file_replace(path, "{R}", ["eu", "us"])
    totals = snt.merge_dataframe(pd.concat(frames, ignore_index=True), merge_on="u", agg_column="n")
    assert dict(zip(totals["u"], totals["n"], strict=True)) == {"alice": 4, "bob": 2}
