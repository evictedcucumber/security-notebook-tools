import errno
import logging
import socket
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from unittest import mock

import pytest
from azure.core.exceptions import (
    AzureError,
    ClientAuthenticationError,
    DecodeError,
    HttpResponseError,
    ODataV4Format,
    ServiceRequestError,
    ServiceRequestTimeoutError,
    ServiceResponseError,
    ServiceResponseTimeoutError,
    TooManyRedirectsError,
)
from azure.identity import CredentialUnavailableError
from azure.monitor.query import (
    LogsQueryError,
    LogsQueryPartialResult,
    LogsQueryResult,
    LogsTable,
)

from security_notebook_tools import _sentinel
from security_notebook_tools._auth import account_key
from security_notebook_tools._exceptions import (
    ConfigurationError,
    PartialResultError,
    QueryConnectionError,
    QueryError,
    QueryThrottledError,
    QueryTimeoutError,
    QueryTransientError,
)
from security_notebook_tools._log import debug_scope
from security_notebook_tools._sentinel import SentinelClient, _table_to_df
from security_notebook_tools._tablepolicy import TablePolicy

WS = "11111111-1111-1111-1111-111111111111"
RID = (
    "/subscriptions/22222222-2222-2222-2222-222222222222/resourceGroups/rg"
    "/providers/Microsoft.OperationalInsights/workspaces/sentinel-ws"
)
POLICY = TablePolicy(
    WS,
    tables={"t": ("T", "Analytics"), "u": ("U", "Analytics"), "aux_cl": ("Aux_CL", "Auxiliary")},
)


def _table(name="T"):
    return LogsTable(
        name=name,
        columns=["TimeGenerated", "Msg"],
        columns_types=["datetime", "string"],
        rows=[["2024-01-01T00:00:00Z", "hi"], ["2024-01-02T00:00:00Z", "yo"]],
    )


def test_client_keeps_idle_connections_alive():
    with mock.patch("security_notebook_tools._sentinel.LogsQueryClient") as sdk:
        SentinelClient(WS, credential=mock.Mock(), resource_id=RID)
    session = sdk.call_args.kwargs["transport"].session
    for scheme in ("https://", "http://"):
        adapter = session.get_adapter(scheme + "api.loganalytics.io")
        options = adapter.poolmanager.connection_pool_kw["socket_options"]
        assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in options
        assert (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1) in options  # urllib3's default is kept
        assert adapter.max_retries.total is False
    if hasattr(socket, "TCP_KEEPIDLE"):
        assert (socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30) in options


def test_close_closes_the_sdk_client():
    with mock.patch("security_notebook_tools._sentinel.LogsQueryClient") as sdk:
        client = SentinelClient(WS, credential=mock.Mock(), resource_id=RID)
    sdk.return_value.close.assert_not_called()
    client.close()
    sdk.return_value.close.assert_called_once_with()


def test_query_on_a_closed_client_is_a_query_error_without_a_request():
    with mock.patch("security_notebook_tools._sentinel.LogsQueryClient") as sdk:
        client = SentinelClient(WS, credential=mock.Mock(), resource_id=RID)
        client.close()
        with (
            mock.patch.object(_sentinel, "get_policy", return_value=POLICY),
            pytest.raises(QueryError, match="client was closed"),
        ):
            client.query_tables("T", server_timeout=5)
    sdk.return_value.query_workspace.assert_not_called()


def test_close_lets_a_request_already_running_finish():
    started, release = threading.Event(), threading.Event()
    with mock.patch("security_notebook_tools._sentinel.LogsQueryClient") as sdk:
        client = SentinelClient(WS, credential=mock.Mock(), resource_id=RID)

        def slow(*args, **kwargs):
            started.set()
            release.wait(5)
            return LogsQueryResult(tables=[_table()])

        sdk.return_value.query_workspace.side_effect = slow
        outcome = {}

        def run():
            with mock.patch.object(_sentinel, "get_policy", return_value=POLICY):
                outcome["tables"] = client.query_tables("T", server_timeout=30)

        thread = threading.Thread(target=run)
        thread.start()
        assert started.wait(5)
        client.close()
        release.set()
        thread.join(5)
    assert len(outcome["tables"]) == 1


def _azure_core_closed_message():
    """The ValueError text azure-core raises when a closed transport is opened again."""
    transport = _sentinel._keepalive_transport()
    transport.open()
    transport.close()
    with pytest.raises(ValueError) as error:
        transport.open()
    return str(error.value)


def test_sdk_failure_on_a_closed_transport_is_reported_as_a_closed_client():
    with mock.patch("security_notebook_tools._sentinel.LogsQueryClient") as sdk:
        client = SentinelClient(WS, credential=mock.Mock(), resource_id=RID)
        message = _azure_core_closed_message()

        def closed_while_sending(*args, **kwargs):
            client.close()  # as clear_cache() does, between the SDK's retries
            raise ValueError(message)

        sdk.return_value.query_workspace.side_effect = closed_while_sending
        with pytest.raises(QueryError, match="client was closed"):
            client._run("T", None, None)


def test_value_error_on_an_open_client_is_not_reported_as_closed():
    with mock.patch("security_notebook_tools._sentinel.LogsQueryClient") as sdk:
        client = SentinelClient(WS, credential=mock.Mock(), resource_id=RID)
        sdk.return_value.query_workspace.side_effect = ValueError("other")
        with pytest.raises(ValueError, match="other"):
            client._run("T", None, None)


def test_value_error_of_a_closed_client_that_is_not_the_closed_transport_propagates():
    with mock.patch("security_notebook_tools._sentinel.LogsQueryClient") as sdk:
        client = SentinelClient(WS, credential=mock.Mock(), resource_id=RID)

        def closed_while_sending(*args, **kwargs):
            client.close()
            raise ValueError("bad timespan")

        sdk.return_value.query_workspace.side_effect = closed_while_sending
        with pytest.raises(ValueError, match="bad timespan"):
            client._run("T", None, None)


def test_closed_transport_message_is_the_one_azure_core_raises():
    assert _azure_core_closed_message().startswith(_sentinel._TRANSPORT_CLOSED)


def test_closed_transport_value_error_of_an_open_client_propagates():
    with mock.patch("security_notebook_tools._sentinel.LogsQueryClient") as sdk:
        client = SentinelClient(WS, credential=mock.Mock(), resource_id=RID)
        sdk.return_value.query_workspace.side_effect = ValueError(_azure_core_closed_message())
        with pytest.raises(ValueError, match="already been closed"):
            client._run("T", None, None)


def test_keepalive_is_set_on_a_real_connection():
    server = socket.create_server(("127.0.0.1", 0))
    try:
        transport = _sentinel._keepalive_transport()
        url = f"http://127.0.0.1:{server.getsockname()[1]}/"
        pool = transport.session.get_adapter(url).poolmanager.connection_from_url(url)
        conn = pool._new_conn()
        conn.connect()
        assert conn.sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 1
        conn.close()
        transport.close()
    finally:
        server.close()


@pytest.fixture
def client():
    with (
        mock.patch("security_notebook_tools._sentinel.LogsQueryClient") as m,
        mock.patch(
            "security_notebook_tools._sentinel.get_policy",
            return_value=replace(POLICY, account=account_key()),
        ) as gp,
    ):
        c = SentinelClient(WS, credential=mock.Mock(), resource_id=RID)
        c._mock = m.return_value
        c._get_policy = gp
        yield c


def test_success(client):
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table(), _table("U")])
    df = client.query("T | take 2")
    assert list(df.columns) == ["TimeGenerated", "Msg"]
    assert len(df) == 2
    assert str(df["TimeGenerated"].dtype).startswith("datetime64")
    assert df["TimeGenerated"].dt.tz is not None
    kwargs = client._mock.query_workspace.call_args.kwargs
    assert kwargs["timespan"] is None
    assert "headers" not in kwargs
    assert len(client.query_tables("T")) == 2


def test_timespan_tuple_and_timeout(client):
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    span = (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 2, tzinfo=UTC))
    client.query("T", span, server_timeout=60)
    kwargs = client._mock.query_workspace.call_args.kwargs
    assert kwargs["timespan"] == span
    assert kwargs["server_timeout"] == 60
    assert kwargs["read_timeout"] == 90
    assert kwargs["timeout"] == 90  # azure-core's retry budget equals the total deadline


def test_timeout_above_azure_core_default_raises_read_timeout(client):
    # azure-core's HTTP read timeout defaults to 300 s, below a 600 s server_timeout.
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    client.query("T", server_timeout=600)
    assert client._mock.query_workspace.call_args.kwargs["read_timeout"] == 630


def test_no_timeout_keeps_transport_default(client):
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    client.query("T")
    kwargs = client._mock.query_workspace.call_args.kwargs
    assert "read_timeout" not in kwargs
    assert "timeout" not in kwargs  # no server_timeout, no total deadline


def test_no_tables(client):
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[])
    assert client.query("T").empty


def test_partial_warns(client):
    client._mock.query_workspace.return_value = LogsQueryPartialResult(
        partial_data=[_table()], partial_error="boom"
    )
    with pytest.warns(UserWarning, match="partial") as record:
        df = client.query("T")
    assert len(df) == 2
    assert record[0].filename == __file__  # the caller, not a package frame


def test_partial_raises(client):
    client._mock.query_workspace.return_value = LogsQueryPartialResult(
        partial_data=[_table()], partial_error="boom"
    )
    with pytest.raises(PartialResultError, match="partial results: boom") as ei:
        client.query("T", raise_on_partial=True)
    assert isinstance(ei.value, QueryError)
    assert ei.value.partial_error == "boom"
    assert [t.name for t in ei.value.partial_data] == ["T"]
    assert [row[1] for row in ei.value.partial_data[0].rows] == ["hi", "yo"]


def test_failure(client):
    client._mock.query_workspace.side_effect = HttpResponseError(message="bad kql")
    with pytest.raises(QueryError, match="bad kql"):
        client.query("T")


def test_throttled_maps_to_query_throttled_error(client):
    response = mock.Mock(status_code=429, reason="Too Many Requests")
    client._mock.query_workspace.side_effect = HttpResponseError(
        message="Too many requests", response=response
    )
    with pytest.raises(QueryThrottledError, match="Sentinel query failed: Too many requests") as ei:
        client.query("T")
    assert isinstance(ei.value, QueryError)


@pytest.mark.parametrize("status", [None, 400, 403, 500, 503])
def test_other_http_errors_are_not_throttling(client, status):
    response = mock.Mock(status_code=status, reason="x") if status else None
    client._mock.query_workspace.side_effect = HttpResponseError(message="nope", response=response)
    with pytest.raises(QueryError, match="nope") as ei:
        client.query("T")
    assert not isinstance(ei.value, QueryThrottledError)


def _reset_error(cls):
    exc = cls("Connection aborted.")
    exc.__cause__ = ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")
    return exc


@pytest.mark.parametrize("cls", [ServiceResponseError, ServiceRequestError])
def test_connection_reset_maps_to_connection_error(client, cls):
    error = _reset_error(cls)
    client._mock.query_workspace.side_effect = error
    with pytest.raises(QueryConnectionError, match="reset by peer") as ei:
        client.query("T")
    assert isinstance(ei.value, QueryTransientError)
    assert "[Errno 104]" in str(ei.value)
    assert ei.value.__cause__ is error


def test_503_is_transient_but_not_throttled(client):
    response = mock.Mock(status_code=503, reason="x")
    client._mock.query_workspace.side_effect = HttpResponseError(message="down", response=response)
    with pytest.raises(QueryTransientError, match="temporarily unavailable") as ei:
        client.query("T")
    assert not isinstance(ei.value, QueryThrottledError | QueryConnectionError)


def test_403_has_a_hint(client):
    response = mock.Mock(status_code=403, reason="x")
    client._mock.query_workspace.side_effect = HttpResponseError(message="no", response=response)
    with pytest.raises(QueryError, match="no read access") as ei:
        client.query("T")
    assert not isinstance(ei.value, QueryTransientError)


@pytest.mark.parametrize("status", [504, 408])
def test_timeout_statuses_are_timeout_errors_not_transient(client, status):
    response = mock.Mock(status_code=status, reason="x")
    error = HttpResponseError(message="late", response=response)
    client._mock.query_workspace.side_effect = error
    with pytest.raises(QueryTimeoutError, match="raise `timeout`") as ei:
        client.query("T")
    assert not isinstance(ei.value, QueryTransientError)
    assert isinstance(ei.value, QueryError)
    assert ei.value.__cause__ is error
    assert client._mock.query_workspace.call_count == 1


def test_gateway_timeout_code_is_a_timeout_error(client):
    # The code decides, whatever the status: the inner message was "ADX query timed out".
    client._mock.query_workspace.side_effect = _coded_error(500, "GatewayTimeout")
    with pytest.raises(QueryTimeoutError, match="GatewayTimeout"):
        client.query("T")


@pytest.mark.parametrize("status", [429, 502, 503])
def test_retried_statuses_keep_their_class_even_with_a_timeout_code(client, status):
    client._mock.query_workspace.side_effect = _coded_error(status, "GatewayTimeout")
    with pytest.raises(QueryTransientError) as ei:
        client.query("T")
    assert not isinstance(ei.value, QueryTimeoutError)


def test_spent_azure_core_retry_budget_is_a_timeout_error(client):
    # azure-core raises these when the `timeout=` retry budget is used up.
    for error in (
        ServiceResponseTimeoutError("Response timeout"),
        ServiceRequestTimeoutError("Request timeout"),
    ):
        client._mock.query_workspace.side_effect = error
        with pytest.raises(QueryTimeoutError, match="no answer in time") as ei:
            client.query("T")
        assert ei.value.__cause__ is error
        assert not isinstance(ei.value, QueryTransientError)


def test_read_timeout_is_a_timeout_error_but_a_connect_timeout_is_not(client):
    inner = TimeoutError("read timed out")
    client._mock.query_workspace.side_effect = ServiceResponseTimeoutError("Read", error=inner)
    with pytest.raises(QueryTimeoutError):
        client.query("T")
    client._mock.query_workspace.side_effect = ServiceRequestTimeoutError(
        "Connect", error=TimeoutError("connect timed out")
    )
    with pytest.raises(QueryConnectionError) as ei:
        client.query("T")
    assert not isinstance(ei.value, QueryTimeoutError)


@pytest.mark.parametrize("status", [400, 403, 500, 502, 503])
def test_other_statuses_are_not_timeout_errors(client, status):
    response = mock.Mock(status_code=status, reason="x")
    client._mock.query_workspace.side_effect = HttpResponseError(message="no", response=response)
    with pytest.raises(QueryError) as ei:
        client.query("T")
    assert not isinstance(ei.value, QueryTimeoutError)


# --- total deadline ---------------------------------------------------------------------------


@pytest.fixture
def hung(client):
    """A query_workspace that blocks until released; a short deadline in place of 330 s."""
    release = threading.Event()
    started = threading.Event()

    def block(*args, **kwargs):
        started.set()
        release.wait(30)
        return LogsQueryResult(tables=[_table()])

    client._mock.query_workspace.side_effect = block
    with mock.patch("security_notebook_tools._sentinel._deadline_for", return_value=0.2):
        yield client, release, started
    release.set()
    for thread in threading.enumerate():
        if thread.name == "snt-sentinel-request":
            thread.join(5)


def test_hung_request_raises_a_timeout_error_at_the_deadline(hung):
    client, release, started = hung
    before = time.perf_counter()
    with pytest.raises(QueryTimeoutError, match="no answer within 0.2 s.*abandoned") as ei:
        client.query("T", server_timeout=300)
    assert time.perf_counter() - before < 5
    assert started.is_set()
    assert not isinstance(ei.value, QueryTransientError)
    assert "min_interval" in str(ei.value)


def test_abandoned_request_does_not_keep_the_process_alive_or_leak(hung):
    client, release, _ = hung
    before = set(threading.enumerate())
    with pytest.raises(QueryTimeoutError):
        client.query("T", server_timeout=300)
    started = [t for t in threading.enumerate() if t not in before]
    assert [t.name for t in started] == ["snt-sentinel-request"]
    helper = started[0]
    assert helper.daemon
    assert helper is not threading.current_thread()
    assert helper.is_alive()  # abandoned, still blocked in the SDK call
    release.set()  # the SDK call returns late: the helper ends and its result is dropped
    helper.join(5)
    assert not helper.is_alive()
    assert set(threading.enumerate()) == before


def test_deadline_is_server_timeout_plus_the_client_delta(client):
    assert _sentinel._deadline_for(300) == 300 + _sentinel._CLIENT_SERVER_DELTA == 330
    assert _sentinel._deadline_for(None) is None
    assert _sentinel._deadline_for(0) is None


def test_request_that_finishes_in_time_is_unchanged(client):
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    assert len(client.query("T", server_timeout=300)) == 2


def test_error_in_the_helper_thread_is_mapped_as_before(client):
    error = _reset_error(ServiceResponseError)
    client._mock.query_workspace.side_effect = error
    with pytest.raises(QueryConnectionError) as ei:
        client.query("T", server_timeout=300)
    assert ei.value.__cause__ is error


def test_helper_thread_keeps_the_debug_scope(client, capsys):
    seen = []

    def query(*args, **kwargs):
        logging.getLogger("security_notebook_tools.sentinel").debug("inside the helper thread")
        seen.append(threading.current_thread().name)
        return LogsQueryResult(tables=[_table()])

    client._mock.query_workspace.side_effect = query
    with debug_scope(True):
        client.query("T", server_timeout=300)
    assert seen == ["snt-sentinel-request"]
    assert "inside the helper thread" in capsys.readouterr().out


def test_authentication_error_is_not_a_connection_error(client):
    client._mock.query_workspace.side_effect = ClientAuthenticationError(message="expired")
    with pytest.raises(QueryError, match="az login") as ei:
        client.query("T")
    assert not isinstance(ei.value, QueryTransientError)


def test_workspace_from_env(monkeypatch):
    with mock.patch("security_notebook_tools._sentinel.LogsQueryClient"):
        monkeypatch.setenv("SENTINEL_WORKSPACE_ID", WS)
        monkeypatch.setenv("SENTINEL_SUBSCRIPTION_ID", "22222222-2222-2222-2222-222222222222")
        monkeypatch.setenv("SENTINEL_RESOURCE_GROUP", "rg")
        monkeypatch.setenv("SENTINEL_WORKSPACE_NAME", "sentinel-ws")
        c = SentinelClient(credential=mock.Mock())
        assert (c.workspace_id, c.resource_id) == (WS, RID)
        other = "22222222-2222-2222-2222-222222222222"
        assert SentinelClient(other, credential=mock.Mock()).workspace_id == other


def test_workspace_missing():
    with (
        mock.patch("security_notebook_tools._sentinel.LogsQueryClient"),
        pytest.raises(ConfigurationError, match="SENTINEL_WORKSPACE_ID"),
    ):
        SentinelClient(credential=mock.Mock(), resource_id=RID)


def test_resource_id_missing_or_invalid(monkeypatch):
    with (
        mock.patch("security_notebook_tools._sentinel.LogsQueryClient"),
        pytest.raises(ConfigurationError, match="SENTINEL_SUBSCRIPTION_ID"),
    ):
        SentinelClient(WS, credential=mock.Mock())
    monkeypatch.setenv("SENTINEL_SUBSCRIPTION_ID", "nope")
    with (
        mock.patch("security_notebook_tools._sentinel.LogsQueryClient"),
        pytest.raises(ConfigurationError, match="Invalid .SENTINEL_SUBSCRIPTION_ID"),
    ):
        SentinelClient(WS, credential=mock.Mock())


def test_policy_fetched_with_workspace_and_resource(client):
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    client.query("T")
    args = client._get_policy.call_args.args
    assert args[:2] == (RID, WS)


def test_rejected_query_is_not_sent(client):
    with pytest.raises(ConfigurationError, match="Aux_CL"):
        client.query("Aux_CL | take 1")
    with pytest.raises(ConfigurationError, match="search"):
        client.query_tables("search *")
    client._mock.query_workspace.assert_not_called()


def test_unverifiable_tiers_do_not_send(client):
    client._get_policy.side_effect = QueryError("Could not verify Sentinel table tiers")
    with pytest.raises(QueryError, match="Could not verify"):
        client.query("T")
    client._mock.query_workspace.assert_not_called()


def test_table_to_df_records_kql_types():
    table = LogsTable(
        name="T",
        columns=["A", "B", "C"],
        columns_types=["Datetime", "LONG", "string"],
        rows=[["2024-01-01T00:00:00Z", 1, "x"]],
    )
    df = _table_to_df(table)
    assert df.attrs["kql_types"] == {"A": "datetime", "B": "long", "C": "string"}
    assert df["A"].dt.tz is not None


def test_table_to_df_keeps_a_datetime_column_that_cannot_be_parsed():
    when = datetime(2024, 1, 1, tzinfo=UTC)
    table = LogsTable(
        name="T", columns=["A", "B"], columns_types=["datetime", "long"], rows=[[when, 1], ["?", 2]]
    )
    df = _table_to_df(table)
    assert list(df["A"]) == [when, "?"]
    assert df.attrs["kql_types"]["A"] == "datetime"


def test_table_to_df_parses_datetime_columns_with_a_repeated_name():
    table = LogsTable(
        name="T",
        columns=["A", "A"],
        columns_types=["datetime", "datetime"],
        rows=[["2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z"]],
    )
    df = _table_to_df(table)
    assert [str(dtype.tz) for dtype in df.dtypes] == ["UTC", "UTC"]


@pytest.mark.parametrize(
    ("error_type", "hint"),
    [
        (DecodeError, "could not be read; retry"),
        (TooManyRedirectsError, "too many redirects"),
    ],
)
def test_transport_http_errors_are_explained_query_errors(client, error_type, hint):
    client._mock.query_workspace.side_effect = error_type("bad body")
    with pytest.raises(QueryError, match=f"Sentinel query failed: .*{hint}") as ei:
        client.query("T")
    assert type(ei.value) is QueryError
    assert isinstance(ei.value.__cause__, error_type)


def test_proxy_manager_gets_the_keepalive_socket_options():
    adapter = _sentinel._KeepAliveAdapter()
    manager = adapter.proxy_manager_for("http://proxy.example:3128")
    options = manager.connection_pool_kw["socket_options"]
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in options
    assert (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1) in options


def _long_table(*values):
    return LogsTable(
        name="T", columns=["N"], columns_types=["long"], rows=[[value] for value in values]
    )


def test_long_column_with_nulls_is_nullable_int64_and_exact():
    big = 2**53 + 1
    df = _table_to_df(_long_table(1, None, big))
    assert str(df["N"].dtype) == "Int64"
    assert df["N"].isna().tolist() == [False, True, False]
    assert int(df["N"].iloc[2]) == big
    assert df.attrs["kql_types"] == {"N": "long"}


def test_long_column_without_nulls_stays_int64_numpy():
    df = _table_to_df(_long_table(1, 2))
    assert df["N"].dtype == "int64"


def test_int_column_with_nulls_is_nullable_int64():
    table = LogsTable(name="T", columns=["N"], columns_types=["int"], rows=[[None], [3]])
    assert str(_table_to_df(table)["N"].dtype) == "Int64"


def test_real_column_with_nulls_stays_float():
    table = LogsTable(name="T", columns=["N"], columns_types=["real"], rows=[[None], [1.5]])
    assert _table_to_df(table)["N"].dtype == "float64"


def _coded_error(status, code, inner=None):
    exc = HttpResponseError(message="svc message", response=mock.Mock(status_code=status))
    body = {"code": code, "message": "m"}
    if inner:
        body["details"] = [{"code": inner, "message": "i"}]
    exc.error = ODataV4Format(body)
    return exc


@pytest.mark.parametrize(
    ("code", "inner", "fragment"),
    [
        ("BadArgumentError", "SyntaxError", "syntax error"),
        ("BadArgumentError", "SemanticError", "semantic error"),
        ("PathNotFoundError", None, "table or function was not found"),
        ("WorkspaceNotFoundError", None, "workspace not found"),
        ("InsufficientAccessError", None, "reader role"),
        ("GatewayTimeout", None, "timed out"),
        ("ResponsePayloadTooLarge", None, "too large"),
    ],
)
def test_service_error_code_hints(client, code, inner, fragment):
    client._mock.query_workspace.side_effect = _coded_error(400, code, inner)
    with pytest.raises(QueryError, match=fragment) as ei:
        client.query("T")
    assert f"service error code: {code}" in str(ei.value)


def test_credential_unavailable_says_to_install_and_log_in(client):
    client._mock.query_workspace.side_effect = CredentialUnavailableError("az not found")
    with pytest.raises(QueryError, match="Install the Azure CLI and run `az login`") as ei:
        client.query("T")
    assert not isinstance(ei.value, QueryTransientError)


def test_other_azure_errors_are_explained_not_unexpected(client, caplog):
    client._mock.query_workspace.side_effect = AzureError("odd")
    with pytest.raises(QueryError, match="AzureError: odd"):
        client.query("T")
    assert not any(r.exc_info for r in caplog.records)


def test_partial_result_gets_a_code_hint(client):
    client._mock.query_workspace.return_value = LogsQueryPartialResult(
        partial_data=[_table()],
        partial_error=LogsQueryError(code="ResponsePayloadTooLarge", message="big"),
    )
    with pytest.warns(UserWarning, match="partial results.*too large"):
        client.query("T")


def test_unexpected_error_is_wrapped_and_logged_with_traceback(client, caplog):
    boom = RuntimeError("boom")
    client._mock.query_workspace.side_effect = boom
    with (
        caplog.at_level(logging.ERROR, logger="security_notebook_tools"),
        pytest.raises(QueryError, match="Unexpected RuntimeError during Sentinel query") as ei,
    ):
        client.query("T")
    assert ei.value.__cause__ is boom
    records = [r for r in caplog.records if r.exc_info]
    assert records
    assert records[0].exc_info[1] is boom


def test_unexpected_error_converting_the_result(client):
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    with (
        mock.patch("security_notebook_tools._sentinel._table_to_df", side_effect=ValueError("x")),
        pytest.raises(QueryError, match="Unexpected ValueError during converting"),
    ):
        client.query("T")


def test_unexpected_error_building_the_client():
    with (
        mock.patch("security_notebook_tools._sentinel.LogsQueryClient", side_effect=OSError("x")),
        pytest.raises(QueryError, match="Unexpected OSError during Sentinel client setup"),
    ):
        SentinelClient(WS, credential=mock.Mock(), resource_id=RID)


def test_package_errors_and_interrupts_are_not_wrapped(client):
    config = ConfigurationError("nope")
    client._mock.query_workspace.side_effect = config
    with pytest.raises(ConfigurationError) as ei:
        client.query("T")
    assert ei.value is config
    client._mock.query_workspace.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        client.query("T")


def test_cost_guard_errors_are_not_wrapped(client):
    with pytest.raises(ConfigurationError, match="Cost guard"):
        client.query("Aux_CL | take 1")
    client._mock.query_workspace.assert_not_called()


# --- logging ------------------------------------------------------------------------------------

SECRET_KQL = (
    "T | where Email == 'bob.smith@contoso.com' and Ip == '203.0.113.77' "
    '| where Note == "topsecretvalue" | take 5'
)
LEAKS = ("bob.smith", "203.0.113.77", "topsecretvalue", "Email ==", "contoso")


def test_dependency_calls_are_logged_with_durations(client, caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    client.query(SECRET_KQL)
    messages = [r.getMessage() for r in caplog.records if r.name.endswith("sentinel")]
    query = next(m for m in messages if m.startswith("Log Analytics query: done in "))
    assert "workspace=1111… kql=hmac:" in query
    assert "status=Success" in query
    assert any(m.startswith("pandas DataFrame conversion: done in ") for m in messages)
    assert WS not in caplog.text


def test_known_failure_is_one_dependency_warning_and_no_error(client, caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    client._mock.query_workspace.side_effect = HttpResponseError(
        message="Syntax error near 'topsecretvalue' for bob.smith@contoso.com", response=None
    )
    with pytest.raises(QueryError):
        client.query(SECRET_KQL)
    (record,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.levelno == logging.WARNING
    assert record.exc_info is None
    assert record.getMessage().startswith("Log Analytics query: failed after ")
    assert "HttpResponseError: Syntax error near '…' for <email>" in record.getMessage()


def test_unexpected_error_is_one_error_and_a_dependency_warning(client, caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    client._mock.query_workspace.side_effect = RuntimeError("boom")
    with pytest.raises(QueryError):
        client.query("T")
    levels = [r.levelno for r in caplog.records if r.levelno >= logging.WARNING]
    assert levels == [logging.WARNING, logging.ERROR]


def test_conversion_failure_is_logged_as_a_dependency_warning(client, caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    with (
        mock.patch("security_notebook_tools._sentinel._table_to_df", side_effect=ValueError("x")),
        pytest.raises(QueryError),
    ):
        client.query("T")
    warning = next(r for r in caplog.records if r.levelno == logging.WARNING)
    assert warning.getMessage().startswith("pandas DataFrame conversion: failed after ")


def test_client_creation_is_logged(caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    with mock.patch("security_notebook_tools._sentinel.LogsQueryClient"):
        SentinelClient(WS, credential=mock.Mock(), resource_id=RID)
    text = caplog.text
    assert "LogsQueryClient creation: done in" in text
    assert "Sentinel client ready for workspace 1111…" in text
    assert WS not in text


def test_kql_and_service_text_are_never_logged(client, caplog, _log_file):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")  # DEBUG carries raw text
    echo = "near 'topsecretvalue' for bob.smith@contoso.com from 203.0.113.77"
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    client.query(SECRET_KQL)
    client._mock.query_workspace.return_value = LogsQueryPartialResult(
        partial_data=[_table()], partial_error=LogsQueryError(code="Timeout", message=echo)
    )
    with pytest.warns(UserWarning):
        client.query(SECRET_KQL)
    for error in (HttpResponseError(message=echo), AzureError(echo), RuntimeError(echo)):
        client._mock.query_workspace.side_effect = error
        with pytest.raises(QueryError):
            client.query(SECRET_KQL)
    # the file (redacted), and every message (caplog.text would add its own raw tracebacks)
    logged = _log_file.read_text(encoding="utf-8") + "\n".join(
        r.getMessage() for r in caplog.records
    )
    for leak in LEAKS:
        assert leak not in logged
    assert "partial results" in logged


# --- cost guard once per batch -------------------------------------------------------------------


def _window(kql, day):
    from datetime import timedelta

    from security_notebook_tools._batch import _prefix

    start = datetime(2026, 1, day, tzinfo=UTC)
    return _prefix((start, start + timedelta(days=1))) + kql


def test_batch_windows_after_the_first_are_not_checked_again(client):
    from security_notebook_tools._kql import BATCH_PREFIX_RE
    from security_notebook_tools._tablepolicy import batch_check

    kql = "T | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    with (
        mock.patch("security_notebook_tools._sentinel.check_sentinel_query") as check,
        batch_check(kql, BATCH_PREFIX_RE),
    ):
        for day in (1, 2, 3):
            client.query(_window(kql, day))
        client.query("U | take 1")  # not a window of the batch: checked as usual
    assert client._get_policy.call_count == 2
    assert [c.args[0] for c in check.call_args_list] == [_window(kql, 1), "U | take 1"]
    assert client._mock.query_workspace.call_count == 4


def test_batch_rejected_window_is_rejected_every_time(client):
    from security_notebook_tools._kql import BATCH_PREFIX_RE
    from security_notebook_tools._tablepolicy import batch_check

    kql = "Aux_CL | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    with batch_check(kql, BATCH_PREFIX_RE):
        for day in (1, 2):
            with pytest.raises(ConfigurationError, match="Aux_CL"):
                client.query(_window(kql, day))
    assert client._get_policy.call_count == 2
    client._mock.query_workspace.assert_not_called()


def test_batch_policy_failure_is_not_remembered(client):
    from security_notebook_tools._kql import BATCH_PREFIX_RE
    from security_notebook_tools._tablepolicy import batch_check

    kql = "T | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    client._get_policy.side_effect = [
        QueryError("Could not verify Sentinel table tiers"),
        client._get_policy.return_value,
    ]
    with batch_check(kql, BATCH_PREFIX_RE):
        with pytest.raises(QueryError):
            client.query(_window(kql, 1))
        client.query(_window(kql, 2))
        client.query(_window(kql, 3))
    assert client._get_policy.call_count == 2
    assert client._mock.query_workspace.call_count == 2


def test_profile_requests_and_attaches_statistics(client):
    stats = {"query": {"executionTime": 0.1}}
    client._mock.query_workspace.return_value = LogsQueryResult(
        tables=[_table(), _table("U")], statistics=stats
    )
    tables = client.query_tables("T", profile=True)
    kwargs = client._mock.query_workspace.call_args.kwargs
    assert kwargs["include_statistics"] is True
    assert kwargs["headers"] == {"Cache-Control": "no-cache"}
    assert tables[0].attrs["_statistics"] == stats
    assert "_statistics" not in tables[1].attrs


def test_profile_partial_attaches_statistics(client):
    stats = {"query": {"executionTime": 0.1}}
    client._mock.query_workspace.return_value = LogsQueryPartialResult(
        partial_data=[_table()], partial_error="boom", statistics=stats
    )
    with pytest.warns(UserWarning, match="partial"):
        tables = client.query_tables("T", profile=True)
    assert tables[0].attrs["_statistics"] == stats


def test_no_profile_does_not_request_statistics(client):
    client._mock.query_workspace.return_value = LogsQueryResult(
        tables=[_table()], statistics={"query": {}}
    )
    tables = client.query_tables("T")
    assert client._mock.query_workspace.call_args.kwargs["include_statistics"] is False
    assert "_statistics" not in tables[0].attrs


def _log_analytics_error(inner, status=400):
    body = {
        "error": {
            "message": "The request had some invalid properties",
            "code": "BadArgumentError",
            "innererror": inner,
        }
    }
    exc = HttpResponseError(
        message="(BadArgumentError) The request had some invalid properties\nInner error: {...}",
        response=mock.Mock(status_code=status),
    )
    exc.error = ODataV4Format(body["error"])
    return exc


def _syntax_inner(code="SyntaxError", leaf=None):
    leaf = leaf or {
        "code": "SYN0002",
        "message": "Query could not be parsed at 'x' on line [2,5]",
        "line": 2,
        "pos": 5,
        "token": "x",
    }
    return {
        "code": code,
        "message": "A recognition error occurred in the query.",
        "innererror": leaf,
    }


KQL = "T\n| where EventID == 4625"


def test_log_analytics_syntax_error_is_short_with_an_excerpt_note(client, caplog):
    caplog.set_level(logging.INFO)
    client._mock.query_workspace.side_effect = _log_analytics_error(_syntax_inner())
    with pytest.raises(QueryError) as ei:
        client.query(KQL)
    exc = ei.value
    assert "KQL syntax error at line 2, column 5" in str(exc)
    assert "Query could not be parsed at 'x'" in str(exc)
    assert "Inner error" not in str(exc)
    assert exc.__notes__ == ["2 | | where EventID == 4625\n  |     ^"]
    assert exc.__cause__ is None
    assert exc.__suppress_context__
    assert isinstance(exc.__context__, HttpResponseError)
    assert "EventID" not in caplog.text


def test_log_analytics_semantic_error(client):
    leaf = {"code": "SEM0100", "message": "'where' operator: Failed to resolve column", "line": 2}
    leaf["pos"] = 3
    client._mock.query_workspace.side_effect = _log_analytics_error(
        _syntax_inner("SemanticError", leaf)
    )
    with pytest.raises(QueryError, match="KQL semantic error at line 2, column 3: 'where'") as ei:
        client.query(KQL)
    assert ei.value.__notes__ == ["2 | | where EventID == 4625\n  |   ^"]


def test_batch_prefix_line_is_mapped_to_the_users_query(client):
    from security_notebook_tools._batch import _prefix

    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    sent = _prefix((stamp, stamp)) + "T | where EventID == 4625"
    client._mock.query_workspace.side_effect = _log_analytics_error(_syntax_inner())
    with pytest.raises(QueryError) as ei:
        client.query(sent)
    assert "KQL syntax error at line 1, column 5" in str(ei.value)
    assert "on line [1,5]" in str(ei.value)
    assert ei.value.__notes__ == ["1 | T | where EventID == 4625\n  |     ^"]


def test_error_inside_the_batch_prefix_has_no_position(client):
    from security_notebook_tools._batch import _prefix

    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    leaf = {"code": "SYN0002", "message": "bad", "line": 1, "pos": 5}
    client._mock.query_workspace.side_effect = _log_analytics_error(_syntax_inner(leaf=leaf))
    with pytest.raises(QueryError) as ei:
        client.query(_prefix((stamp, stamp)) + KQL)
    assert "KQL syntax error: bad" in str(ei.value)
    assert not hasattr(ei.value, "__notes__")


def test_syntax_error_without_position_has_no_note(client):
    leaf = {"code": "SYN0002", "message": "Query could not be parsed"}
    client._mock.query_workspace.side_effect = _log_analytics_error(_syntax_inner(leaf=leaf))
    with pytest.raises(QueryError) as ei:
        client.query(KQL)
    assert "KQL syntax error: Query could not be parsed (service error code:" in str(ei.value)
    assert not hasattr(ei.value, "__notes__")


def test_syntax_error_position_out_of_range_has_no_note(client):
    leaf = {"code": "SYN0002", "message": "bad", "line": 9, "pos": 1}
    client._mock.query_workspace.side_effect = _log_analytics_error(_syntax_inner(leaf=leaf))
    with pytest.raises(QueryError, match="line 9, column 1") as ei:
        client.query(KQL)
    assert not hasattr(ei.value, "__notes__")


def test_other_bad_requests_keep_the_hints_and_the_chain(client):
    exc = _log_analytics_error({"code": "PathNotFoundError", "message": "no table"})
    client._mock.query_workspace.side_effect = exc
    with pytest.raises(QueryError, match="Inner error") as ei:
        client.query(KQL)
    assert ei.value.__cause__ is exc


def test_largest_allowed_timeout_does_not_overflow_the_deadline_wait(client):
    from security_notebook_tools import _query

    client._mock.query_workspace.return_value = LogsQueryResult(tables=[_table()])
    assert len(client.query("T", server_timeout=_query.MAX_TIMEOUT)) == 2
