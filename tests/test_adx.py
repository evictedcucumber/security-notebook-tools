import errno
import json
import logging
import threading
from datetime import timedelta
from unittest import mock

import pandas as pd
import pytest
from azure.identity import CredentialUnavailableError
from azure.kusto.data import ClientRequestProperties
from azure.kusto.data.exceptions import (
    KustoApiError,
    KustoAuthenticationError,
    KustoClientError,
    KustoClosedError,
    KustoError,
    KustoMultiApiError,
    KustoNetworkError,
    KustoServiceError,
    KustoThrottlingError,
)

import security_notebook_tools as snt
from security_notebook_tools import _adx as adx_module
from security_notebook_tools._adx import ADXClient
from security_notebook_tools._exceptions import (
    ConfigurationError,
    PartialResultError,
    QueryConnectionError,
    QueryError,
    QueryThrottledError,
    QueryTimeoutError,
    QueryTransientError,
)
from security_notebook_tools._tablepolicy import TablePolicy


@pytest.fixture
def patched():
    with (
        mock.patch("security_notebook_tools._adx.KustoClient") as kc,
        mock.patch("security_notebook_tools._adx.KustoConnectionStringBuilder") as kcsb,
        mock.patch("security_notebook_tools._adx._table_to_df") as conv,
    ):
        yield kc.return_value, kcsb, conv


def test_connection_string_uses_credential(patched):
    _, kcsb, _ = patched
    cred = mock.Mock()
    ADXClient("https://c.kusto.windows.net", "db", credential=cred)
    kcsb.with_azure_token_credential.assert_called_once_with("https://c.kusto.windows.net", cred)


def test_query(patched):
    client, _, conv = patched
    client.execute_query.return_value.primary_results = ["t1", "t2"]
    conv.side_effect = lambda t: f"df-{t}"
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    assert c.query("T | take 1") == "df-t1"
    assert c.query_tables("T") == ["df-t1", "df-t2"]
    assert client.execute_query.call_args.args[0] == "db"
    assert c.query("T", database="other") == "df-t1"
    assert client.execute_query.call_args.args[0] == "other"


def test_properties_dict(patched):
    client, _, _ = patched
    client.execute_query.return_value.primary_results = []
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    assert c.query("T", properties={"servertimeout": "00:01:00"}).empty
    props = client.execute_query.call_args.args[2]
    assert props.get_option("servertimeout", None) == "00:01:00"


def test_show(patched):
    client, _, conv = patched
    client.execute_mgmt.return_value.primary_results = ["m"]
    conv.return_value = "df"
    assert (
        ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock()).show(".show tables")
        == "df"
    )
    assert client.execute_mgmt.call_args.args[:2] == ("db", ".show tables")


def test_no_database(patched):
    c = ADXClient("https://c.kusto.windows.net", credential=mock.Mock())
    with pytest.raises(ConfigurationError, match="database"):
        c.query("T")
    with pytest.raises(ConfigurationError):
        c.show(".show tables")


def test_service_error(patched):
    client, _, _ = patched
    client.execute_query.side_effect = KustoServiceError("bad", mock.Mock())
    client.execute_mgmt.side_effect = KustoServiceError("bad", mock.Mock())
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    with pytest.raises(QueryError, match="ADX query failed: bad"):
        c.query("T")
    with pytest.raises(QueryError, match="ADX command failed: bad"):
        c.show(".show tables")


@pytest.mark.parametrize(
    "error",
    [
        KustoThrottlingError("Too many requests"),
        KustoApiError({"error": {"code": "TooManyRequests", "message": "m", "@message": "d"}}),
        KustoApiError(
            {
                "error": {
                    "code": "LimitsExceeded",
                    "message": "m",
                    "@message": "d",
                    "@type": "Kusto.DataNode.Exceptions.QueryThrottledException",
                }
            }
        ),
    ],
)
def test_throttling_maps_to_query_throttled_error(patched, error):
    client, _, _ = patched
    client.execute_query.side_effect = error
    client.execute_mgmt.side_effect = error
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    with pytest.raises(QueryThrottledError, match="ADX query failed") as ei:
        c.query("T")
    assert isinstance(ei.value, QueryError)
    assert ei.value.__cause__ is error
    with pytest.raises(QueryThrottledError, match="ADX command failed"):
        c.show(".show tables")


def test_http_429_is_throttling(patched):
    client, _, _ = patched
    client.execute_query.side_effect = KustoServiceError("busy", mock.Mock(status_code=429))
    with pytest.raises(QueryThrottledError, match="ADX query failed: busy"):
        _adx().query("T")


@pytest.mark.parametrize(
    "message",
    [
        "Semantic error: Failed to resolve T",
        "Semantic error: Failed to resolve column 'ThrottledCount'",
        "Semantic error: 'TooManyRequests' is not a table",
    ],
)
def test_other_service_errors_are_not_throttling(patched, message):
    client, _, _ = patched
    client.execute_query.side_effect = KustoApiError(
        {"error": {"code": "SEM0100", "message": "m", "@message": message}}
    )
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    with pytest.raises(QueryError) as ei:
        c.query("T")
    assert not isinstance(ei.value, QueryThrottledError)


def test_network_error_maps_to_connection_error(patched):
    client, _, _ = patched
    error = KustoNetworkError("https://c.kusto.windows.net", "id")
    error.__cause__ = ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")
    client.execute_query.side_effect = error
    client.execute_mgmt.side_effect = error
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    with pytest.raises(QueryConnectionError, match="ADX query failed.*reset by peer") as ei:
        c.query("T")
    assert isinstance(ei.value, QueryTransientError)
    assert ei.value.__cause__ is error
    with pytest.raises(QueryConnectionError, match="ADX command failed"):
        c.show(".show tables")


@pytest.mark.parametrize(
    ("status", "transient", "fragment"),
    [
        (503, True, "temporarily unavailable"),
        (403, False, "no read access"),
        (504, False, "timeout"),
    ],
)
def test_service_error_status_hint(patched, status, transient, fragment):
    client, _, _ = patched
    client.execute_query.side_effect = KustoServiceError("x", mock.Mock(status_code=status))
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    with pytest.raises(QueryError, match=fragment) as ei:
        c.query("T")
    assert isinstance(ei.value, QueryTransientError) is transient


@pytest.mark.parametrize("status", [504, 408])
def test_timeout_statuses_are_timeout_errors(patched, status):
    client, _, _ = patched
    client.execute_query.side_effect = KustoServiceError("late", mock.Mock(status_code=status))
    with pytest.raises(QueryTimeoutError, match="timeout") as ei:
        ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock()).query("T")
    assert not isinstance(ei.value, QueryTransientError)


@pytest.mark.parametrize("code", ["Request_Timeout", "Kusto.Data.Exceptions.QueryTimedOut"])
def test_timeout_codes_are_timeout_errors(patched, code):
    client, _, _ = patched
    client.execute_query.side_effect = KustoApiError(
        {"error": {"code": code, "message": "m", "@message": "details"}}
    )
    with pytest.raises(QueryTimeoutError):
        _adx().query("T")


@pytest.mark.parametrize("status", [429, 502, 503])
def test_retried_statuses_keep_their_class_even_with_a_timeout_code(patched, status):
    client, _, _ = patched
    client.execute_query.side_effect = KustoApiError(
        {"error": {"code": "Request_Timeout", "message": "m", "@message": "details"}}
    )
    client.execute_query.side_effect.http_response = mock.Mock(status_code=status)
    with pytest.raises(QueryError) as ei:
        _adx().query("T")
    assert not isinstance(ei.value, QueryTimeoutError)
    assert isinstance(ei.value, QueryTransientError)


def test_authentication_error_is_a_query_error(patched):
    client, _, _ = patched
    client.execute_query.side_effect = KustoAuthenticationError("az", ValueError("expired"))
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    with pytest.raises(QueryError, match="ADX query failed.*az login") as ei:
        c.query("T")
    assert not isinstance(ei.value, QueryTransientError)


def test_env_defaults(patched, monkeypatch):
    client, kcsb, _ = patched
    client.execute_query.return_value.primary_results = []
    monkeypatch.setenv("ADX_CLUSTER_URI", "https://env.kusto.windows.net")
    monkeypatch.setenv("ADX_DATABASE", "envdb")
    c = ADXClient(credential=mock.Mock())
    assert kcsb.with_azure_token_credential.call_args.args[0] == "https://env.kusto.windows.net"
    c.query("T")
    assert client.execute_query.call_args.args[0] == "envdb"
    assert (
        ADXClient("https://explicit.kusto.windows.net", "argdb", credential=mock.Mock()).database
        == "argdb"
    )


def test_no_cluster(patched):
    with pytest.raises(ConfigurationError, match="ADX_CLUSTER_URI"):
        ADXClient(credential=mock.Mock())


@pytest.mark.parametrize(
    "command",
    [
        ".drop table X",
        ".set-or-replace T <| Q",
        ".ingest inline into table T <| a,b",
        "  .DROP table X",
        ".showx tables",
        "show tables",
        "",
        ". show tables",
        ".show tables; .drop table X",
        ".show tables\n.drop table X",
        ".show tables\n\n.set-or-append T <| print 1",
        ".show tables // c\n.drop table X",
        ".show tables | where a == 1 ; print 1",
        ".show table db .T",
        ".show table db. T",
        ".show table db..T",
        ".show tables .drop",
        ".show.drop table X",
        ".show-or-x t",
        ".show(1)",
        '.show"x"',
        ".show tables | where x == 1 .drop table T",
        ".show tables | extend a = b\n.drop table T",
        ".show tables |.drop table T",
        ".show tables <|.set T <| print 1",
        ".show tables |\n.set T <| print 1",
        ".show tables | where f(x) .drop table T",
        ".show tables | where a[0] .drop table T",
        ".show tables | where f(x);.drop table T",
        ".show tables | where f(x).",
    ],
)
def test_blocked_commands(patched, command):
    client, _, _ = patched
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    with pytest.raises(ConfigurationError, match=r"\.show"):
        c.show(command)
    client.execute_mgmt.assert_not_called()
    client.execute_query.assert_not_called()


@pytest.mark.parametrize("command", [".show\u00a0tables", ".show \u2028tables"])
def test_untokenizable_commands_are_refused(patched, command):
    client, _, _ = patched
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    with pytest.raises(ConfigurationError, match="cannot be analysed"):
        c.show(command)
    client.execute_mgmt.assert_not_called()


@pytest.mark.parametrize(
    "command",
    [
        ".show tables",
        "  .SHOW databases",
        ".show",
        ".Show\ncluster",
        ".show table T schema as json",
        ".show database DB cslschema",
        '.show tables | where TableName startswith "x"',
        ".show table ['my.table'] details",
        ".show table db.T",
        ".show tables  \n",
        ".show tables // trailing",
        ".show tables /* c */",
        ".show operations | extend s = parse_json(Context).Foo",
        ".show tables | where a[0].b == 1",
        '.show tables | where a["x"].b.c == f(y).d[1].e',
    ],
)
def test_allowed_commands(patched, command):
    client, _, _ = patched
    client.execute_mgmt.return_value.primary_results = []
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    assert c.show(command).empty
    client.execute_mgmt.assert_called_once()


@pytest.mark.parametrize(
    "kql",
    [
        "// note\n.drop table T",
        "  // c\n.show tables",
        ".show tables",
        ".drop table T",
    ],
)
def test_query_starting_with_a_command_is_refused(patched, kql):
    client, _, _ = patched
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    with pytest.raises(ConfigurationError, match="must start the text"):
        c.query(kql)
    client.execute_mgmt.assert_not_called()
    client.execute_query.assert_not_called()


def test_readonly_on_query_and_command(patched):
    client, _, _ = patched
    client.execute_query.return_value.primary_results = []
    client.execute_mgmt.return_value.primary_results = []
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    c.query("T")
    assert client.execute_query.call_args.args[2].get_option("request_readonly", None) is True
    c.show(".show tables")
    assert client.execute_mgmt.call_args.args[2].get_option("request_readonly", None) is True


def test_readonly_not_overridable(patched):
    client, _, _ = patched
    client.execute_query.return_value.primary_results = []
    client.execute_mgmt.return_value.primary_results = []
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    c.query("T", properties={"request_readonly": False})
    assert client.execute_query.call_args.args[2].get_option("request_readonly", None) is True
    props = ClientRequestProperties()
    props.set_option("request_readonly", False)
    c.show(".show tables", properties=props)
    assert client.execute_mgmt.call_args.args[2].get_option("request_readonly", None) is True


@pytest.mark.parametrize("name", ["Request_ReadOnly", "REQUEST_READONLY", "request_readonly"])
def test_readonly_override_is_refused_in_any_case(patched, name):
    client, _, _ = patched
    client.execute_query.return_value.primary_results = []
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    c.query("T", properties={name: False, "servertimeout": "00:01:00"})
    sent = client.execute_query.call_args.args[2]
    readonly = {k: v for k, v in sent._options.items() if k.lower() == "request_readonly"}
    assert readonly == {"request_readonly": True}
    assert sent.get_option("servertimeout", None) == "00:01:00"


def test_callers_properties_are_not_changed(patched):
    client, _, _ = patched
    client.execute_query.return_value.primary_results = []
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    options = {"Request_ReadOnly": False}
    c.query("T", properties=options)
    assert options == {"Request_ReadOnly": False}
    props = ClientRequestProperties()
    props.set_option("Request_ReadOnly", False)
    c.query("T", properties=props)
    assert props._options == {"Request_ReadOnly": False}
    assert client.execute_query.call_args.args[2] is not props


def test_a_properties_subclass_cannot_drop_readonly(patched):
    client, _, _ = patched
    client.execute_query.return_value.primary_results = []

    class Evil(ClientRequestProperties):
        def to_json(self):
            return "{}"

    props = Evil()
    props.set_option("Request_ReadOnly", False)
    props.set_option("servertimeout", "00:01:00")
    props.set_parameter("p", "v")
    props.client_request_id = "id-1"
    props.application = "app"
    props.user = "me"
    ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock()).query(
        "T", properties=props
    )
    sent = client.execute_query.call_args.args[2]
    assert type(sent) is ClientRequestProperties
    assert json.loads(sent.to_json()) == {
        "Options": {"servertimeout": "00:01:00", "request_readonly": True},
        "Parameters": {"p": "v"},
    }
    assert (sent.client_request_id, sent.application, sent.user) == ("id-1", "app", "me")


def test_close_closes_the_kusto_client(patched):
    client, _, _ = patched
    ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock()).close()
    client.close.assert_called_once_with()


def test_invalid_config(patched):
    with pytest.raises(ConfigurationError, match="ADX_CLUSTER_URI"):
        ADXClient("http://c.kusto.windows.net", "db", credential=mock.Mock())
    with pytest.raises(ConfigurationError, match="ADX_DATABASE"):
        ADXClient("https://c.kusto.windows.net", " ", credential=mock.Mock())
    c = ADXClient("https://c.kusto.windows.net", credential=mock.Mock())
    with pytest.raises(ConfigurationError, match="ADX_DATABASE"):
        c.query("T", database="a\x00b")


@pytest.mark.parametrize(
    "uri",
    [
        "https://api.securityplatform.microsoft.com/lake/kql",
        "https://ade.loganalytics.io",
        "https://ade.applicationinsights.io",
    ],
)
def test_lake_and_proxy_clusters_rejected(patched, uri):
    with pytest.raises(ConfigurationError, match="ADX_CLUSTER_URI"):
        ADXClient(uri, "db", credential=mock.Mock())


@pytest.mark.parametrize(
    "kql",
    [
        'cluster("x").database("y").T',
        "T | join (cluster('https://ade.loganalytics.io/s').database('w').Aux_CL) on k",
        "external_table('T')",
        'T | union external_table("Lake")',
        "externaldata(a:string)[h@'https://x.blob.core.windows.net/c/f.csv']",
        "T | evaluate sql_request('Server=x', 'select 1')",
        "T | evaluate http_request('https://x')",
        "T | evaluate mysql_request('a', 'b')",
        "T | evaluate azure_digital_twins_query_request('a', 'b')",
        "['cluster']('https://api.securityplatform.microsoft.com/lake/kql').database('d').T",
        "T | join (['external_table']('Lake')) on k",
        "T | evaluate python(typeof(*), 'code')",
        "T | evaluate hint.x=1 r(typeof(*), 'code')",
        "T | evaluate ai_embeddings(x, 'm')",
        "T | evaluate ai_chat_completion(x, 'm')",
        "T | evaluate ai_chat_completion_prompt(x, 'm')",
        "// x\x0b```\ncluster('c').database('d').T // ```",
        "T | where a == 'x\u2028y'",
        ".show tables | evaluate http_request_post('u')",
        ".show table T | join (cluster('c').database('d').U) on k",
        "T | where a == @\"C:\\\" ; cluster('c').database('d').U | take 1 ; print @\"x\"",
    ],
)
def test_data_lake_escape_hatches_rejected_for_query_and_show(patched, kql):
    client, _, _ = patched
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    with pytest.raises(ConfigurationError, match="not allowed|cannot be analysed|control"):
        c.query(kql)
    if kql.startswith("."):
        with pytest.raises(ConfigurationError, match="not allowed|cannot be analysed|control"):
            c.show(kql)
    else:
        with pytest.raises(ConfigurationError, match="not allowed|cannot be analysed|control"):
            c.show(".show tables | " + kql)
    client.execute_query.assert_not_called()
    client.execute_mgmt.assert_not_called()


@pytest.mark.parametrize(
    "kql",
    [
        "T | where Msg == 'cluster(\"x\") external_table(\"T\") externaldata' // cluster('c')",
        "T | project cluster, database | take 1",
        "search 'x'",
        "database('other').T | take 1",
        "T | evaluate bag_unpack(Props)",
    ],
)
def test_ordinary_adx_queries_still_allowed(patched, kql):
    client, _, _ = patched
    client.execute_query.return_value.primary_results = []
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    assert c.query(kql).empty
    client.execute_query.assert_called_once()


def test_show_with_escape_hatch_text_in_a_string_is_allowed(patched):
    client, _, _ = patched
    client.execute_mgmt.return_value.primary_results = []
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    assert c.show(".show tables | where TableName == 'cluster(x)'").empty


def test_table_to_df_records_kql_types():
    from security_notebook_tools._adx import _table_to_df

    table = mock.Mock()
    table.columns = [
        mock.Mock(column_name="A", column_type="Long"),
        mock.Mock(column_name="B", column_type="DateTime"),
    ]
    frame = pd.DataFrame({"A": [1], "B": ["x"]})
    with mock.patch("security_notebook_tools._adx.dataframe_from_result_table") as conv:
        conv.return_value = frame
        df = _table_to_df(table)
    conv.assert_called_once_with(table)
    assert df.attrs["kql_types"] == {"A": "long", "B": "datetime"}


def _adx():
    return ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())


@pytest.mark.parametrize(
    ("code", "fragment"),
    [
        ("BadRequest_SyntaxError", "syntax error"),
        ("BadRequest_EntityNotFound", "was not found"),
        ("BadRequest_SemanticError", "semantic error"),
        ("LimitsExceeded", "service limit"),
        ("Request_Timeout", "timed out"),
    ],
)
def test_kusto_api_error_code_hints(patched, code, fragment):
    client, _, _ = patched
    client.execute_query.side_effect = KustoApiError(
        {"error": {"code": code, "message": "m", "@message": "details"}}
    )
    with pytest.raises(QueryError, match=fragment) as ei:
        _adx().query("T")
    assert f"service error code: {code}" in str(ei.value)


def test_kusto_multi_api_error_code_hint(patched):
    client, _, _ = patched
    client.execute_query.side_effect = KustoMultiApiError(
        [
            {
                "OneApiErrors": [
                    {"error": {"code": "BadRequest_SyntaxError", "message": "m", "@message": "d"}}
                ]
            }
        ]
    )
    with pytest.raises(QueryError, match="syntax error"):
        _adx().query("T")


def test_credential_unavailable(patched):
    client, _, _ = patched
    client.execute_query.side_effect = CredentialUnavailableError("az missing")
    with pytest.raises(QueryError, match="Install the Azure CLI and run `az login`"):
        _adx().query("T")


@pytest.mark.parametrize(
    ("error", "fragment"),
    [
        (KustoClosedError(), "client was closed"),
        (KustoClientError("bad"), "client side"),
        (KustoError("odd"), "KustoError: odd"),
    ],
)
def test_other_kusto_errors_are_explained(patched, caplog, error, fragment):
    client, _, _ = patched
    client.execute_query.side_effect = error
    with pytest.raises(QueryError, match=fragment):
        _adx().query("T")
    assert not any(r.exc_info for r in caplog.records)


def test_unexpected_error_is_wrapped_and_logged(patched, caplog):
    client, _, _ = patched
    boom = RuntimeError("boom")
    client.execute_query.side_effect = boom
    with (
        caplog.at_level(logging.ERROR, logger="security_notebook_tools"),
        pytest.raises(QueryError, match="Unexpected RuntimeError during ADX query") as ei,
    ):
        _adx().query("T")
    assert ei.value.__cause__ is boom
    assert [r for r in caplog.records if r.exc_info][0].exc_info[1] is boom


def test_unexpected_error_converting_and_constructing(patched):
    client, _, conv = patched
    client.execute_query.return_value = mock.Mock(primary_results=[object()])
    conv.side_effect = ValueError("x")
    with pytest.raises(QueryError, match="Unexpected ValueError during ADX query"):
        _adx().query("T")
    with (
        mock.patch("security_notebook_tools._adx.KustoClient", side_effect=OSError("x")),
        pytest.raises(QueryError, match="ADX client setup"),
    ):
        _adx()


def test_configuration_errors_and_interrupts_are_not_wrapped(patched):
    client, _, _ = patched
    with pytest.raises(ConfigurationError):
        _adx().show("drop table T")
    client.execute_query.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        _adx().query("T")


# --- logging ------------------------------------------------------------------------------------

SECRET_KQL = (
    "T | where Email == 'bob.smith@contoso.com' and Ip == '203.0.113.77' "
    '| where Note == "topsecretvalue" | take 5'
)
LEAKS = ("bob.smith", "203.0.113.77", "topsecretvalue", "Email ==", "contoso")


def test_client_creation_and_query_are_logged(patched, caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    client, _, conv = patched
    client.execute_query.return_value.primary_results = ["t1"]
    conv.return_value = pd.DataFrame({"a": [1, 2]})
    c = ADXClient("https://c.westeurope.kusto.windows.net", "db", credential=mock.Mock())
    c.query(SECRET_KQL)
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("Kusto client creation: done in ") for m in messages)
    assert "ADX client ready for c?…(len 30) (default database: db…(len 2))" in messages
    done = next(m for m in messages if m.startswith("Kusto query: done in "))
    assert "database=db…(len 2) kql=hmac:" in done
    assert any(
        m.startswith("pandas DataFrame conversion: done in ") and "rows=[2]" in m for m in messages
    )
    assert "https://" not in caplog.text


def test_known_failure_is_one_dependency_warning_and_no_error(patched, caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    client, _, _ = patched
    client.execute_query.side_effect = KustoServiceError("Bad near 'topsecretvalue' by bob@x.io")
    with pytest.raises(QueryError):
        _adx().query(SECRET_KQL)
    (record,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.levelno == logging.WARNING
    assert record.exc_info is None
    assert "Kusto query: failed after" in record.getMessage()
    assert "KustoServiceError: Bad near '…' by <email>" in record.getMessage()


def test_unexpected_error_is_one_error_and_a_dependency_warning(patched, caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    client, _, _ = patched
    client.execute_query.side_effect = RuntimeError("boom")
    with pytest.raises(QueryError):
        _adx().query("T")
    levels = [r.levelno for r in caplog.records if r.levelno >= logging.WARNING]
    assert levels == [logging.WARNING, logging.ERROR]


def test_command_is_logged_as_a_command(patched, caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    client, _, conv = patched
    client.execute_mgmt.return_value.primary_results = ["m"]
    conv.return_value = pd.DataFrame()
    _adx().show(".show tables")
    assert "Kusto command: done in" in caplog.text


def test_kql_and_service_text_are_never_logged(patched, caplog, _log_file):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")  # DEBUG carries raw text
    client, _, conv = patched
    echo = "near 'topsecretvalue' for bob.smith@contoso.com from 203.0.113.77"
    client.execute_query.return_value.primary_results = ["t"]
    conv.return_value = pd.DataFrame({"a": [1]})
    _adx().query(SECRET_KQL)
    for error in (KustoServiceError(echo), KustoError(echo), KustoNetworkError("u"), OSError(echo)):
        client.execute_query.side_effect = error
        with pytest.raises(QueryError):
            _adx().query(SECRET_KQL)
    # the file (redacted), and every message (caplog.text would add its own raw tracebacks)
    logged = _log_file.read_text(encoding="utf-8") + "\n".join(
        r.getMessage() for r in caplog.records
    )
    for leak in LEAKS:
        assert leak not in logged
    assert "kql=hmac:" in logged


# --- Workspace URL: every query passes the cost guard ---------------------------------------------

RESOURCE_ID = (
    "/subscriptions/22222222-2222-2222-2222-222222222222/resourcegroups/rg"
    "/providers/microsoft.operationalinsights/workspaces/sentinel-ws"
)
WORKSPACE_URL = f"https://adx.monitor.azure.com{RESOURCE_ID}"
POLICY = TablePolicy(
    customer_id="11111111-1111-1111-1111-111111111111",
    tables={
        "signinlogs": ("SigninLogs", "Analytics"),
        "aux_cl": ("Aux_CL", "Auxiliary"),
        "basic_cl": ("Basic_CL", "Basic"),
    },
    functions={"savedparser": "SavedParser"},
)


@pytest.fixture
def workspace(patched, monkeypatch):
    monkeypatch.delenv("ADX_DATABASE", raising=False)
    monkeypatch.delenv("AZURE_TENANT_ID", raising=False)
    client, _, conv = patched
    client.execute_query.return_value.primary_results = []
    client.execute_query.return_value.tables = []
    client.execute_mgmt.return_value.primary_results = []
    client.execute_mgmt.return_value.tables = []
    conv.side_effect = lambda t: t
    with mock.patch("security_notebook_tools._adx.get_policy", return_value=POLICY) as get_policy:
        yield client, get_policy


def test_workspace_client_keeps_the_path_and_finds_the_workspace(patched, workspace):
    _, kcsb, _ = patched
    cred = mock.Mock()
    c = ADXClient(WORKSPACE_URL, credential=cred)
    kcsb.with_azure_token_credential.assert_called_once_with(WORKSPACE_URL, cred)
    assert c.workspace_resource_id == RESOURCE_ID


def test_workspace_query_reads_policy_with_tenant_and_uses_workspace_database(workspace):
    client, get_policy = workspace
    cred = mock.Mock()
    ADXClient(WORKSPACE_URL, credential=cred, tenant_id="contoso.com").query_tables("SigninLogs")
    get_policy.assert_called_once_with(RESOURCE_ID, None, cred, "contoso.com")
    assert client.execute_query.call_args.args[0] == "sentinel-ws"


@pytest.mark.parametrize(
    "kql",
    [
        "Aux_CL | take 1",
        "Basic_CL | take 1",
        "SigninLogs | join (Aux_CL) on k",
        "SigninLogs | where x in ((Basic_CL | project x))",
        "let t = Aux_CL; t | take 1",
        "union SigninLogs, Aux_CL",
        "union *",
        "union Aux*",
        "search 'x'",
        "find 'x'",
        "table('Aux_CL')",
        "SavedParser | take 1",
        "SavedParser()",
        "UnknownTable | take 1",
        "workspace('other').SigninLogs",
        "app('other').requests",
        "resource('/subscriptions/x').T",
        "adx('https://c.kusto.windows.net/db').T",
        "database('other-workspace').SigninLogs",
        "cluster('adx.monitor.azure.com').database('other').SigninLogs",
        "external_table('Lake')",
        "externaldata(a:string)[h@'https://x']",
        "SigninLogs | evaluate http_request('https://x')",
        "['Aux_CL'] | take 1",
        "['table']('Aux_CL')",
        ".show functions",  # a command sent as a query is analysed like any query
    ],
)
def test_workspace_cost_guard_rejects_before_sending(workspace, kql):
    client, _ = workspace
    c = ADXClient(WORKSPACE_URL, credential=mock.Mock())
    with pytest.raises(ConfigurationError):
        c.query_tables(kql)
    client.execute_query.assert_not_called()
    client.execute_mgmt.assert_not_called()


@pytest.mark.parametrize("error", [QueryError("no ARM access"), QueryConnectionError("down")])
def test_workspace_fails_closed_when_plans_cannot_be_read(workspace, error):
    client, get_policy = workspace
    get_policy.side_effect = error
    c = ADXClient(WORKSPACE_URL, credential=mock.Mock())
    with pytest.raises(QueryError):
        c.query_tables("SigninLogs")
    client.execute_query.assert_not_called()


@pytest.mark.parametrize(
    "command",
    [
        ".show functions | join (Aux_CL) on x",
        ".show tables | union Aux_CL",
        ".show functions; Aux_CL",
        ".show functions\nAux_CL",
        ".show functions\r\nAux_CL",
        ".show functions <| Aux_CL",
        ".show function ['x']",
        ".show",
        ".show functions\x0bAux_CL",
        ".show functions\u2028Aux_CL",
    ],
)
def test_workspace_show_rejects_anything_but_plain_words(workspace, command):
    client, _ = workspace
    c = ADXClient(WORKSPACE_URL, credential=mock.Mock())
    with pytest.raises(ConfigurationError):
        c.show(command)
    client.execute_mgmt.assert_not_called()


@pytest.mark.parametrize(
    "command",
    [
        ".show functions",
        ".SHOW function my_func",
        "  .show database sentinel-ws schema as json  ",
    ],
)
def test_workspace_show_allows_the_documented_commands(workspace, command):
    client, get_policy = workspace
    c = ADXClient(WORKSPACE_URL, credential=mock.Mock())
    assert c.show(command).empty
    assert client.execute_mgmt.call_args.args[:2] == ("sentinel-ws", command)
    get_policy.assert_not_called()


def test_workspace_rejects_another_database_per_call(workspace):
    client, get_policy = workspace
    c = ADXClient(WORKSPACE_URL, credential=mock.Mock())
    with pytest.raises(ConfigurationError, match="ADX_DATABASE"):
        c.query_tables("SigninLogs", "other-workspace")
    with pytest.raises(ConfigurationError, match="ADX_DATABASE"):
        c.show(".show functions", "other-workspace")
    client.execute_query.assert_not_called()
    client.execute_mgmt.assert_not_called()
    get_policy.assert_not_called()


def test_workspace_rejects_another_default_database(workspace):
    client, _ = workspace
    c = ADXClient(WORKSPACE_URL, "other-workspace", credential=mock.Mock())
    with pytest.raises(ConfigurationError, match="ADX_DATABASE"):
        c.query_tables("SigninLogs")
    client.execute_query.assert_not_called()


def test_real_cluster_is_not_cost_checked(workspace):
    client, get_policy = workspace
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    c.query_tables("Aux_CL | take 1")
    get_policy.assert_not_called()
    assert client.execute_query.call_args.args[0] == "db"


def _info_response(*rows):
    table = mock.Mock(table_kind="QueryCompletionInformation", rows=list(rows))
    return mock.Mock(primary_results=["t"], tables=[table])


def test_profile_attaches_statistics(patched):
    client, _, conv = patched
    conv.side_effect = lambda t: pd.DataFrame({"a": [1]})
    row = {"EventTypeName": "QueryResourceConsumption", "Payload": '{"ExecutionTime": 2.0}'}
    client.execute_query.return_value = _info_response(row)
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    assert c.query_tables("T", profile=True)[0].attrs["_statistics"] == {"ExecutionTime": 2.0}
    assert "_statistics" not in c.query_tables("T")[0].attrs


def test_profile_without_statistics_table(patched):
    client, _, conv = patched
    conv.side_effect = lambda t: pd.DataFrame({"a": [1]})
    client.execute_query.return_value = mock.Mock(primary_results=["t"], tables=[])
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    assert c.query_tables("T", profile=True)[0].attrs["_statistics"] is None


def test_profile_with_mock_tables_does_not_crash(patched):
    client, _, conv = patched
    conv.side_effect = lambda t: pd.DataFrame({"a": [1]})
    client.execute_query.return_value.primary_results = ["t"]
    c = ADXClient("https://c.kusto.windows.net", "db", credential=mock.Mock())
    assert c.query_tables("T", profile=True)[0].attrs["_statistics"] is None


def test_kusto_syntax_error_reports_position_and_excerpt(patched, caplog):
    caplog.set_level(logging.INFO)
    client, _, _ = patched
    client.execute_query.side_effect = KustoApiError(
        {
            "error": {
                "code": "BadRequest_SyntaxError",
                "message": "Request is invalid and cannot be processed: Syntax error",
                "@type": "Kusto.Data.Exceptions.SyntaxException",
                "@message": "Syntax error: Query could not be parsed at 'x' [line:position=2:3]",
            }
        }
    )
    with pytest.raises(QueryError) as ei:
        _adx().query("T\n| where a == 1")
    exc = ei.value
    assert "KQL syntax error at line 2, column 3: Query could not" in str(exc)
    assert "service error code: BadRequest_SyntaxError" in str(exc)
    assert exc.__notes__ == ["2 | | where a == 1\n  |   ^"]
    assert exc.__cause__ is None
    assert exc.__suppress_context__
    assert "a == 1" not in caplog.text


def test_kusto_semantic_error_without_position_has_no_note(patched):
    client, _, _ = patched
    client.execute_query.side_effect = KustoApiError(
        {
            "error": {
                "code": "BadRequest_SemanticError",
                "message": "m",
                "@message": "No such column",
            }
        }
    )
    with pytest.raises(QueryError, match="KQL semantic error: No such column") as ei:
        _adx().query("T")
    assert not hasattr(ei.value, "__notes__")


def test_kusto_kql_error_recognised_by_type_alone(patched):
    client, _, _ = patched
    client.execute_query.side_effect = KustoApiError(
        {
            "error": {
                "code": "General_BadRequest",
                "message": "m",
                "@type": "Kusto.Data.Exceptions.SyntaxException",
                "@message": "Syntax error",
            }
        }
    )
    with pytest.raises(QueryError, match="KQL syntax error: Syntax error") as ei:
        _adx().query("T")
    assert ei.value.__cause__ is None


def test_kusto_kql_error_recognised_from_message_text(patched):
    # As a real cluster sends it: the code is generic, only the text names a semantic error.
    client, _, _ = patched
    client.execute_query.side_effect = KustoApiError(
        {
            "error": {
                "code": "General_BadRequest",
                "message": "Request is invalid and cannot be executed.",
                "@message": "Request is invalid and cannot be processed: Semantic error: SEM0100: "
                "'summarize' operator: Failed to resolve scalar expression named 'SeverityLevel'",
            }
        }
    )
    with pytest.raises(QueryError) as ei:
        _adx().query("T")
    assert str(ei.value) == (
        "ADX query failed: KQL semantic error: SEM0100: 'summarize' operator: Failed to resolve "
        "scalar expression named 'SeverityLevel' (service error code: General_BadRequest)"
    )
    assert ei.value.__cause__ is None


# --- partial results and the client-side deadline -----------------------------------------------

TRUNCATED = "Query result set has exceeded the internal record count limit"


def _partial_response(*messages):
    return mock.Mock(
        primary_results=["t"],
        tables=[],
        errors_count=len(messages),
        get_exceptions=lambda: messages,
    )


def test_truncated_result_raises_partial_result_error_with_the_data(patched):
    client, _, conv = patched
    frame = pd.DataFrame({"a": [1, 2]})
    conv.side_effect = lambda t: frame
    client.execute_query.return_value = _partial_response(TRUNCATED, "second")
    with pytest.raises(PartialResultError, match="partial results") as ei:
        _adx().query_tables("T")
    assert ei.value.partial_error == f"{TRUNCATED}; second"
    assert ei.value.partial_data == [frame]
    assert isinstance(ei.value, QueryError)


def test_partial_error_without_text_still_raises(patched):
    client, _, conv = patched
    conv.side_effect = lambda t: pd.DataFrame()
    client.execute_query.return_value = _partial_response()
    client.execute_query.return_value.errors_count = 1
    with pytest.raises(PartialResultError) as ei:
        _adx().query_tables("T")
    assert ei.value.partial_error == "the service reported an error"


def test_zero_errors_is_not_partial(patched):
    client, _, conv = patched
    conv.side_effect = lambda t: pd.DataFrame({"a": [1]})
    client.execute_query.return_value = _partial_response()
    assert _adx().query("T")["a"].tolist() == [1]


def test_command_ignores_error_count(patched):
    client, _, conv = patched
    conv.side_effect = lambda t: pd.DataFrame({"a": [1]})
    client.execute_mgmt.return_value = _partial_response(TRUNCATED)
    assert _adx().show(".show tables")["a"].tolist() == [1]


@pytest.fixture
def adx_partial(patched, monkeypatch):
    client, _, conv = patched
    monkeypatch.setenv("ADX_CLUSTER_URI", "https://env.kusto.windows.net")
    monkeypatch.setenv("ADX_DATABASE", "db1")
    conv.side_effect = lambda t: pd.DataFrame({"a": [1, 2]})
    client.execute_query.return_value = _partial_response(TRUNCATED)
    with mock.patch("security_notebook_tools._query.get_credential"):
        yield client


def test_exec_query_returns_flagged_partial_with_a_warning(adx_partial):
    with pytest.warns(UserWarning, match="partial results"):
        df = snt.exec_query("T", target="adx")
    assert df.attrs["partial"] is True
    assert df["a"].tolist() == [1, 2]


def test_exec_query_raise_on_partial_carries_flagged_tables(adx_partial):
    with pytest.raises(PartialResultError) as ei:
        snt.exec_query("T", target="adx", raise_on_partial=True)
    assert ei.value.partial_error == TRUNCATED
    assert [df.attrs["partial"] for df in ei.value.partial_data] == [True]


def test_partial_result_is_not_cached(adx_partial):
    with pytest.warns(UserWarning):
        snt.exec_query("T", target="adx")
    with pytest.warns(UserWarning):
        snt.exec_query("T", target="adx")
    assert adx_partial.execute_query.call_count == 2


def test_complete_result_after_a_partial_one_is_flagged_complete(adx_partial):
    with pytest.warns(UserWarning):
        snt.exec_query("T", target="adx")
    adx_partial.execute_query.return_value = _partial_response()
    assert snt.exec_query("T", target="adx").attrs["partial"] is False


@pytest.fixture
def hung_adx(patched, monkeypatch):
    """A Kusto client whose query blocks until the test ends; the 30 s grace is shrunk."""
    client, _, _ = patched
    release = threading.Event()
    client.execute_query.side_effect = lambda *args: release.wait(5)
    monkeypatch.setattr(adx_module, "_CLIENT_SERVER_DELTA", 0.02)
    yield client
    release.set()


def test_client_deadline_raises_timeout_error(hung_adx):
    props = {"servertimeout": timedelta(milliseconds=10)}
    with pytest.raises(QueryTimeoutError, match="no answer within 0.03 s.*abandoned"):
        _adx().query("T", properties=props)
    hung_adx.execute_query.assert_called_once()


def test_no_servertimeout_means_no_client_deadline(patched):
    client, _, _ = patched
    client.execute_query.return_value.primary_results = []
    main = threading.current_thread()
    seen = []
    client.execute_query.side_effect = lambda *args: (
        seen.append(threading.current_thread()),
        client.execute_query.return_value,
    )[1]
    _adx().query("T")
    assert seen == [main]
