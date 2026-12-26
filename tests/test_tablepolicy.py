import contextlib
import errno
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
import requests
from azure.core.credentials import AccessToken
from azure.core.exceptions import AzureError, ClientAuthenticationError
from azure.identity import CredentialUnavailableError
from conftest import RID, SEARCHES_URL, TABLES, TABLES_URL, WORKSPACE_URL, WS, _arm, _policy

from security_notebook_tools import _query
from security_notebook_tools import _tablepolicy as tp
from security_notebook_tools._auth import account_key
from security_notebook_tools._batch import _prefix
from security_notebook_tools._exceptions import (
    ConfigurationError,
    QueryConnectionError,
    QueryError,
)
from security_notebook_tools._kql import ARG_TABLE_NAMES, BATCH_PREFIX_RE
from security_notebook_tools._log import failure_logged, redact_exception_text
from security_notebook_tools._tablepolicy import TablePolicy, check_sentinel_query


def _clock(clock):
    """Patch only this module's clock: ``clock[0]`` is the monotonic time in ``_tablepolicy``."""
    return mock.patch.object(tp, "time", SimpleNamespace(monotonic=lambda: clock[0]))


@contextlib.contextmanager
def _patched_arm(fake):
    """Serve ARM answers from ``fake`` (see ``conftest._arm``) with no real client."""
    with mock.patch.object(tp, "_get_json", fake), mock.patch.object(tp, "_arm_client") as client:
        yield client


@pytest.fixture
def arm():
    fake = _arm()
    with _patched_arm(fake) as client:
        fake.client = client
        yield fake


@pytest.fixture
def policy():
    return _policy()


# --- fetching, validation, caching --------------------------------------------------------------


def test_policy_contents_and_urls(arm):
    policy = tp.get_policy(RID, WS, mock.Mock())
    assert arm.calls == [WORKSPACE_URL, TABLES_URL, SEARCHES_URL]
    assert policy.customer_id == WS
    assert policy.tables["signinlogs"] == ("SigninLogs", "Analytics")
    assert policy.tables["aux_cl"] == ("Aux_CL", "Auxiliary")
    assert policy.tables["noplan_cl"] == ("NoPlan_CL", "")
    assert policy.functions == {"myfunc": "MyFunc"}


def test_paging_follows_next_link():
    fake = _arm(table_pages=[TABLES[:3], TABLES[3:6], TABLES[6:]])
    with _patched_arm(fake):
        policy = tp.get_policy(RID, WS, mock.Mock())
    assert fake.calls == [
        WORKSPACE_URL,
        TABLES_URL,
        f"{TABLES_URL}&$skiptoken=1",
        f"{TABLES_URL}&$skiptoken=2",
        SEARCHES_URL,
    ]
    assert {name for name, _ in policy.tables.values()} == {n for n, _ in TABLES}


def test_customer_id_mismatch(arm):
    with pytest.raises(ConfigurationError, match="does not match") as info:
        tp.get_policy(RID, "33333333-3333-3333-3333-333333333333", mock.Mock())
    assert "(3333…)" in str(info.value) and "(customerId 1111…)" in str(info.value)
    assert WS not in str(info.value) and "33333333-" not in str(info.value)


def test_fetch_error_detail_is_redacted():
    exc = ValueError("bad value 'SecretTable | where x == 1' in response")
    with (
        mock.patch.object(tp, "_get_json", side_effect=exc),
        mock.patch.object(tp, "_arm_client"),
        pytest.raises(QueryError, match="Could not verify") as info,
    ):
        tp.get_policy(RID, WS, mock.Mock())
    assert "ValueError: bad value" in str(info.value)
    assert "SecretTable" not in str(info.value)


def test_customer_id_compared_case_insensitively_and_on_cache_hit(arm):
    tp.get_policy(RID, WS.upper(), mock.Mock())
    other = "33333333-3333-3333-3333-333333333333"
    with pytest.raises(ConfigurationError, match="does not match"):
        tp.get_policy(RID, other, mock.Mock())  # cached policy, still compared
    assert arm.calls.count(WORKSPACE_URL) == 1


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("boom"),
        OSError("network down"),
        QueryError("HTTP 403 from Azure Resource Manager"),
        ValueError("bad json"),
    ],
)
def test_fails_closed_on_any_fetch_error(exc):
    with (
        mock.patch.object(tp, "_get_json", side_effect=exc),
        mock.patch.object(tp, "_arm_client"),
        pytest.raises(QueryError, match="Could not verify Sentinel table tiers.*not sent"),
    ):
        tp.get_policy(RID, WS, mock.Mock())
    assert not tp._cache  # nothing cached after a failure


def test_network_error_while_verifying_is_a_connection_error():
    reset = ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")
    exc = requests.ConnectionError("Connection aborted.")
    exc.__cause__ = reset
    with (
        mock.patch.object(tp, "_get_json", side_effect=exc),
        mock.patch.object(tp, "_arm_client"),
        pytest.raises(QueryConnectionError, match="reset by peer.*not sent") as ei,
    ):
        tp.get_policy(RID, WS, mock.Mock())
    assert isinstance(ei.value, QueryError)
    assert not tp._cache


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tables": []},  # no tables at all
        {"tables": [("", "Analytics")]},  # nameless table
        {"customer_id": None},
    ],
)
def test_malformed_responses_fail_closed(kwargs):
    with (
        mock.patch.object(tp, "_get_json", _arm(**kwargs)),
        mock.patch.object(tp, "_arm_client"),
        pytest.raises(QueryError, match="Could not verify"),
    ):
        tp.get_policy(RID, WS, mock.Mock())


def test_malformed_saved_search_fails_closed():
    original = _arm()

    def get_json(client, url, deadline=None):
        if url == SEARCHES_URL:
            return {"value": ["not a dict"]}
        return original(client, url)

    with (
        mock.patch.object(tp, "_get_json", get_json),
        mock.patch.object(tp, "_arm_client"),
        pytest.raises(QueryError, match="Could not verify"),
    ):
        tp.get_policy(RID, WS, mock.Mock())


def test_cache_reuse_and_expiry(arm):
    clock = [1000.0]
    with _clock(clock):
        first = tp.get_policy(RID, WS, mock.Mock())
        clock[0] += tp.CACHE_TTL_SECONDS - 1
        assert tp.get_policy(RID.upper(), WS, mock.Mock()) is first  # case-insensitive key
        assert len(arm.calls) == 3
        clock[0] += 2  # now past the TTL
        second = tp.get_policy(RID, WS, mock.Mock())
        assert second is not first
        assert len(arm.calls) == 6


def test_cache_is_per_tenant_and_clearable(arm):
    tp.get_policy(RID, WS, mock.Mock(), "tenant-a")
    tp.get_policy(RID, WS, mock.Mock(), "tenant-a")
    assert len(arm.calls) == 3
    tp.get_policy(RID, WS, mock.Mock(), "tenant-b")
    assert len(arm.calls) == 6
    tp.clear_policy_cache()
    tp.get_policy(RID, WS, mock.Mock(), "tenant-a")
    assert len(arm.calls) == 9


def test_cache_is_per_signed_in_account(arm, azure_profile):
    tp.get_policy(RID, WS, mock.Mock())
    tp.get_policy(RID, WS, mock.Mock())
    assert len(arm.calls) == 3
    azure_profile("bob@example.com")
    tp.get_policy(RID, WS, mock.Mock())
    assert len(arm.calls) == 6
    azure_profile()  # back to the first account: its entry is still there
    tp.get_policy(RID, WS, mock.Mock())
    assert len(arm.calls) == 6


def test_unknown_account_neither_reads_nor_writes_the_cache(arm, azure_profile):
    tp.get_policy(RID, WS, mock.Mock())
    azure_profile(None)
    tp.get_policy(RID, WS, mock.Mock())
    tp.get_policy(RID, WS, mock.Mock())
    assert len(arm.calls) == 9  # fetched each time, although an entry exists for some account
    assert len(tp._cache) == 1


def test_unknown_account_does_not_remember_a_failure(arm, azure_profile):
    azure_profile(None)
    fail = mock.Mock(side_effect=QueryError("down"))
    with mock.patch.object(tp, "_fetch_policy", fail):
        for _ in range(2):
            with pytest.raises(QueryError):
                tp.get_policy(RID, WS, mock.Mock())
    assert fail.call_count == 2
    assert not tp._failures


def test_failure_is_per_signed_in_account(arm, azure_profile):
    fail = mock.Mock(side_effect=QueryError("down"))
    with mock.patch.object(tp, "_fetch_policy", fail):
        with pytest.raises(QueryError):
            tp.get_policy(RID, WS, mock.Mock())
        azure_profile("bob@example.com")
        with pytest.raises(QueryError):
            tp.get_policy(RID, WS, mock.Mock())
    assert fail.call_count == 2


def test_policy_fetched_across_an_account_switch_is_not_cached(arm, azure_profile):
    real = tp._fetch_policy

    def fetch(*args):
        azure_profile("bob@example.com")
        return real(*args)

    with mock.patch.object(tp, "_fetch_policy", fetch):
        tp.get_policy(RID, WS, mock.Mock())
    assert not tp._cache


def test_fetch_does_not_hold_the_cache_lock(arm):
    # A slow fetch for one workspace must not block cached reads for another.
    held = []
    real = tp._fetch_policy

    def fetch(*args):
        held.append(tp._lock.locked())
        return real(*args)

    with mock.patch.object(tp, "_fetch_policy", fetch):
        tp.get_policy(RID, WS, mock.Mock())
    assert held == [False]


def test_policy_fetched_across_a_clear_is_not_cached(arm):
    real = tp._fetch_policy

    def fetch(*args):
        tp.clear_policy_cache()
        return real(*args)

    with mock.patch.object(tp, "_fetch_policy", fetch):
        tp.get_policy(RID, WS, mock.Mock())
    assert not tp._cache


def test_fetch_failure_is_cached_briefly_and_cleared(arm):
    clock = [1000.0]
    fail = mock.Mock(side_effect=QueryError("down"))
    with _clock(clock):
        with mock.patch.object(tp, "_fetch_policy", fail):
            with pytest.raises(QueryError) as first:
                tp.get_policy(RID, WS, mock.Mock())
            assert "remembered" not in str(first.value)  # the live failure is not annotated
            clock[0] += tp.FAILURE_TTL_SECONDS - 1
            with pytest.raises(QueryError, match="Could not verify") as remembered:
                tp.get_policy(RID, WS, mock.Mock())
            assert fail.call_count == 1  # the queued caller did not fetch again
            message = str(remembered.value)
            assert f"less than {tp.FAILURE_TTL_SECONDS:g} s ago" in message
            assert "remembered from a failed lookup" in message
            assert "clear_cache() retries at once" in message
            tp.clear_policy_cache()
            with pytest.raises(QueryError):
                tp.get_policy(RID, WS, mock.Mock())
            assert fail.call_count == 2
            clock[0] += tp.FAILURE_TTL_SECONDS + 1
            with pytest.raises(QueryError):
                tp.get_policy(RID, WS, mock.Mock())
            assert fail.call_count == 3
        clock[0] += tp.FAILURE_TTL_SECONDS + 1
        with mock.patch.object(tp, "_get_json", _arm()):
            assert tp.get_policy(RID, WS, mock.Mock())  # recovers once the fetch works


def test_fetch_stops_at_the_total_deadline():
    client = mock.MagicMock()
    with (
        mock.patch.object(tp, "FETCH_DEADLINE_SECONDS", -1.0),
        mock.patch.object(tp, "_arm_client", return_value=client),
        pytest.raises(QueryError, match="Could not verify.*took longer"),
    ):
        tp.get_policy(RID, WS, mock.Mock())
    client.__enter__.return_value.send_request.assert_not_called()
    assert not tp._cache


def test_cache_age_counts_from_the_start_of_the_fetch(arm):
    clock = [1000.0]
    real = tp._fetch_policy

    def slow_fetch(*args):
        clock[0] += 100
        return real(*args)

    with (
        _clock(clock),
        mock.patch.object(tp, "_fetch_policy", slow_fetch),
    ):
        policy = tp.get_policy(RID, WS, mock.Mock())
        assert policy.fetched_at == 1000.0
        clock[0] = 1000.0 + tp.CACHE_TTL_SECONDS + 1
        assert tp.get_policy(RID, WS, mock.Mock()) is not policy


def test_next_link_must_stay_on_arm():
    for link in (
        "https://evil.example/tables",
        "http://management.azure.com/tables",
        "https://management.azure.com.evil.example/tables",
        "https://user@management.azure.com/tables",
        "https://management.azure.com:8443/tables",
    ):
        pages = [{"value": [], "nextLink": link}]
        with (
            mock.patch.object(tp, "_get_json", side_effect=pages),
            pytest.raises(QueryError, match="outside Azure Resource Manager"),
        ):
            tp._get_all(mock.Mock(), TABLES_URL)
    ok = "https://MANAGEMENT.azure.com/subscriptions/x?api-version=1"
    assert tp._check_next_link(ok) == ok


@pytest.mark.parametrize("page", [{}, {"nextLink": TABLES_URL}, {"value": None}, {"value": {}}])
def test_page_without_value_list_fails_closed(page):
    with (
        mock.patch.object(tp, "_get_json", return_value=page),
        pytest.raises(QueryError, match="no 'value' list"),
    ):
        tp._get_all(mock.Mock(), TABLES_URL)


def test_next_link_that_is_not_text_fails_closed():
    with (
        mock.patch.object(tp, "_get_json", return_value={"value": [], "nextLink": 5}),
        pytest.raises(QueryError, match="'nextLink'"),
    ):
        tp._get_all(mock.Mock(), TABLES_URL)


def test_paging_is_bounded():
    page = {"value": [], "nextLink": TABLES_URL}
    with (
        mock.patch.object(tp, "_get_json", return_value=page),
        pytest.raises(QueryError, match="pages"),
    ):
        tp._get_all(mock.Mock(), TABLES_URL)


def test_get_json_sets_timeouts_and_checks_status():
    client = mock.Mock()
    client.send_request.return_value = mock.Mock(status_code=200, content=b'{"a": 1}')
    assert tp._get_json(client, TABLES_URL) == {"a": 1}
    kwargs = client.send_request.call_args.kwargs
    assert kwargs["connection_timeout"] > 0
    assert kwargs["read_timeout"] > 0
    client.send_request.return_value = mock.Mock(status_code=403, content=b"{}")
    with pytest.raises(QueryError, match="403"):
        tp._get_json(client, TABLES_URL)
    client.send_request.return_value = mock.Mock(status_code=200, content=b"[1]")
    with pytest.raises(QueryError, match="not a JSON object"):
        tp._get_json(client, TABLES_URL)


def test_arm_client_sends_bearer_token_for_arm_scope():
    cred = mock.Mock(spec=["get_token"])
    cred.get_token.return_value = AccessToken("secret-token", int(time.time()) + 3600)
    sent = []

    def fake_request(self, method, url, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"value": []}'
        response.url = url
        response.raw = mock.Mock()
        response.raw.stream.side_effect = lambda *a, **k: iter([response._content])
        sent.append((method, url, kwargs))
        return response

    with (
        mock.patch.object(requests.Session, "request", fake_request),
        tp._arm_client(cred) as client,
    ):
        assert tp._get_json(client, TABLES_URL) == {"value": []}
    method, url, kwargs = sent[0]
    assert (method, url) == ("GET", TABLES_URL)
    assert kwargs["headers"]["Authorization"] == "Bearer secret-token"
    assert kwargs["timeout"] == (tp._CONNECT_TIMEOUT, tp._READ_TIMEOUT)
    assert kwargs["allow_redirects"] is False
    cred.get_token.assert_called_once_with("https://management.azure.com/.default")


def test_get_json_bounds_the_request_by_the_time_left_to_the_deadline():
    client = mock.Mock()
    client.send_request.return_value = mock.Mock(status_code=200, content=b"{}")
    clock = [1000.0]
    with _clock(clock):
        tp._get_json(client, TABLES_URL, deadline=1004.0)
    kwargs = client.send_request.call_args.kwargs
    assert kwargs["timeout"] == 4.0
    assert kwargs["read_timeout"] <= 4.0
    assert kwargs["connection_timeout"] > 0


def _arm_session(handler):
    """Patch the HTTP session under the real ARM pipeline; ``handler(attempt)`` makes the answer."""
    attempts = []

    def fake_request(self, method, url, **kwargs):
        attempts.append(url)
        return handler(len(attempts))

    return attempts, mock.patch.object(requests.Session, "request", fake_request)


def _arm_credential():
    cred = mock.Mock(spec=["get_token"])
    cred.get_token.return_value = AccessToken("secret-token", int(time.time()) + 3600)
    return cred


def test_retry_after_is_capped_so_a_throttled_fetch_cannot_hang():
    def throttled(_attempt):
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "3600"
        response._content = b"{}"
        response.raw = mock.Mock()
        response.raw.stream.side_effect = lambda *a, **k: iter([b"{}"])
        return response

    attempts, session = _arm_session(throttled)
    pauses = []
    with (
        session,
        mock.patch("time.sleep", pauses.append),
        tp._arm_client(_arm_credential()) as client,
        pytest.raises(QueryError, match="429"),
    ):
        tp._get_json(client, TABLES_URL, deadline=time.monotonic() + 3600)
    assert len(attempts) == 4
    assert pauses
    assert max(pauses) <= tp._MAX_RETRY_SLEEP


def test_retries_stop_at_the_deadline_and_the_fetch_fails_closed():
    real_sleep = time.sleep

    def slow_failure(_attempt):
        real_sleep(0.2)
        raise requests.ConnectionError("down")

    attempts, session = _arm_session(slow_failure)
    with (
        session,
        mock.patch("time.sleep"),  # no pause between attempts; the attempts themselves take time
        tp._arm_client(_arm_credential()) as client,
        pytest.raises(AzureError),
    ):
        tp._get_json(client, TABLES_URL, deadline=time.monotonic() + 0.3)
    assert 1 <= len(attempts) < 4


def test_tokens_are_not_logged(arm, caplog):
    caplog.set_level("DEBUG", logger="security_notebook_tools")
    cred = mock.Mock()
    cred.get_token.return_value = AccessToken("secret-token", int(time.time()) + 3600)
    tp.get_policy(RID, WS, cred)
    assert "secret-token" not in caplog.text


# --- query checks -------------------------------------------------------------------------------

ALLOWED = [
    "SigninLogs | take 10",
    "DeviceEvents | where ActionType == 'x' | take 5",
    "SigninLogs\n| where TimeGenerated > ago(1d)\n"
    "| summarize count() by bin(TimeGenerated, 1h), UserPrincipalName\n| order by count_ desc",
    "let u = dynamic(['a']); SigninLogs | where UserPrincipalName in (u)",
    "let recent = SigninLogs | where TimeGenerated > ago(1d);"
    " recent | join kind=inner (AuditLogs | take 1) on Id",
    "let x = SigninLogs | where a == 1; let y = AuditLogs; x | join y on k",
    "SigninLogs | join kind=leftouter hint.strategy=broadcast AuditLogs on CorrelationId",
    "SigninLogs | join (AuditLogs | take 1) on $left.A == $right.B",
    "SigninLogs | lookup kind=leftouter (AuditLogs) on Id",
    "union SigninLogs, AuditLogs",
    "union kind=outer withsource=T SigninLogs, (AuditLogs | take 1)",
    "SigninLogs | union (AuditLogs | extend x = Size * 2)",  # `*` inside a sub-query is arithmetic
    "union (SigninLogs | where a * b > 1), (AuditLogs | take 1)",
    "SigninLogs | union AuditLogs | count",
    "print now()",
    "print x = 1",
    "datatable(a:int, b:string) [1, 'x']",
    "range x from 1 to 10 step 1",
    "SigninLogs | evaluate bag_unpack(DeviceDetail)",
    "SigninLogs | evaluate hint.distribution=single bag_unpack(DeviceDetail, 'p_')",
    # a name that is only text inside a string or a comment
    "SigninLogs | where Msg == 'MyFunc' // Aux_CL MyFunc\n| take 1",
    'SigninLogs | where Msg == "Aux_CL" and Other == "union *"',
    'SigninLogs | where Msg == @"C:\\" | take 1',
    "SigninLogs | where Msg has ```Aux_CL``` | take 1",
    "let start = ago(7d); let n = 5; SigninLogs | where TimeGenerated > start | take n",
    "let f = (x:int) { SigninLogs | take x }; f(3)",
    "let f = (t:(a:string), n:int) { t | take n }; f(SigninLogs, 3)",
    "let T2 = materialize(SigninLogs | take 10); T2 | count",
    "SigninLogs | extend n = toscalar(AuditLogs | count)",
    "SigninLogs | where x in (AuditLogs | project y)",
    "SigninLogs | where tostring(Properties.a) has_any ('a', 'b') and isnotempty(Account)",
    "SigninLogs | project ['Some Col'], Properties['key']",
    "SigninLogs | as t | where true",
    "set notruncation; SigninLogs | take 1",
    "(SigninLogs | take 1) | count",
    "SigninLogs | where (a or b) and not (c == 1)",
    "SigninLogs | fork (take 1) (count)",
    "SigninLogs | parse-kv Col as (a:string, b:long) with (pair_delimiter=';')",
    "SigninLogs | where A !in (dynamic([1, 2])) | where B !in~ ('x')",
    "SigninLogs | partition by UserId ( top 2 by TimeGenerated )",
    "SigninLogs | extend a = column_ifexists('Aux_CL', '')",
    "SigninLogs | summarize count() by bin(TimeGenerated, 1h)",
    'SigninLogs | extend x = tostring(parse_json(Props).a) | where x has "b"',
    "SigninLogs | summarize arg_max(TimeGenerated, *) by UserPrincipalName",
    "let f = (n:int) { SigninLogs | take n }; f(5)",
    "DeviceEvents | join kind=leftouter (SigninLogs | project A) on A",
    "SigninLogs | summarize dcount(UserId), make_set(IPAddress, 5), percentile(Dur, 95)"
    " by bin(TimeGenerated, 1d)",
    "SigninLogs | extend r = row_number(), p = prev(UserId) | where array_length(Tags) > 0",
    "let f = (t:(a:string)) { t | take 1 }; let g = SigninLogs; f(g)",
    "let f = () { let h = 5; SigninLogs | take h }; f()",
    "SigninLogs | as T1 | join kind=inner (T1 | take 1) on UserId",
    "let f2 = () { 1 }; SigninLogs | partition by UserId ( top 2 by TimeGenerated )",
    "SigninLogs | partition hint.strategy=native by UserId { top 2 by TimeGenerated }",
    "SigninLogs | make-graph A --> B with SigninLogs on A",
    "let f = (t:(x:string)) { t | take 1 }; SigninLogs | invoke f()",
    "print 1 | evaluate pivot(x)",
    "SigninLogs | where x > 10m and y < 0x1F and z == 1e3 and w > 5min",
    # tabular operators on the allowlist
    "SigninLogs | top 5 by TimeGenerated desc | project-away Type | project-keep A, B",
    "SigninLogs | make-series c = count() default=0 on TimeGenerated step 1h by UserId",
    "SigninLogs | parse Msg with 'user=' User:string ' ip=' Ip:string | parse-where Msg with *",
    "SigninLogs | mv-expand Tags | mvexpand Other | project-rename U = UserId",
    "SigninLogs | summarize c = count() by bin(TimeGenerated, 1h) | render timechart",
    "SigninLogs | sort by TimeGenerated desc, UserId asc | order by UserId | take 5 | limit 3",
    "SigninLogs | distinct UserId | sample 5 | sample-distinct 3 of UserId | serialize | consume",
    "SigninLogs | top-nested 3 of UserId by c = count(), top-nested 2 of IPAddress by d = count()",
    "SigninLogs | top-hitters 5 of UserId by c = count() | project-reorder UserId",
    "SigninLogs | extend x = 1 | where x == 1 | filter x > 0 | getschema",
    "SigninLogs | mv-apply t = Tags on (where t has 'a' | take 1)",
    "SigninLogs | mv-apply t = Tags on (take 1)",
    "SigninLogs | fork (where a == 1) (summarize count()) F3 = (take 5)",
    "SigninLogs | fork (count) (getschema) (project a | take 1)",
    "SigninLogs | facet by UserId, Result with (take 10) with (summarize count() by UserId)",
    "SigninLogs | partition by UserId (SigninLogs | where a == 1 | take 1)",
    "SigninLogs | partition hint.strategy=shuffle by UserId { take 1 }",
    "SigninLogs | scan with_match_id=m declare (n:long = 0) with (step s1: Result == 0 => n = 1;)",
    "SigninLogs | reduce by Msg | as R | where 1 == 1",
    "SigninLogs | make-graph Src --> Dst with SigninLogs on UserId, AuditLogs on UserId"
    " | graph-to-table nodes",
    "SigninLogs | make-graph Src --> Dst | graph-match (a)-[e]->(b) where a.x == 1 project a.y"
    " | take 1",
    "SigninLogs | make-graph Src --> Dst | graph-shortest-paths (a)-[e*1..3]->(b) project a"
    " | graph-mark-components",
    "SigninLogs | lookup kind=leftouter (AuditLogs) on UserId | extend z = 1",
    "SigninLogs | extend x = Join, y = Partition, z = Union",  # mixed case: just column names
    # Azure Resource Graph: arg("").<table> is a free, read-only source
    'arg("").Resources | where type == "microsoft.compute/virtualmachines" | project id, name',
    "arg('').ResourceContainers | take 5",
    'arg("").resources | take 1',  # ARG table names are case-insensitive
    'arg ( "" ) . Resources | take 1',  # spacing does not matter
    'arg("") // c\n.SecurityResources | take 1',
    'SigninLogs | join hint.remote=left (arg("").Resources | project id)'
    " on $left.ResourceId == $right.id",
    'SigninLogs | join kind=inner hint.remote=right arg("").Resources on $left.A == $right.id',
    'SigninLogs | lookup kind=leftouter hint.remote=auto (arg("").Resources) on id',
    'SigninLogs | join hint.remote=local (arg("").Resources) on id',
    'union SigninLogs, (arg("").SecurityResources | take 1)',
    'union arg("").Resources, SigninLogs',
    'SigninLogs | union arg("").Resources | count',
    'let r = arg("").Resources | project id; SigninLogs | where ResourceId in (r)',
    'let r = arg("").Resources; r | take 1',
    'SigninLogs | extend x = toscalar(arg("").Resources | count)',
    'SigninLogs | where ResourceId in (arg("").Resources | project id)',
    'let f = (t:(*)) { t | take 1 }; f(t=arg("").Resources)',
    'SigninLogs | make-graph a --> b with arg("").Resources on id, SigninLogs on id',
    'SigninLogs | fork (take 1) (join hint.remote=left (arg("").Resources) on id)',
    *[f'arg("").{name} | take 1' for name in ARG_TABLE_NAMES],
    # a `let` inside a bracket group is visible inside that group only
    "toscalar(let x = 1; print x)",
    "SigninLogs | where a in (let k = dynamic([1]); print k)",
    "(let k = SigninLogs | take 1; k | count)",
    "let m = materialize(let k = SigninLogs | take 1; k | take 1); m | count",
    "print a = toscalar(let f = () { print 1 }; print f())",
    "let U = SigninLogs; (let V = U; V | take 1) | count",
    # `as` names a result only as the `| as name` operator
    "SigninLogs | make-graph Src --> Dst | graph-to-table nodes as N | take 1",
    "SigninLogs | as hint.materialized=true T2 | join (T2 | take 1) on a",
    # lists after in / has_any whose elements are values, bound names or one tabular expression
    "SigninLogs | where A in ('a', 'b', 3) and B !in~ (dynamic([1]), 'c') and C has_all ('x', 'y')",
    "let u = dynamic(['a']); SigninLogs | where A in (u, 'b') | where B has_any (u, 'c')",
    "SigninLogs | where A in (AuditLogs | project B, C)",
    "SigninLogs | where A in (toint(B), 2) | where C in (-1, +2)",
    # a join kind may touch its bracket, a hyphenated operator is one word without spaces
    "SigninLogs | join kind=inner(AuditLogs) on A",
    "SigninLogs | project-away A | project-keep B | project-rename C = B | project-reorder C",
    # a scalar `let` may be named like a keyword; only functions may not
    "let limit = 10; let top = 5; SigninLogs | take limit | take top",
    "let f = (limit:int) { SigninLogs | take limit }; f(3)",
    # datetime and guid literals written without quotes
    "SigninLogs | where TimeGenerated > datetime(2026-01-01T00:00:00Z) | take 1",
    "SigninLogs | where A between (datetime(2026-01-01) .. datetime(2026-01-02 12:30:00.123Z))",
    "SigninLogs | where OperationId == guid(74be27de-1e4e-49d9-b579-fe0b331d3642)",
    "let from = datetime (2026-01-01T00:00:00.123+01:00); SigninLogs | where TimeGenerated > from",
    "SigninLogs | where TimeGenerated > datetime(2024-01-01T00:00:00Z)",
    "SigninLogs | where TimeGenerated > datetime(2024-01-01)",
    "SigninLogs | where TimeGenerated between (datetime(2024-01-01 10:30:00.1234567) .. now())",
    "SigninLogs | where TimeGenerated < datetime(2024-01-02T00:00:00+02:00)",
    "SigninLogs | where TimeGenerated < datetime(10/5/2023)",
    "let s = datetime(2024-01-01); SigninLogs | where TimeGenerated >= s",
    "SigninLogs | where A == datetime(null) or B == guid(null)",
    "SigninLogs | where Id == guid(74be27de-1e4e-49d9-b579-fe0b331d3642)",
    "SigninLogs | where Id in (guid(74BE27DE-1E4E-49D9-B579-FE0B331D3642), guid(null))",
    # one string in brackets that is a value: an array element, a datatable row, a bag index
    'SigninLogs | where Path in (dynamic(["C:\\Windows"]))',
    'datatable(a:string)[""] | union SigninLogs',
    'let paths = dynamic(["C:\\Windows"]); SigninLogs | where Path in (paths)',
    'let e = dynamic([""]); SigninLogs | where Path in (e)',
    'let t = datatable(a:string)[""]; t | take 1',
    'let hosts = dynamic(["Aux_CL"]); SigninLogs | where Host in (hosts)',
    'let hosts = dynamic([["a"], ["MyFunc"]]); SigninLogs | where Host in (hosts)',
    'let hosts = dynamic({"k": ["Aux_CL"]}); SigninLogs | where Host in (hosts)',
    "SigninLogs | extend a = Props['MyFunc']",
    "SigninLogs | extend a = Props ['MyFunc'], b = Props.x['Aux_CL']",
    'SigninLogs | extend a = tostring(Props["Aux_CL"]), b = parse_json(P)["a"]["MyFunc"]',
    "SigninLogs | where x in~ (dynamic(['Aux_CL']))",
    # a column in parentheses is not a table
    "SigninLogs | extend r = (Bytes) / 2",
    "SigninLogs | where (IsAdmin)",
    "SigninLogs | where A == (B) and (C) or not (D)",
    "SigninLogs | where A > 1 + (B)",
    "SigninLogs | extend r = 3 * (Bytes), s = (Other)",
    "SigninLogs | extend r = round((Bytes) / 1024, 2)",
    "SigninLogs | extend r = ((Bytes))",
    "SigninLogs | summarize s = sum(Bytes) by (Other)",
    "SigninLogs | where (x) in (AuditLogs | project y)",
    "SigninLogs | where A =~ (Other)",
    "SigninLogs | where A !~ (Other)",
    "SigninLogs | where A <= (Other)",
    "SigninLogs | where A >= (Other) and A != (Other)",
    "print dynamic(((Other)))",
    "print strlen(((Other)))",
    "let f = (s:string) { 1 }; f(Other)",
    # only the lower-case words are literals
    "let Dynamic = (t:(*)) { t | count }; SigninLogs | take 1",
    "let Datetime = 1; let GUID = 2; SigninLogs | take 1",
    # a `let` function called with columns, for its scalar parameters
    "let norm = (s:string){tolower(s)}; SigninLogs | extend u = norm(UserPrincipalName)",
    "let f = (x:int){x+1}; SigninLogs | where f(Bytes) > 3",
    "let f = (s:string, n:int){strcat(s, tostring(n))}; SigninLogs | extend u = f(Col, Num)",
    "let f = (s:string, n:int = 5){s}; SigninLogs | extend u = f(Col)",
    "let f = (s:string){s}; let g = () { SigninLogs | extend u = f(Col) }; g()",
    "let f = (T:(*), s:string){T}; SigninLogs | invoke f(Col)",
    "let f = (T:(*), s:string){T}; f(SigninLogs, Col)",
    "let f = (t:(*), s:dynamic, d:datetime){t}; f(SigninLogs, Col, Other)",
    # operator parameters before a name written in brackets
    "SigninLogs | join kind=inner ['SigninLogs'] on x",
    "let t = SigninLogs; SigninLogs | lookup kind=leftouter ['t'] on x",
    "union isfuzzy=true ['SigninLogs']",
    "union withsource=S ['SigninLogs']",
    "SigninLogs | join hint.remote=left ['SigninLogs'] on x",
    "SigninLogs | join hint.num_partitions=5 kind=inner hint.remote=left ['SigninLogs'] on x",
    "union kind=outer withsource=S isfuzzy=true ['SigninLogs'], ['AuditLogs']",
    "SigninLogs | union kind=outer ['AuditLogs']",
    # a quoted datetime
    'SigninLogs | where TimeGenerated > datetime("2024-01-01T00:00:00Z")',
    "SigninLogs | where TimeGenerated > datetime('2024-01-01;x|y')",
    # an obfuscated string
    'let key = h"secret"; SigninLogs | where K == key',
    "let key = H'secret'; SigninLogs | where K == key",
    'let key = h@"secret"; SigninLogs | where K == key',
    "print h'Aux_CL'",
    # a parameterised view
    "let f = view (x:int) { SigninLogs | take x }; f(3)",
    "let v = view () { SigninLogs }; v | take 1",
    "let f = () { SigninLogs; }; f()",
    "let f = () { SigninLogs ; AuditLogs }; f()",
    "let v = view () { SigninLogs }; v() | take 1",
    "let f = view (x:int) { let g = view (y:int) { SigninLogs | take y }; g(x) }; f(1)",
    # a long query with all of these
    "let lookback = 14d; let excluded = dynamic(['a@x.com','b@x.com']);"
    " let ips = datatable(IP:string, Label:string)['1.2.3.4','vpn'];"
    " let fails = SigninLogs | where TimeGenerated > ago(lookback)"
    " | where UserPrincipalName !in (excluded)"
    " | summarize Failures=count() by UserPrincipalName, IPAddress;"
    " let succ = materialize(SigninLogs | where ResultType == '0');"
    " let total = toscalar(fails | summarize sum(Failures));"
    " let enrich = (t:(UserPrincipalName:string, IPAddress:string))"
    " { t | join kind=leftouter ips on $left.IPAddress == $right.IP };"
    " fails | join kind=inner succ on UserPrincipalName | invoke enrich()"
    " | extend Share = todouble(Failures)/total | union (AuditLogs | take 5)",
    # a lone name in a scalar position, and a comma after the first pipe
    "print strlen((1))",
    "print hash((1))",
    "SigninLogs | where (a) > 1",
    "SigninLogs | project x = iff((a), 1, 2)",
    "SigninLogs | join ((SigninLogs | project a, b)) on a",
    "SigninLogs | join (SigninLogs | project a, b) on a",
    "SigninLogs | join hint.remote=hash((SigninLogs | take 1)) on a",
    "print dynamic([dynamic(['Aux_CL'])])",
    "print toscalar(dynamic(['Aux_CL']))",
    "SigninLogs | where a in (dynamic(['Aux_CL']))",
    "SigninLogs | extend d = dynamic({'k': ['Aux_CL']})",
    "SigninLogs | extend v = Props['k'], w = Props[h'k']",
    "SigninLogs | facet by a with (take 1)",
    'print d = dynamic({"a": 1}) | extend j = dynamic_to_json(d), o = toobject("[1]")',
    "print a = extract_json('$.a', '{\"a\": 1}')",
]


@pytest.mark.parametrize("kql", ALLOWED)
def test_allowed(policy, kql):
    check_sentinel_query(kql, policy)


# The spellings of the set operators: in, !in, in~, !in~, has_any, has_all and their negations.
LIST_OPERATORS = ["in", "!in", "in~", "!in~", "has_any", "has_all", "!has_any", "!has_all"]
# Every single-word name the analyzer gives a meaning of its own (keywords and operators).
KEYWORDS = sorted(w for w in tp._RESERVED_WORDS if w.isidentifier())
_LAMBDA = "(n:int, t:(*)) { t | take n }"
_KEYWORD_FUNCTION = "named like a KQL keyword"


def _kw_fragment(word):
    # `table()` is refused earlier, as a forbidden construct
    return "table()" if word == "table" else _KEYWORD_FUNCTION


# (query, text the message must contain)
REJECTED = [
    # tables not on the Analytics plan, unknown names, functions
    ("Basic_CL | take 1", "Basic_CL"),
    ("Aux_CL | take 1", "Aux_CL"),
    ("Lake_CL | take 1", "Lake_CL"),
    ("NoPlan_CL | take 1", "NoPlan_CL"),
    ("aux_cl | take 1", "Aux_CL"),
    ("Unknown | take 1", "Unknown"),
    ("MyFunc | take 1", "MyFunc"),
    ("MyFunc() | take 1", "MyFunc"),
    ("let r = myfunc(1); SigninLogs", "MyFunc"),
    ("_Im_NetworkSession(starttime=ago(1d))", "_Im_NetworkSession"),
    ("_Im_NetworkSession | take 1", "_Im_NetworkSession"),
    ("SigninLogs | invoke MyFunc()", "MyFunc"),
    ("SigninLogs | take 1; Unknown | take 1", "Unknown"),
    # escaped table names
    ("['Aux_CL'] | take 1", "Aux_CL"),
    ('["Aux_CL"] | take 1', "Aux_CL"),
    ("[ // c\n 'Aux_CL' ] | take 1", "Aux_CL"),
    # the name anywhere, not just in a source position
    ("SigninLogs | extend x = Aux_CL", "Aux_CL"),
    ("let Aux_CL = SigninLogs; Aux_CL", "Aux_CL"),
    ("SigninLogs | extend x = MyFunc", "MyFunc"),
    # escape hatches
    ("search *", "search"),
    ('search "x"', "search"),
    ("Search 'x'", "search"),
    ("find 'x'", "find"),
    ("find in (SigninLogs) where a == 1", "find"),
    ("union *", "wildcard"),
    ("union Sec*", "wildcard"),
    ("union SigninLogs, Sec*", "wildcard"),
    ("SigninLogs | union *", "wildcard"),
    ("union withsource=T *", "wildcard"),
    ("SigninLogs | union (AuditLogs*)", "wildcard"),
    ("SigninLogs | union (SecurityEvent*)", "wildcard"),  # a known table: only the `*` is wrong
    ("union isfuzzy=true (SecurityEvent*)", "wildcard"),
    ("union withsource=T (SecurityEvent * )", "wildcard"),
    ("union ((SecurityEvent*))", "wildcard"),
    ("union SigninLogs, (SecurityEvent*)", "wildcard"),
    ("union (SigninLogs | take 1), (SecurityEvent*)", "wildcard"),
    ("union (['SecurityEvent']*)", "wildcard"),
    ("union (Sec*)", "Sec"),
    ("union (*)", "data source"),
    ("UNION *", "UNION"),
    ("table('Aux_CL')", "table()"),
    ('SigninLogs | union table("X")', "table()"),
    ("workspace('w').SigninLogs", "workspace()"),
    ("app('a').requests", "app()"),
    ("resource('/subscriptions/x').T", "resource()"),
    ("adx('https://c.kusto.windows.net/db').T", "adx()"),
    ("cluster('c').database('d').T", "cluster()"),
    ("database('d').T", "database()"),
    ("external_table('T')", "external_table()"),
    ("externaldata(a:string)[@'https://x/y.csv']", "externaldata"),
    ("evaluate sql_request('Server=x', 'select 1')", "sql_request"),
    ("SigninLogs | evaluate http_request('https://x')", "http_request"),
    ("evaluate hint.x=1 cosmosdb_sql_request('a', 'b')", "cosmosdb_sql_request"),
    ("evaluate azure_digital_twins_query_request('a', 'b')", "azure_digital_twins"),
    ("evaluate mysql_request('a', 'b')", "mysql_request"),
    ("evaluate postgresql_request('a', 'b')", "postgresql_request"),
    ("evaluate http_request_post('a')", "http_request_post"),
    # a restricted or unknown table hidden in a subquery
    ("SigninLogs | join (Aux_CL | take 1) on x", "Aux_CL"),
    ("SigninLogs | join (Unknown | take 1) on x", "Unknown"),
    ("SigninLogs | join Unknown on x", "Unknown"),
    ("SigninLogs | join kind=inner hint.remote=left Aux_CL on x", "Aux_CL"),
    ("SigninLogs | lookup (Unknown) on x", "Unknown"),
    ("SigninLogs | extend n = toscalar(Aux_CL | count)", "Aux_CL"),
    ("SigninLogs | extend n = toscalar(Unknown | count)", "Unknown"),
    ("SigninLogs | extend n = toscalar(Unknown)", "Unknown"),
    ("SigninLogs | where x in (Aux_CL | project y)", "Aux_CL"),
    ("SigninLogs | where x in (Unknown | project y)", "Unknown"),
    ("SigninLogs | where x in (Unknown)", "Unknown"),
    ("let v = view() { Aux_CL }; v", "Aux_CL"),
    ("let v = view() { Unknown }; v", "Unknown"),
    ("let v = Unknown | take 1; v", "Unknown"),
    ("let m = materialize(Unknown); m", "Unknown"),
    ("SigninLogs | union (Unknown)", "Unknown"),
    ("SigninLogs | union (SigninLogs, Unknown)", "is ambiguous"),
    ("SigninLogs | evaluate ipv4_lookup(Unknown, ip, ip)", "Unknown"),
    ("let x = unknown_fn(1); SigninLogs", "unknown_fn"),
    ("let x = toscalar(print v = custom_fn(1)); SigninLogs", "custom_fn"),
    # text that cannot be analysed with certainty
    ("SigninLogs | where a == 'unterminated", "unterminated"),
    ("SigninLogs | where a == 'x\ny'", "unterminated"),
    ("SigninLogs\u200b| take 1", "unexpected character"),
    ("SigninLogs // c\x85 Aux_CL", "line-separator"),
    ("SigninLogs | take (1", "unbalanced"),
    ("SigninLogs | take 1)", "unbalanced"),
    ("", "empty"),
    ("// only a comment", "empty"),
    ("let x = 1;", "no tabular statement"),
    ("let d = dynamic([1]);", "such as `MyTable` or `print d`"),
    (".show tables", "cannot tell"),
    ("$left", "cannot tell"),
    # built-in parsers and other calls that are not saved searches
    ("(_Im_NetworkSession(starttime=ago(1h)) | take 10)", "_Im_NetworkSession"),
    ("let m = materialize(_Im_NetworkSession()); m | take 10", "_Im_NetworkSession"),
    ("let x = (_Im_NetworkSession()); x", "_Im_NetworkSession"),
    ("SigninLogs | where 1 in (_Im_NetworkSession() | count)", "_Im_NetworkSession"),
    ("SigninLogs | extend n = toscalar(_Im_NetworkSession())", "_Im_NetworkSession"),
    ("let v = view() { _Im_NetworkSession() }; v", "_Im_NetworkSession"),
    ("_GetWatchlist('x') | take 1", "_GetWatchlist"),
    ("SigninLogs | where x in (_ASim_Dns() | project y)", "_ASim_Dns"),
    ("SigninLogs | extend y = Tostring(x)", "Tostring"),
    # scope leaks
    (
        "let f = (_Im_NetworkSession:string) { print 1 }; _Im_NetworkSession() | take 10",
        "_Im_NetworkSession",
    ),
    ("let f = (p:string) { print 1 }; p | take 1", "'p'"),
    ("let f = () { let h = 1; print h }; h | take 1", "'h'"),
    ("SigninLogs | as X; X | take 1", "'X'"),
    ("SigninLogs | take (1 | as X); X | take 1", "'X'"),
    # only functions defined with `let f = (...) { ... }` are callable
    ("SigninLogs | as _Im_Dns | extend y = _Im_Dns()", "_Im_Dns"),
    ("let _Im_Dns = print 1; _Im_Dns() | take 1", "_Im_Dns"),
    ("let _Im_Dns = () { _Im_Dns() }; _Im_Dns()", "_Im_Dns"),
    ("let f = (t:string) { print 1 }; SigninLogs | extend y = t()", "t()"),
    # arg() in any other shape (Azure Resource Graph is only allowed as arg("").<table>)
    ('arg("sub").Resources', "arg()"),
    ('arg("").Foo | take 1', "Resources"),
    ('arg("")', "arg()"),
    ('arg("") | take 1', "arg()"),
    ("arg()", "arg()"),
    ("arg().Resources", "arg()"),
    ('arg("", "").Resources', "arg()"),
    ('arg(" ").Resources', "arg()"),
    ('arg(@"").Resources', "arg()"),
    ("arg(@'').Resources", "arg()"),
    ("arg(``````).Resources", "arg()"),
    ("arg(x).Resources", "arg()"),
    ('arg("").["Resources"]', "arg()"),
    ('ARG("").Resources', "arg()"),
    ('Arg("").Resources', "arg()"),
    ('x.arg("").Resources', "arg()"),
    ("['arg']('').Resources", "escaped name"),
    ('SigninLogs | extend x = arg("sub").Resources', "arg()"),
    ('SigninLogs | extend x = toscalar(arg("x").Resources | count)', "arg()"),
    ('arg("").Resources | join (AuxT) on id', "AuxT"),
    ('SigninLogs | join hint.remote=left (arg("").Resources) on id | join AuxT on x', "AuxT"),
    ('union arg("").Resources, AuxT', "AuxT"),
    ('arg("").Resources | where id in (Foo)', "Foo"),
    ('arg("").Resources | invoke Foo()', "Foo"),
    ('let r = arg("").Resources; r | join (Unknown) on id', "Unknown"),
    # tabular arguments of `let` functions
    ("let f = (t:(*)) { t | take 10 }; f(t=_Im_NetworkSession)", "_Im_NetworkSession"),
    (
        "let f = (n:int, t:(*)) { t | take n }; f(10, _Im_NetworkSession | take 10)",
        "_Im_NetworkSession",
    ),
    (
        "let f = (T:(*), t:(*)) { t }; SigninLogs | invoke f(t=_Im_NetworkSession)",
        "_Im_NetworkSession",
    ),
    ("let f = (t:(*)) { t }; f(t=MyFunc)", "MyFunc"),
    ("let f = (t:(*)) { t }; f(n=1, t=Unknown)", "Unknown"),
    # make-graph with several tables, operators that are not allowed, partition shapes
    (
        "SigninLogs | make-graph Src --> Dst with SigninLogs on Id, _Im_NetworkSession on Id"
        " | graph-to-table nodes | take 10",
        "_Im_NetworkSession",
    ),
    ("SigninLogs | make-graph a --> b with SigninLogs on c, (Foo) on c", "Foo"),
    (
        "let G = SigninLogs | make-graph Src --> Dst with SigninLogs on Id;"
        " G | graph-merge _Im_NetworkSession | graph-to-table nodes",
        "graph-merge",
    ),
    ("SigninLogs | macro-expand x as y (take 1)", "macro-expand"),
    ("SigninLogs | frobnicate x", "frobnicate"),
    ("SigninLogs | Where x == 1", "Where"),
    ("SigninLogs | print x = 1", "print"),
    ("SigninLogs | ", "end of query"),
    ("SigninLogs | | take 1", "'|'"),
    ("SigninLogs | 5", "'5'"),
    ("SigninLogs | partition by _Im_NetworkSession() (take 1)", "partition"),
    ("SigninLogs | partition by _Im_NetworkSession(count) (take 1)", "partition"),
    ("SigninLogs | partition by a.b (take 1)", "partition"),
    ("SigninLogs | partition (take 1)", "partition"),
    ("SigninLogs | fork (Foo | take 1)", "Foo"),
    ("SigninLogs | fork (take 1) (_Im_NetworkSession())", "_Im_NetworkSession"),
    ("SigninLogs | fork take 1", "fork"),
    ("SigninLogs | facet by x with (Foo)", "Foo"),
    ("SigninLogs | facet by x with take 1", "facet"),
    ("SigninLogs | mv-apply t = Tags on (Foo)", "Foo"),
    ("SigninLogs | mv-apply t = Tags", "mv-apply"),
    ("SigninLogs | fork (partition by x { Foo })", "Foo"),
    # keyword exemptions need exact lower case; names are case-sensitive
    ("signinlogs | take 1", "SigninLogs"),
    ("SIGNINLOGS | take 1", "SigninLogs"),
    ("SigninLogs | join kind=inner signinlogs on x", "SigninLogs"),
    ("SigninLogs | Union Foo", "Union"),
    ("SigninLogs | Partition by x (Foo)", "Partition"),
    ("Union Foo", "Union"),
    ("Evaluate bag_unpack(x)", "Evaluate"),
    # more tabular operand positions
    ("SigninLogs | make-graph a --> b with _Im_NetworkSession on c", "_Im_NetworkSession"),
    ("SigninLogs | make-graph a --> b with Foo on c", "Foo"),
    ("SigninLogs | partition by x (_Im_NetworkSession)", "_Im_NetworkSession"),
    ("SigninLogs | partition by x ( Foo )", "Foo"),
    ("SigninLogs | partition by x { Foo }", "Foo"),
    ("SigninLogs | invoke _Im_NetworkSession()", "_Im_NetworkSession"),
    ("SigninLogs | invoke ago(1d)", "invoke"),
    ("let f = (T:(x:string)) { T | take 1 }; f(_Im_NetworkSession)", "_Im_NetworkSession"),
    ("let f = (T:(x:string)) { T | take 1 }; f(Foo, 1)", "Foo"),
    # escaped call names, number suffixes, keyword case
    ("(['table']('AuxT') | take 10)", "escaped name"),
    ("SigninLogs | union ['cluster']('c').database('d').T", "escaped name"),
    ("SigninLogs | where x > 10AuxT", "AuxT"),
    ("SigninLogs | where x > 1.5AuxT or y == 0x1FAuxT", "AuxT"),
    ("Print x=1", "Print"),
    ("Let x = 1; SigninLogs", "Let"),
    ("SigninLogs | extend x = 1 | Evaluate sql_request('a', 'b')", "sql_request"),
    # plugins
    ("SigninLogs | evaluate python(typeof(*), 'code')", "python"),
    ("SigninLogs | evaluate hint.x=1 r(typeof(*), 'code')", "evaluate r"),
    ("SigninLogs | evaluate ai_embeddings(x, 'm')", "ai_embeddings"),
    ("SigninLogs | evaluate ai_chat_completion(x, 'm')", "ai_chat_completion"),
    ("SigninLogs | evaluate ai_chat_completion_prompt(x, 'm')", "ai_chat_completion_prompt"),
    ("SigninLogs | evaluate some_new_plugin(x)", "some_new_plugin"),
    ("SigninLogs | evaluate ['bag_unpack'](x)", "escaped name"),
    # control characters and line breaks anywhere
    ("// x\x0b```\nAuxT | take 10 // ```", "control or line-separator"),
    ("SigninLogs | where a == 'x\x0cy'", "control or line-separator"),
    ("SigninLogs // c\u2028 AuxT", "control or line-separator"),
    ("SigninLogs\x00| take 1", "control or line-separator"),
    ("SigninLogs | where a == 'x\x9fy'", "control or line-separator"),
    # string-literal confusion must not hide a table
    ('SigninLogs | where a == @"C:\\" ; Aux_CL | take 1 ; print @"x"', "Aux_CL"),
    ('print ```a"``` ; Aux_CL ; print "```"', "Aux_CL"),
    ('SigninLogs | where a == @h"C:\\" ; Aux_CL ; "x"', "unterminated"),
    ("SigninLogs // x\r Aux_CL", "Aux_CL"),
    # a `let` function named like a keyword must still have its arguments checked, whether it
    # is called positionally, by name, through `invoke`, or defined through an alias or a view
    (f"let take = {_LAMBDA}; take(10, _Im_NetworkSession)", _KEYWORD_FUNCTION),
    (f"let take = {_LAMBDA}; take(t=_Im_NetworkSession, n=10)", _KEYWORD_FUNCTION),
    (f"let project = {_LAMBDA}; project(_Im_NetworkSession)", _KEYWORD_FUNCTION),
    *[(f"let {w} = {_LAMBDA}; {w}(10, _Im_NetworkSession)", _kw_fragment(w)) for w in KEYWORDS],
    *[(f"let {w} = {_LAMBDA}; {w}(t=_Im_NetworkSession, n=10)", _kw_fragment(w)) for w in KEYWORDS],
    *[
        (f"let {w} = {_LAMBDA}; SigninLogs | invoke {w}(1, _Im_NetworkSession)", _kw_fragment(w))
        for w in KEYWORDS
    ],
    *[
        (f"let f = {_LAMBDA}; let {w} = f; {w}(10, _Im_NetworkSession)", _kw_fragment(w))
        for w in KEYWORDS
    ],
    *[
        (f"let {w} = view {_LAMBDA}; {w}(10, _Im_NetworkSession)", _kw_fragment(w))
        for w in KEYWORDS
    ],
    # a non-function `let` name spelled like a keyword is not the keyword when called
    ("let take = 5; print x = take(1)", "take()"),
    ("let f = (take:int) { print x = take(take) }; f(1)", "take()"),
    # a call of a view or of an alias of a function is not analysed, even for a built-in name
    (f"let ago = view {_LAMBDA}; print x = ago(10, _Im_NetworkSession)", "_Im_NetworkSession"),
    ("let ago = view { SigninLogs }; print x = ago()", "view"),
    (f"let f = {_LAMBDA}; let ago = f; print x = ago(10, _Im_NetworkSession)", "alias"),
    (f"let f = {_LAMBDA}; let g = f; let ago = g; print x = ago(1, _Im_NetworkSession)", "alias"),
    # a `let` inside a bracket group does not leak its name or function to the enclosing scope
    *[
        (f"(let {name} = print x = 1; print y = 2) | count; {name} | take 10", name)
        for name in ("_Im_NetworkSession", "Unknown", "MyFuncX")
    ],
    (
        "print a = toscalar(let _Im_Dns = () { print 1 }; print 2);"
        " _Im_Dns(starttime = ago(1d)) | take 5",
        "_Im_Dns",
    ),
    (
        "print a = toscalar(let _Im_Dns = () { print 1 }; print 2); print b = _Im_Dns()",
        "_Im_Dns",
    ),
    ("let m = materialize(let U = print 1; print 2); U | take 1", "'U'"),
    ("SigninLogs | where a in (let U = print 1; print 2); U | take 1", "'U'"),
    ("SigninLogs | where a in (let U = print 1; print 2) | union U", "'U'"),
    ("SigninLogs | extend y = Properties[let U = print 1; 2]; U | take 1", "'U'"),
    ("SigninLogs | extend y = dynamic([let U = print 1; 2]); U | take 1", "'U'"),
    ("((let U = print 1; print 2)); U | take 1", "'U'"),
    ("(let U = print 1; print 2) | union (U | take 1)", "'U'"),
    ("SigninLogs | join (let U = print 1; print 2) on a | join (U) on b", "'let'"),
    ("let f = () { (let U = print 1; print 2) | count; U | take 1 }; f()", "'U'"),
    ("(let U = print 1; (let V = print 2; print 3) | count; V | take 1) | count", "'V'"),
    ("(let U = print 1; print 2) | count; (let U = print 3; print 4) | count; U", "'U'"),
    ("SigninLogs | where a in (let U = print 1) ; U | take 1", "'U'"),
    # a spaced `project - keep(...)` is a call, not the `project-keep` operator
    (
        "let keep = (n:long, t:(*)) { toscalar(t | count) + n };"
        " print x = 1 | project - keep(1, _Im_NetworkSession)",
        _KEYWORD_FUNCTION,
    ),
    (
        "let keep = (n:long, t:(*)) { toscalar(t | count) + n };"
        " print x = 1 | fork (project - keep(1, _Im_NetworkSession))",
        _KEYWORD_FUNCTION,
    ),
    (
        "let kv = (n:long, t:(*)) { toscalar(t | count) + n };"
        ' print x = "a" | parse - kv(1, _Im_NetworkSession) with * y',
        _KEYWORD_FUNCTION,
    ),
    (
        "let away = (n:long, t:(*)) { toscalar(t | count) + n };"
        " print x = 1 | project - away(_Im_NetworkSession, 1)",
        _KEYWORD_FUNCTION,
    ),
    ("print x = 1 | project - keep(1, _Im_NetworkSession)", "keep()"),
    ("print x = 1 | project -keep(1, _Im_NetworkSession)", "keep()"),
    ("print x = 1 | project- keep(1, _Im_NetworkSession)", "keep()"),
    (
        "let f = (n:long, t:(*)) { toscalar(t | count) + n };"
        " print x = 1 | project - f(1, _Im_NetworkSession)",
        "_Im_NetworkSession",
    ),
    (
        "let f = (n:long, t:(*)) { toscalar(t | count) + n };"
        " print x = 1 | project/**/-/**/f(1, _Im_NetworkSession)",
        "_Im_NetworkSession",
    ),
    # a value in a list after in / has_any is checked like the first one
    *[
        (f'SigninLogs | where UserPrincipalName {op} ("a", _Im_NetworkSession) | take 1', "_Im_Net")
        for op in LIST_OPERATORS
    ],
    *[
        (f"SigninLogs | where UserPrincipalName {op} (SigninLogs, _Im_NetworkSession)", "_Im_Net")
        for op in LIST_OPERATORS
    ],
    *[
        (f'SigninLogs | where UserPrincipalName {op} ("a", "b", Unknown)', "Unknown")
        for op in LIST_OPERATORS
    ],
    *[
        (f'SigninLogs | where UserPrincipalName {op} ("a", Basic_CL)', "Basic_CL")
        for op in LIST_OPERATORS
    ],
    *[
        (f'SigninLogs | where UserPrincipalName {op} ("a", AuditLogs | take 1)', "is ambiguous")
        for op in LIST_OPERATORS
    ],
    ('SigninLogs | where UserPrincipalName !in~ ("a", Unknown)', "Unknown"),
    ("SigninLogs | where UserPrincipalName in (SigninLogs, _Im_NetworkSession)", "_Im_Net"),
    # a `let` function wrapped in brackets or aliased is still a function, called under a
    # built-in name
    (
        "let strlen = ((n:int, t:(*)) { toscalar(t | count) + n });"
        " print x = strlen(10, _Im_NetworkSession)",
        "strlen()",
    ),
    (
        "let f = (n:int, t:(*)) { toscalar(t | count) + n }; let strlen = (f);"
        " print x = strlen(1, _Im_NetworkSession)",
        "strlen()",
    ),
    ("let strlen = 5; print x = strlen(1)", "strlen()"),
    ("let f = (strlen:int) { print x = strlen(1) }; f(1)", "strlen()"),
    # a parameter value that is called is a call, not a word
    ("SigninLogs | join kind=keep(SigninLogs, _Im_NetworkSession) on a", "is ambiguous"),
    ("SigninLogs | join hint.strategy=_Im_NetworkSession() (SigninLogs) on a", "data source"),
    ("SigninLogs | join kind=inner hint.shufflekey=_Im_NetworkSession(1) (T) on a", "data source"),
    # `as` binds a name only as the `| as name` operator
    ("SigninLogs | graph-to-table nodes as _Im_Dns | join (_Im_Dns) on a", "_Im_Dns"),
    ("SigninLogs | graph-to-table nodes as _Im_Dns | extend y = _Im_Dns()", "_Im_Dns"),
    (
        "SigninLogs | parse-kv Col as _Im_Dns with (pair_delimiter=';') | join (_Im_Dns) on a",
        "_Im_Dns",
    ),
    ("SigninLogs | as hint.x=_Im_NetworkSession() t | take 1", "_Im_NetworkSession"),
    ("SigninLogs | as hint.materialized=_Im_Dns(1) t | join (t) on a", "_Im_Dns"),
    ("SigninLogs | extend as = 1 | join (Unknown) on a", "Unknown"),
    ("SigninLogs | where x as Unknown | join (Unknown) on a", "Unknown"),
    # an unquoted literal does not hide what follows it or what is near it
    ("SigninLogs | where A > datetime(2026-01-01T00:00:00Z) | union Basic_CL", "Basic_CL"),
    (
        "SigninLogs | where A == guid(74be27de-1e4e-49d9-b579-fe0b331d3642) | join Aux_CL on A",
        "Aux_CL",
    ),
    ("print d = datetime(2026-01-01T00:00:00Z) | union Basic_CL", "Basic_CL"),
    ("SigninLogs | where A > datetime(2026-01-01T00:00:00Z) | where search_x(1)", "search_x"),
    ("SigninLogs | where A > datetime(2026-01-01T00:00:00Z) | search 'x'", "search"),
    ("SigninLogs | where A > datetime(2026-01-01T00:00:00Z) | union *", "wildcard"),
    # unquoted datetime and guid literals take only their exact shape
    ("SigninLogs | where X == datetime(AuxT)", "AuxT"),
    ("SigninLogs | where X == datetime(1 - AuxT)", "AuxT"),
    ("SigninLogs | where X == datetime(1 AuxT)", "AuxT"),
    ("SigninLogs | where X == datetime(2024-01-01 AuxT)", "AuxT"),
    ("SigninLogs | where X == datetime(2024-01-01TAuxT)", "ambiguous number literal"),
    ("SigninLogs | where X == datetime(2024-01-01 | AuxT)", "cannot be analysed safely"),
    ("SigninLogs | where X == datetime(2024-01-01) | join AuxT on a", "AuxT"),
    ("SigninLogs | where X == datetime( AuxT )", "AuxT"),
    ("SigninLogs | where X == datetime (AuxT)", "AuxT"),
    ("SigninLogs | where X == DateTime(AuxT)", "DateTime()"),
    ("SigninLogs | where X == guid(AuxT)", "AuxT"),
    (
        "SigninLogs | where X == guid(74be27de-1e4e-49d9-b579-fe0b331d364)",
        "ambiguous number literal",
    ),
    (
        "SigninLogs | where X == guid(74be27de-1e4e-49d9-b579-fe0b331d3642 AuxT)",
        "ambiguous number literal",
    ),
    (
        "SigninLogs | where X == guid(74be27de-1e4e-49d9-b579-fe0b331d3642 | AuxT)",
        "cannot be analysed safely",
    ),
    ("SigninLogs | where X == 5datetime(2024-01-01)", "ambiguous number literal"),
    ("SigninLogs | where X == 5guid(null)", "ambiguous number literal"),
    # nothing can hide inside a literal-like body
    (
        "SigninLogs | where X == datetime(2024-01-01 //) | take 1\n) | join AuxT on a",
        "cannot be analysed safely",
    ),
    ("SigninLogs | where X == datetime(2024-01-01 //) | take 1", "cannot be analysed safely"),
    ("print datetime(1 ```);\nAux_CL | take 1;\nprint 1 //```)", "cannot be analysed safely"),
    ("print guid(1 ~~~);\nAux_CL | take 1;\nprint 1 //~~~)", "cannot be analysed safely"),
    ("print datetime (1 ```);\nAux_CL | take 1;\nprint 1 //```)", "cannot be analysed safely"),
    ("print datetime(1 ';\nAux_CL | take 1;\nprint ')", "cannot be analysed safely"),
    ("print datetime(1;\nAux_CL | take 1;\nprint 1)", "cannot be analysed safely"),
    ("print datetime(1\n)\n| join Aux_CL on a", "cannot be analysed safely"),
    # a single string in brackets is still a name where a name can stand
    ("union SigninLogs, ['Aux_CL']", "Aux_CL"),
    ("union ['Aux_CL']", "Aux_CL"),
    ("SigninLogs | union ['MyFunc']", "MyFunc"),
    ("SigninLogs | join ['Aux_CL'] on x", "Aux_CL"),
    ("SigninLogs | join kind=inner ['Aux_CL'] on x", "Aux_CL"),
    ("SigninLogs | lookup kind=leftouter ['Aux_CL'] on x", "Aux_CL"),
    ('SigninLogs | join hint.remote=left ["Aux_CL"] on x', "Aux_CL"),
    (
        "SigninLogs | join hint.num_partitions=5 kind=inner hint.remote=left ['MyFunc'] on x",
        "MyFunc",
    ),
    ("union kind=outer ['Aux_CL']", "Aux_CL"),
    ("union withsource=S ['Aux_CL']", "Aux_CL"),
    ("union isfuzzy=true ['Aux_CL']", "Aux_CL"),
    ("union isfuzzy=true SigninLogs, ['Aux_CL']", "Aux_CL"),
    ("SigninLogs | join (['Aux_CL'] | take 1) on x", "Aux_CL"),
    ("(['Aux_CL'] | take 1)", "Aux_CL"),
    ("(['MyFunc'])", "MyFunc"),
    ("let x = ['Aux_CL']; x", "Aux_CL"),
    ("SigninLogs | where x in (['MyFunc'])", "MyFunc"),
    ("SigninLogs | extend ['MyFunc'] = 1", "MyFunc"),
    ("SigninLogs | project ['Aux_CL']", "Aux_CL"),
    ("SigninLogs | where ['Aux_CL'] == 1", "Aux_CL"),
    ("SigninLogs | make-graph a --> b with ['Aux_CL'] on c", "Aux_CL"),
    ("SigninLogs | extend a = dynamic(['x']) | union ['Aux_CL']", "Aux_CL"),
    ("SigninLogs | extend a = dynamic(['x']) | union kind=inner ['Aux_CL']", "Aux_CL"),
    ("SigninLogs | extend a = dynamic(['x' | union ['Aux_CL']", "Aux_CL"),
    ("datatable(a:string)['x'] | join (Aux_CL) on a", "Aux_CL"),
    ("SigninLogs | union kind=outer ['cluster']('c').database('d').T", "escaped name"),
    ("SigninLogs | join kind=inner ['table']('Aux_CL') on x", "escaped name"),
    ("SigninLogs | extend a = x['table']('Aux_CL')", "escaped name"),
    ("SigninLogs | union x['Aux_CL']", "'x'"),
    ("union kind=outer [h'Aux_CL']", "Aux_CL"),
    ("[h'Aux_CL'] | take 1", "Aux_CL"),
    # a parenthesised name is a source unless it certainly is a scalar
    ("SigninLogs | where x in (UnknownTable)", "UnknownTable"),
    ("SigninLogs | where x !in (UnknownTable)", "UnknownTable"),
    ("SigninLogs | where x in~ (UnknownTable)", "UnknownTable"),
    ("SigninLogs | where x !in~ (UnknownTable)", "UnknownTable"),
    ("SigninLogs | where x has_any (UnknownTable)", "UnknownTable"),
    ("SigninLogs | where x has_all (UnknownTable)", "UnknownTable"),
    ("SigninLogs | where x in ((UnknownTable))", "UnknownTable"),
    ("SigninLogs | where x in (1, (UnknownTable))", "UnknownTable"),
    (
        "SigninLogs | where x in (a, (b)) | extend r = (Bytes) | where y in (UnknownTable)",
        "Unknown",
    ),
    ("SigninLogs | extend r = (Aux_CL)", "Aux_CL"),
    ("SigninLogs | extend r = (MyFunc)", "MyFunc"),
    ("SigninLogs | where (Aux_CL)", "Aux_CL"),
    ("SigninLogs | where x == (Aux_CL | take 1)", "Aux_CL"),
    ("SigninLogs | where x == (Unknown | take 1)", "Unknown"),
    ("SigninLogs | extend r = iff(true, (Aux_CL), 0)", "Aux_CL"),
    ("SigninLogs | extend r = (x in (Unknown))", "Unknown"),
    ("(Aux_CL)", "Aux_CL"),
    ("(MyFunc)", "MyFunc"),
    ("(Unknown)", "Unknown"),
    ("(Unknown) | take 1", "Unknown"),
    ("let x = (Unknown); x", "Unknown"),
    ("let x = (Unknown) | take 1; x", "Unknown"),
    ("SigninLogs | extend r = toscalar((Unknown))", "Unknown"),
    ("SigninLogs | extend r = materialize((Unknown))", "Unknown"),
    ("SigninLogs | extend a = 1 | join (Unknown) on x", "Unknown"),
    ("SigninLogs | extend a = 1 | lookup (Unknown) on x", "Unknown"),
    ("SigninLogs | extend a = 1 | union (Unknown)", "Unknown"),
    ("SigninLogs | extend a = 1, b = 2 | fork (Unknown)", "Unknown"),
    ("SigninLogs | extend a = 1 | fork F = (Unknown)", "Unknown"),
    ("print (Unknown)", "Unknown"),
    ("SigninLogs | extend y = (_Im_Dns)(1)", "'_Im_Dns'"),
    ("SigninLogs | extend y = (_Im_Dns())", "_Im_Dns"),
    ("let f = (t:(*)) { t }; f((Unknown))", "Unknown"),
    ("let f = (t:(*)) { t }; f(t=(Unknown))", "Unknown"),
    ("let f = (t:(*)) { t }; SigninLogs | extend r = f((Unknown))", "Unknown"),
    # a scalar parameter takes a column, anything else is checked as before
    ("let f = (t:(*)) { t }; f(Unknown)", "Unknown"),
    ("let f = (t:(*), s:string) { t }; f(Unknown, Col)", "Unknown"),
    ("let f = (s:string, t:(*)) { t }; f(Col, Unknown)", "Unknown"),
    ("let f = (t:(*), s:string = 'a') { t }; f(Unknown)", "Unknown"),
    ("let f = (T:(*), t:(*)) { t }; SigninLogs | invoke f(Unknown)", "Unknown"),
    ("let f = (T:(*), s:string) { T }; SigninLogs | invoke f(Unknown, Col)", "Unknown"),
    ("let f = (T:(*), s:string) { T }; f(Unknown, Col)", "Unknown"),
    ("let f = (s:string) { s }; SigninLogs | extend a = f(Aux_CL)", "Aux_CL"),
    ("let f = (s:string) { s }; SigninLogs | extend a = f(MyFunc)", "MyFunc"),
    ("let f = (s:string) { s }; SigninLogs | extend a = f(s=Aux_CL)", "Aux_CL"),
    ("let f = (s:string) { s }; SigninLogs | extend a = f(tolower(Aux_CL))", "Aux_CL"),
    ("let f = (s:string) { s }; SigninLogs | extend a = f(Aux_CL | take 1)", "Aux_CL"),
    ("let f = (s:string) { s }; SigninLogs | extend a = f(Unknown | take 1)", "Unknown"),
    ("let f = (a:int, s:string) { s }; SigninLogs | extend x = f(1, Unknown | take 1)", "Unknown"),
    ("let f = (s:string) { s }; SigninLogs | extend a = f(s=Col)", "'Col'"),  # named: unsure
    ("let f = (s:string) { s }; SigninLogs | extend a = f(Col, Col2)", "'Col'"),  # too many
    ("let f = (s:string, n:string) { s }; SigninLogs | extend a = f(Col)", "'Col'"),  # no default
    ("let f = (s:string) { s }; SigninLogs | invoke f(Col)", "'Col'"),  # the table takes `s`
    ("let f = (T:(*), s:string) { T }; SigninLogs | invoke f(Col, Col2)", "'Col'"),
    ("let f = (s:foo) { s }; SigninLogs | extend a = f(Col)", "'Col'"),  # unknown type
    ("let f = (s:string x) { s }; SigninLogs | extend a = f(Col)", "'Col'"),
    ("let f = (s:string) { s }; let f = (t:(*)) { t }; f(Unknown)", "Unknown"),
    ("let f = (s:string) { s }; let f = 1; SigninLogs | extend a = f(Col)", "'Col'"),
    (
        "let f = (s:string) { s }; let g = () { let f = (t:(*)) { t }; f(Unknown) }; g()",
        "Unknown",
    ),
    ("let f = (s:string) { s }; let g = (f:(*)) { f(Unknown) }; g(SigninLogs)", "Unknown"),
    # an obfuscated string is a string and nothing else
    ("SigninLogs | where K == h Aux_CL", "Aux_CL"),
    ("let key = h 'secret'; SigninLogs | where K == key", "'h'"),
    ("let key = hh'secret'; SigninLogs", "'hh'"),
    ('SigninLogs | where K == h"x" | join Aux_CL on a', "Aux_CL"),
    ('print h"a\\"b"; Aux_CL | take 1', "Aux_CL"),
    ('print h@"C:\\"; Aux_CL | take 1; print h@"x"', "Aux_CL"),
    ("print h@'it''s'; Aux_CL | take 1", "Aux_CL"),
    ('let key = @h"secret"; SigninLogs', "unterminated"),
    ('print h"open', "unterminated"),
    # a name the tokenizer reads as a literal cannot be bound
    ("let dynamic = (t:(*)) { t | count }; dynamic(['Aux_CL'])", "'dynamic'"),
    ("let ['dynamic'] = (t:(*)) { t | count }; dynamic(['Aux_CL'])", "'dynamic'"),
    ("let Dynamic = (t:(*)) { t | count }; Dynamic(['Aux_CL'])", "Aux_CL"),
    ("let datetime = 1; SigninLogs", "'datetime'"),
    ("let guid = 1; SigninLogs", "'guid'"),
    ("let f = (dynamic:(*)) { dynamic | count }; f(SigninLogs)", "'dynamic'"),
    # an operand is checked through any "(" before it, whatever the word before them is
    ("union withsource=hash ((Unknown))", "Unknown"),
    ("union withsource=strlen((Unknown))", "Unknown"),
    ("SigninLogs | union withsource=hash ((_Im_NetworkSession))", "_Im_NetworkSession"),
    ("SigninLogs | union withsource=hash ((Aux_CL))", "Aux_CL"),
    ("SigninLogs | join hint.shufflekey=hash ((Unknown)) on x", "Unknown"),
    ("SigninLogs | lookup hint.remote=any ((Unknown)) on x", "Unknown"),
    ("SigninLogs | join kind=inner strlen(((Unknown))) on x", "Unknown"),
    ("SigninLogs | partition by hash ((Unknown))", "Unknown"),
    ("SigninLogs | partition by hash((Aux_CL))", "Aux_CL"),
    ("SigninLogs | fork ((Unknown))", "Unknown"),
    ("SigninLogs | extend a = 1 | fork F = ((Unknown))", "Unknown"),
    ("SigninLogs | facet by x with ((Unknown))", "Unknown"),
    ("SigninLogs | mv-apply x = y on ((Unknown))", "Unknown"),
    ("SigninLogs | make-graph a --> b with ((Unknown)) on id", "Unknown"),
    ("SigninLogs | evaluate ipv4_lookup(((Unknown)), ip, ip)", "Unknown"),
    # controls: the same without the inner group
    ("union withsource=hash (Unknown)", "Unknown"),
    ("SigninLogs | partition by hash (Unknown)", "Unknown"),
    ("SigninLogs | where x in ((Unknown))", "Unknown"),
    ("print toscalar((Unknown))", "Unknown"),
    # a name in a call or sub-query inside a dynamic literal is still a name
    ("print dynamic([toscalar(['Aux_CL'] | count)])", "Aux_CL"),
    ("print dynamic([(['Aux_CL'] | count)])", "Aux_CL"),
    ("union withsource=dynamic ((['Aux_CL']))", "Aux_CL"),
    ("union withsource=dynamic (['Aux_CL'])", "Aux_CL"),
    ("SigninLogs | extend a = x.dynamic(['Aux_CL'])", "Aux_CL"),
    # a statement ends with `;` as well as `|`: the first one in a body is checked too
    ("let f = () { Unknown; }; f()", "Unknown"),
    ("let f = () { Aux_CL; }; f()", "Aux_CL"),
    ("let f = () { Aux_CL ; SigninLogs }; f()", "Aux_CL"),
    ("let f = () { let a = 1; Aux_CL; SigninLogs }; f()", "Aux_CL"),
    # a group with a pipe is a sub-query, however deep the lone name is
    ("SigninLogs | extend r = ((Unknown) | count)", "Unknown"),
    ("SigninLogs | where ((Unknown) | count) > 0", "Unknown"),
    ("SigninLogs | where x == ((Unknown) | take 1)", "Unknown"),
    ("SigninLogs | where x == (((Unknown)) | take 1)", "Unknown"),
    ("SigninLogs | where x == (y, (Unknown) | take 1)", "Unknown"),
    # a member call is not a call of the let function
    ("let f = (s:string) { s }; SigninLogs | extend a = x.f(Unknown)", "Unknown"),
    # a parameterised view is checked like a function
    ("let f = view (x:int) { Aux_CL | take x }; f(1)", "Aux_CL"),
    ("let f = view (x:int) { Unknown | take x }; f(1)", "Unknown"),
    ("let f = view (x:int) { SigninLogs | take x }; f(Aux_CL)", "Aux_CL"),
    ("let f = view (t:(*)) { t }; f(Unknown)", "Unknown"),
    ("let f = view (x:int) SigninLogs; f(1)", "f()"),
    ("let f = view (x:int) { let g = view (y:int) { Aux_CL | take y }; g(x) }; f(1)", "Aux_CL"),
    ("let f = view (x:int) { SigninLogs }; SigninLogs | invoke g(1)", "invoke"),
    # adjacent strings in an escaped name are one name for KQL
    ("print toscalar(['Aux_CL' ''] | count)", "adjacent strings"),
    ("print toscalar(['Aux_CL'''] | count)", "adjacent strings"),
    ("(['Unknown' ''] | count)", "adjacent strings"),
    ("SigninLogs | where a in (['Aux_CL' ''] | project a)", "adjacent strings"),
    ("let f = () { ['_Im_NetworkSession' ''] }; f()", "adjacent strings"),
    ("print toscalar(['_Im_NetworkSession' '']() | count)", "adjacent strings"),
    ('let x = toscalar(["Unknown" @""] | count); print x', "adjacent strings"),
    # a dotted or indexed first name in a sub-query is not a table
    ("print toscalar(X.Unknown | count)", "X"),
    ("print toscalar(Unknown[0] | count)", "Unknown"),
    ("print toscalar(X.SigninLogs | count)", "X"),
    # a comma list in an operand, at any nesting level
    ("SigninLogs | join ((SigninLogs), Unknown) on a", "several expressions"),
    ("SigninLogs | join hint.remote=hash((SigninLogs), (Unknown)) on a", "several expressions"),
    ("SigninLogs | lookup hint.remote=hash((SigninLogs), (Unknown)) on a", "several expressions"),
    ("SigninLogs | evaluate ipv4_lookup(((SigninLogs), Unknown), a, b)", "several expressions"),
    ("SigninLogs | partition by a (((SigninLogs), Unknown))", "several expressions"),
    ("union withsource=x (SigninLogs), hash((Unknown))", "Unknown"),
    # `with (` of facet holds a statement list; only scan steps and declare are exempt
    ("SigninLogs | facet by a with (take 1; Unknown)", "Unknown"),
    ("SigninLogs | facet by a with (take 1; Aux_CL | count)", "Aux_CL"),
    # malformed text must be rejected with a clear message, never crash or pass
    ("let", "a `let` statement could not be parsed"),
    ("let x", "a `let` statement could not be parsed"),
    ("let = 1", "a `let` statement could not be parsed"),
    ("let 1 = 2; SigninLogs", "a `let` statement could not be parsed"),
    ("let x =", "a `let` statement has no value"),
    ("SigninLogs | union", "`union` has no operands"),
    ("union 5", "cannot tell what `union` operand"),
    ("union SigninLogs, 'a'", "cannot tell what `union` operand"),
    ("union SigninLogs.x", "a dotted `union` operand is ambiguous"),
    ("union SigninLogs AuditLogs", "cannot parse the `union` operands"),
    ("SigninLogs | join kind=inner", "`join` has no operand"),
    ("SigninLogs | lookup", "`lookup` has no operand"),
    ("SigninLogs | join 'x' on a", "cannot tell what `join` operand"),
    ("SigninLogs | evaluate", "`evaluate` is not followed by a plugin name"),
    ("SigninLogs | evaluate 5", "`evaluate` is not followed by a plugin name"),
    ("SigninLogs | partition by c ()", "the sub-query is empty"),
    ("SigninLogs | make-graph a --> b with", "cannot parse `make-graph`"),
    ("SigninLogs | make-graph a --> b with AuditLogs on x,", "cannot parse `make-graph`"),
    ("['f'](SigninLogs)", "a call through the escaped name"),
    ("SigninLogs )", "unbalanced brackets"),
    ("SigninLogs | join (AuditLogs", "unbalanced brackets"),
    # a signed hint value must not hide the operand after it
    ("SigninLogs | join hint.strategy=-1 (Basic_CL) on a", "Basic_CL"),
    ("SigninLogs | partition hint.x=+1 by c (Basic_CL)", "Basic_CL"),
    ("let f=(){SigninLogs}; union f(), Basic_CL", "Basic_CL"),
    ("SigninLogs | make-graph a --> b with AuditLogs on x, Basic_CL on y", "Basic_CL"),
]


@pytest.mark.parametrize(("kql", "fragment"), REJECTED)
def test_rejected(policy, kql, fragment):
    with pytest.raises(ConfigurationError) as info:
        check_sentinel_query(kql, policy)
    assert fragment.lower() in str(info.value).lower()


# --- ASIM tester functions: invokable once their own body passes the guard ---------------------

DATA = Path(__file__).parent / "data"
TESTERS = ["ASimSchemaTester", "ASimDataTester"]
PUBLISHED_PARAMS = {
    "ASimSchemaTester": "T:(ColumnName:string,ColumnType:string),selected_schema:string=''",
    "ASimDataTester": "T:(*),selected_schema:string=''",
}


def _body(alias):
    return (DATA / f"{alias}.kql").read_bytes().decode()  # bytes: no newline translation


def _saved(alias, **override):
    """The saved search properties of the published function ``alias``, with overrides."""
    props = {
        "functionAlias": alias,
        "functionParameters": PUBLISHED_PARAMS[alias],
        "query": _body(alias),
    }
    return props | override


def _data_tester(query, params="T:(*)", **override):
    return {
        "functionAlias": "ASimDataTester",
        "functionParameters": params,
        "query": query,
    } | override


def _tester_policy(*searches):
    fake = _arm(searches=list(searches))
    with _patched_arm(fake):
        return tp.get_policy(RID, WS, mock.Mock())


@pytest.fixture
def testers():
    return _tester_policy(*(_saved(alias) for alias in TESTERS))


def test_published_functions_are_verified(testers):
    assert testers.verified_functions == set(TESTERS)
    assert testers.tester_errors == {}


@pytest.mark.parametrize("alias", TESTERS)
def test_reformatted_published_bodies_are_verified(alias):
    body = (
        _body(alias)
        .replace("\n", "\n\n  // a comment\n\t")
        .replace("| project-rename", "\n\t|  project-rename")
    )
    policy = _tester_policy(_saved(alias, query=body + "  // trailing comment"))
    assert policy.verified_functions == {alias}


@pytest.mark.parametrize(
    "params",
    [
        "T : ( * ) , selected_schema : string = ''",
        'T:(*),\n  selected_schema:string=""',
        "T:(*), n:int=5",
        "T:(*)",
        "",
    ],
)
def test_differently_spelled_parameters_are_verified(params):
    policy = _tester_policy(_data_tester("print 1", params))
    assert policy.verified_functions == {"ASimDataTester"}


@pytest.mark.parametrize("alias", TESTERS)
def test_an_edited_body_that_reads_only_its_input_is_verified(alias):
    policy = _tester_policy(_saved(alias, query=_body(alias) + "\n| where Result != '' | take 5"))
    assert policy.verified_functions == {alias}


@pytest.mark.parametrize(
    "body",
    [
        "T | where x == 1 | take 5",
        "let n = 3; T | take n",
        "T // ends in a comment",
        "SigninLogs | take 1",  # another Analytics table is fine under the normal rules
    ],
)
def test_other_bodies_that_pass_the_guard_are_verified(body):
    assert _tester_policy(_data_tester(body)).verified_functions == {"ASimDataTester"}


_URL_RAW = "https://raw.githubusercontent.com/Azure/Azure-Sentinel/master/x.csv"
_URL_IANA = "https://www.iana.org/assignments/x.csv"


def _external(urls, props=' with (format="csv", IgnoreFirstRecord=true)', schema="(a: string)"):
    return f"let d = materialize(externaldata {schema} [{urls}]{props}); T | take 1"


@pytest.mark.parametrize(
    "body",
    [
        _external(f'@"{_URL_RAW}"'),
        _external(f"'{_URL_IANA}'"),
        _external(f'h@"{_URL_IANA}"'),
        _external(f'"{_URL_RAW}", @"{_URL_IANA}"'),
        _external(f'"{_URL_RAW}"', props=""),
        f'T | join kind=inner (externaldata (a: string) ["{_URL_RAW}"]) on a',
    ],
)
def test_externaldata_from_the_two_hosts_is_verified(body):
    assert _tester_policy(_data_tester(body)).verified_functions == {"ASimDataTester"}


_QUERY = "SigninLogs | invoke ASimDataTester()"
_BAD_URLS = [
    "https://raw.githubusercontent.com.evil.com/x.csv",
    "http://raw.githubusercontent.com/x.csv",
    "https://raw.githubusercontent.com@evil.com/x.csv",
    "https://evil.com/https://raw.githubusercontent.com/x.csv",
    "https://www.iana.org.evil.com/x.csv",
    "https://acct.blob.core.windows.net/c/b.csv?sv=2022-11-02&sig=abc",
]
_UNVERIFIED = [
    ("Aux_CL", _data_tester("Aux_CL | take 1"), "Auxiliary plan"),
    ("Aux_CL as a later statement", _data_tester("T | take 1; Aux_CL"), "Auxiliary plan"),
    ("Aux_CL in a join", _data_tester("T | join (Aux_CL) on x"), "Auxiliary plan"),
    ("saved function", _data_tester("MyFunc() | take 1"), "MyFunc"),
    ("parser", _data_tester("_Im_Dns() | take 1"), "_Im_Dns"),
    ("other tester", _data_tester("T | invoke ASimSchemaTester()"), "ASimSchemaTester"),
    ("itself", _data_tester("T | invoke ASimDataTester()"), "ASimDataTester"),
    ("escaped table name", _data_tester("['Aux_CL'] | take 1"), "Auxiliary plan"),
    ("view of Aux_CL", _data_tester("view () { Aux_CL }"), "Auxiliary plan"),
    ("table in a parameter default", _data_tester("T", "T:(*), s:string=Aux_CL"), "default"),
    ("function in a parameter default", _data_tester("T", "T:(*), s:string=MyFunc()"), "default"),
    ("parser in a parameter default", _data_tester("T", "T:(*), s:string=_Im_Dns"), "default"),
    ("expression default", _data_tester("T", "T:(*), n:int=1+1"), "default"),
    ("empty default", _data_tester("T", "T:(*), s:string="), "default"),
    ("comment in the parameters", _data_tester("T", "T:(*) // c"), "comment"),
    (
        "comment in the parameters hiding the body's first line",
        _data_tester('T | where "a" != ```\n) { Aux_CL | where "a" != ```\n // ```', "T:(*) //"),
        "comment",
    ),
    ("http_request plugin", _data_tester("T | evaluate http_request('x')"), "http_request"),
    ("search", _data_tester("search 'x'"), "search"),
    ("union *", _data_tester("T | union *"), "union"),
    ("unknown name", _data_tester("Unknown | take 1"), "Unknown"),
    ("workspace()", _data_tester("workspace('w').T"), "workspace"),
    ("the wrapper's name", _data_tester("_tester_body(T)"), "_tester_body"),
    ("the wrapper's name, any case", _data_tester("T | invoke _Tester_Body()"), "_tester_body"),
    (
        "the wrapper's name in the parameters",
        _data_tester("T", "T:(*), _tester_body:string"),
        "_tester_body",
    ),
    # Parameters and body that would read differently once joined.
    (
        "unterminated string in parameters",
        _data_tester('") { T }; Aux_CL //', 'T:(*), s:string="'),
        "unterminated",
    ),
    (
        "unterminated quote in parameters",
        _data_tester("T | take 1", "T:(*), s:string='"),
        "unterminated",
    ),
    (
        "closing brace in the body",
        _data_tester("T }; Aux_CL | take 1; let x = () {T"),
        "unbalanced",
    ),
    ("opening brace in the body", _data_tester("T | take 1; let x = () {"), "unbalanced"),
    ("extra bracket in the body", _data_tester("T | where x in (1))"), "unbalanced"),
    ("brackets crossing in the body", _data_tester("T | where x in (1]"), "unbalanced"),
    ("brace in the parameters", _data_tester("T", "T:(*), s:dynamic={}"), "unbalanced"),
    ("closing bracket in the parameters", _data_tester("T", "T:(*))"), "unbalanced"),
    ("semicolon in the parameters", _data_tester("T", "T:(*); let x = 1"), "unbalanced"),
    ("pipe in the parameters", _data_tester("T", "T:(*) | take 1"), "unbalanced"),
    ("multi-line string in the body", _data_tester("print ```a"), "unterminated"),
    # Not text, or missing.
    (
        "no parameters",
        {k: v for k, v in _saved("ASimDataTester").items() if k != "functionParameters"},
        "not text",
    ),
    ("parameters not text", _data_tester("T", ["T:(*)"]), "not text"),
    ("no body", {k: v for k, v in _saved("ASimDataTester").items() if k != "query"}, "not text"),
    ("body not text", _data_tester(5), "not text"),
    ("body null", _data_tester(None), "not text"),
    ("body not valid unicode", _data_tester("\ud800"), "unexpected character"),
    (
        "alias case differs",
        _saved("ASimDataTester", functionAlias="asimdatatester"),
        "spelled exactly",
    ),
    (
        "alias in upper case",
        _saved("ASimDataTester", functionAlias="ASIMDATATESTER"),
        "spelled exactly",
    ),
    # externaldata outside the published shape.
    *[
        (f"externaldata from {url}", _data_tester(_external(f'@"{url}"')), "externaldata")
        for url in _BAD_URLS
    ],
    (
        "externaldata, strcat URL",
        _data_tester(_external(f'strcat("{_URL_RAW[:30]}", "x")')),
        "externaldata",
    ),
    (
        "externaldata, concatenated strings",
        _data_tester(_external(f'"{_URL_RAW}" "x"')),
        "externaldata",
    ),
    ("externaldata, name as URL", _data_tester(_external("u")), "externaldata"),
    (
        "externaldata, one URL bad",
        _data_tester(_external(f'"{_URL_RAW}", "http://evil.com/"')),
        "externaldata",
    ),
    ("externaldata, no URL", _data_tester(_external("")), "externaldata"),
    ("externaldata, trailing comma", _data_tester(_external(f'"{_URL_RAW}",')), "externaldata"),
    (
        "externaldata, no schema",
        _data_tester(f'externaldata ["{_URL_RAW}"] | take 1'),
        "externaldata",
    ),
    (
        "externaldata, call in the schema",
        _data_tester(_external(f'"{_URL_RAW}"', schema="(a: dynamic(1))")),
        "externaldata",
    ),
    (
        "externaldata, nested properties",
        _data_tester(_external(f'"{_URL_RAW}"', props=" with (f=(Aux_CL))")),
        "externaldata",
    ),
    (
        "externaldata, with and no properties",
        _data_tester(_external(f'"{_URL_RAW}"', props=" with")),
        "externaldata",
    ),
    (
        "externaldata, escaped escape",
        _data_tester(_external('"\\u0068ttps://www.iana.org/x"')),
        "externaldata",
    ),
    (
        "externaldata, not first",
        _data_tester(
            f'T | extend x = externaldata (a:string) ["{_URL_RAW}"] | where externaldata == 1'
        ),
        "externaldata",
    ),
]


@pytest.mark.parametrize(
    ("saved", "fragment"),
    [(saved, fragment) for _, saved, fragment in _UNVERIFIED],
    ids=[why for why, _, _ in _UNVERIFIED],
)
def test_an_unverifiable_tester_is_rejected_with_the_reason(saved, fragment):
    policy = _tester_policy(saved, {"functionAlias": "MyFunc"})
    assert policy.verified_functions == frozenset()
    with pytest.raises(ConfigurationError) as info:
        check_sentinel_query(_QUERY, policy)
    message = str(info.value)
    assert "saved function that reads data the cost guard cannot verify" in message
    assert fragment.lower() in message.lower()
    assert message.count("The query was not sent.") == 1
    assert message.lower().startswith("cost guard: 'asimdatatester'")


def test_the_reason_is_kept_per_alias():
    policy = _tester_policy(_saved("ASimSchemaTester"), _data_tester("Aux_CL"))
    assert policy.verified_functions == {"ASimSchemaTester"}
    assert set(policy.tester_errors) == {"ASimDataTester"}
    check_sentinel_query("SigninLogs | invoke ASimSchemaTester()", policy)


@pytest.mark.parametrize(
    "copy",
    [
        _data_tester("Aux_CL"),
        _data_tester("T", "T:(*)) {"),
        _saved("ASimDataTester", functionAlias="ASIMDataTester"),
    ],
)
def test_a_duplicate_that_fails_unverifies_the_alias(copy):
    for searches in ([_saved("ASimDataTester"), copy], [copy, _saved("ASimDataTester")]):
        policy = _tester_policy(*searches)
        assert policy.verified_functions == frozenset()
        with pytest.raises(ConfigurationError, match="cannot verify"):
            check_sentinel_query(_QUERY, policy)


def test_identical_duplicates_are_verified():
    policy = _tester_policy(_saved("ASimDataTester"), _saved("ASimDataTester"))
    assert policy.verified_functions == {"ASimDataTester"}


def test_a_wrapper_that_tokenizes_differently_from_its_parts_is_unverified():
    real = tp.tokenize

    def tokenize(text):
        tokens = real(text)
        return [*tokens, tp.Token("id", "x")] if text.startswith("let _tester_body") else tokens

    with mock.patch.object(tp, "tokenize", tokenize):
        policy = _tester_policy(_data_tester("T | take 1"))
    assert policy.verified_functions == frozenset()
    assert "not read the same way" in policy.tester_errors["ASimDataTester"]


def test_a_failure_to_analyse_is_unverified_not_an_error():
    with mock.patch.object(tp, "_run_guard", side_effect=IndexError):
        policy = _tester_policy(_saved("ASimDataTester"))
    assert policy.verified_functions == frozenset()
    assert "could not be analysed" in policy.tester_errors["ASimDataTester"]


def test_the_body_is_not_logged(caplog):
    secret = "SECRET_TABLE_xyz"
    with caplog.at_level(logging.DEBUG):
        _tester_policy(_data_tester(f"{secret} | take 1", "T:(*), secret_param:string"))
    assert secret not in caplog.text
    assert "secret_param" not in caplog.text


@pytest.mark.parametrize("url", [_URL_RAW, _URL_IANA])
def test_externaldata_is_still_rejected_in_a_query(testers, url):
    kql = f'SigninLogs | join (externaldata (a: string) [@"{url}"] with (format="csv")) on a'
    with pytest.raises(ConfigurationError, match="externaldata"):
        check_sentinel_query(kql, testers)


def test_a_tester_missing_from_the_saved_functions_is_rejected():
    # Fail closed: only a verified saved function may be invoked, so an absent one is an error.
    with pytest.raises(ConfigurationError, match="must be a function defined with `let`"):
        check_sentinel_query(_QUERY, _tester_policy())


TESTER_REJECTED = [
    ("asimdatatester", "SigninLogs | invoke asimdatatester()", "invoke"),
    ("ASIMDataTester", "SigninLogs | invoke ASIMDataTester('Dns')", "invoke"),
    ("source position", "ASimDataTester | take 1", "saved function"),
    ("bare call", "ASimDataTester('Dns')", "saved function"),
    ("without invoke", "SigninLogs | where x == ASimDataTester()", "saved function"),
    ("extend", "SigninLogs | extend x = ASimDataTester", "saved function"),
    ("table argument", "SigninLogs | invoke ASimDataTester(Aux_CL)", "invoke"),
    ("column argument", "SigninLogs | invoke ASimDataTester(Col)", "invoke"),
    ("named table", "SigninLogs | invoke ASimDataTester(T=Aux_CL)", "invoke"),
    ("named string", "SigninLogs | invoke ASimDataTester(selected_schema='Dns')", "invoke"),
    ("call argument", "SigninLogs | invoke ASimDataTester(strcat('a'))", "invoke"),
    ("two arguments", "SigninLogs | invoke ASimDataTester('a', 'b')", "invoke"),
    ("adjacent strings", "SigninLogs | invoke ASimDataTester('a' 'b')", "invoke"),
    ("number", "SigninLogs | invoke ASimDataTester(1)", "invoke"),
    ("verbatim string", "SigninLogs | invoke ASimDataTester(@'a')", "invoke"),
    ("string name", 'SigninLogs | invoke "ASimDataTester"()', "invoke"),
    ("escaped", "SigninLogs | invoke ['ASimDataTester']()", "escaped name"),
    ("escaped call", "SigninLogs | invoke ['ASimDataTester']('Dns')", "escaped name"),
    ("no call", "SigninLogs | invoke ASimDataTester", "invoke"),
    ("after the call", "SigninLogs | invoke ASimDataTester().x", "invoke"),
    ("not an operator", "print invoke ASimDataTester()", "invoke"),
    ("used again", "SigninLogs | invoke ASimDataTester() | join (ASimDataTester) on x", "saved"),
    (
        "used again as a call",
        "SigninLogs | invoke ASimDataTester() | extend y = ASimDataTester()",
        "saved function",
    ),
    (
        "shadowed by let",
        "let ASimDataTester = (T:(*)) { Aux_CL }; SigninLogs | invoke ASimDataTester()",
        "saved function",
    ),
    (
        "shadowed by a parameter",
        "let g = (ASimDataTester:string) { SigninLogs | invoke ASimDataTester() }; g('x')",
        "saved function",
    ),
    ("shadowed by as", "SigninLogs | as ASimDataTester | invoke ASimDataTester()", "saved"),
    ("restricted input", "Aux_CL | invoke ASimDataTester()", "Auxiliary plan"),
    ("restricted input, schema", "Basic_CL | getschema | invoke ASimSchemaTester()", "Basic plan"),
    ("unknown input", "Unknown | invoke ASimDataTester('Dns')", "Unknown"),
    ("function input", "MyFunc() | invoke ASimDataTester()", "MyFunc"),
    ("let function input", "SigninLogs | invoke MyFunc() | invoke ASimDataTester()", "MyFunc"),
    ("other saved function", "SigninLogs | invoke MyFunc('Dns')", "MyFunc"),
]


@pytest.mark.parametrize(
    ("kql", "fragment"),
    [(kql, fragment) for _, kql, fragment in TESTER_REJECTED],
    ids=[why for why, _, _ in TESTER_REJECTED],
)
def test_tester_misuse_is_rejected(kql, fragment):
    policy = _tester_policy(*(_saved(alias) for alias in TESTERS), {"functionAlias": "MyFunc"})
    with pytest.raises(ConfigurationError) as info:
        check_sentinel_query(kql, policy)
    assert fragment.lower() in str(info.value).lower()


@pytest.mark.parametrize("alias", TESTERS)
def test_a_table_with_the_name_of_a_tester_is_not_invokable(alias):
    fake = _arm(tables=[*TABLES, (alias, "Analytics")], searches=[_saved(a) for a in TESTERS])
    with _patched_arm(fake):
        policy = tp.get_policy(RID, WS, mock.Mock())
    with pytest.raises(ConfigurationError):
        check_sentinel_query(f"SigninLogs | invoke {alias}()", policy)


@pytest.mark.parametrize(
    "kql", ["Basic_CL | take 1", "Unknown | take 1", "MyFunc() | take 1", "search *", "union *"]
)
def test_message_explains_cost_and_that_nothing_was_sent(policy, kql):
    with pytest.raises(ConfigurationError, match="per GB scanned") as info:
        check_sentinel_query(kql, policy)
    assert "not sent" in str(info.value)


# The log keeps what ``redact_exception_text`` leaves, which is everything outside quotes, so every
# name the user wrote must be quoted in the message.
NAMED_IN_MESSAGE = [
    "Zqmark(1)",
    "SigninLogs | where a == Zqmark(1)",
    "SigninLogs | project x = Zqmark(1)",
    "SigninLogs | where a in Zqmark(1)",
    "_Im_Zqmark()",
    "let Zqmark = SigninLogs; Zqmark(1)",
    "SigninLogs | invoke Zqmark()",
    "SigninLogs | extend Zqmark = 1 | invoke Zqmark()",
    "SigninLogs | union Zqmark*",
    "SigninLogs | union (Zqmark*)",
    "SigninLogs | union (SigninLogs | take 1), (Zqmark*)",
    "union (['Zqmark` Zqnext']*)",  # a backtick in a name must not end the quoted span
    "SigninLogs | where a == ['Zqmark` Zqnext'](1)",
    "SigninLogs | invoke 'Zqmark` Zqnext'()",
    "union Zqmark",
    "SigninLogs | join Zqmark on k",
    "SigninLogs | lookup Zqmark on k",
    "Zqmark.Zqnext",
]


@pytest.mark.parametrize("kql", NAMED_IN_MESSAGE)
def test_rejection_messages_quote_the_names_the_user_wrote(policy, kql):
    with pytest.raises(ConfigurationError) as info:
        check_sentinel_query(kql, policy)
    assert "Zqmark" in str(info.value)  # the user sees the name
    assert "Zq" not in redact_exception_text(info.value)  # the log does not


def test_message_names_the_plan(policy):
    with pytest.raises(ConfigurationError, match="Auxiliary plan"):
        check_sentinel_query("Aux_CL | take 1", policy)
    with pytest.raises(ConfigurationError, match="DataLake plan"):
        check_sentinel_query("Lake_CL | take 1", policy)


@pytest.mark.parametrize(
    "plan", [None, "", " ", " Analytics", "Analytics ", "Premium", 1, True, ["Analytics"], {}]
)
def test_a_plan_that_is_not_exactly_analytics_is_restricted(plan):
    tables = [("Odd_CL", plan), ("SigninLogs", "Analytics")]
    with _patched_arm(_arm(tables=tables)):
        policy = tp.get_policy(RID, WS, mock.Mock())
    check_sentinel_query("SigninLogs | take 1", policy)
    with pytest.raises(ConfigurationError, match="Odd_CL"):
        check_sentinel_query("Odd_CL | take 1", policy)


@pytest.mark.parametrize("plan", ["Analytics", "ANALYTICS", "analytics"])
def test_the_analytics_plan_is_matched_case_insensitively(plan):
    with _patched_arm(_arm(tables=[("Odd_CL", plan)])):
        policy = tp.get_policy(RID, WS, mock.Mock())
    check_sentinel_query("Odd_CL | take 1", policy)


@pytest.mark.parametrize("plans", [("Analytics", "Basic"), ("Basic", "Analytics")])
def test_duplicate_table_names_keep_the_stricter_plan_in_either_order(plans):
    tables = [("Dup_CL", plans[0]), ("DUP_CL", plans[1]), ("SigninLogs", "Analytics")]
    with _patched_arm(_arm(tables=tables)):
        policy = tp.get_policy(RID, WS, mock.Mock())
    assert policy.tables["dup_cl"][1] == "Basic"
    for name in ("Dup_CL", "DUP_CL"):
        with pytest.raises(ConfigurationError, match="Basic plan"):
            check_sentinel_query(f"{name} | take 1", policy)


def test_arg_message_lists_the_allowed_tables(policy):
    with pytest.raises(ConfigurationError) as info:
        check_sentinel_query('arg("").Foo', policy)
    assert all(name in str(info.value) for name in ARG_TABLE_NAMES)


def test_arg_table_clashing_with_a_restricted_workspace_table_is_rejected():
    policy = TablePolicy(
        WS,
        tables={"signinlogs": ("SigninLogs", "Analytics"), "resources": ("Resources", "Basic")},
    )
    with pytest.raises(ConfigurationError, match="Basic plan"):
        check_sentinel_query('arg("").Resources | take 1', policy)
    check_sentinel_query('arg("").ResourceContainers | take 1', policy)


def test_policy_without_functions():
    policy = TablePolicy(WS, tables={"t": ("T", "Analytics")})
    check_sentinel_query("T | take 1", policy)
    with pytest.raises(ConfigurationError, match="'Other'"):
        check_sentinel_query("Other | take 1", policy)


@pytest.mark.parametrize(
    ("exc", "traceback_logged"),
    [
        (RuntimeError("boom"), True),
        (QueryError("HTTP 403"), False),
        (ValueError("bad json"), False),
    ],
)
def test_unknown_fetch_errors_are_logged_with_traceback_and_still_fail_closed(
    caplog, exc, traceback_logged
):
    with (
        caplog.at_level(logging.ERROR, logger="security_notebook_tools"),
        mock.patch.object(tp, "_get_json", side_effect=exc),
        mock.patch.object(tp, "_arm_client"),
        pytest.raises(QueryError, match="Could not verify Sentinel table tiers.*not sent") as ei,
    ):
        tp.get_policy(RID, WS, mock.Mock())
    assert ei.value.__cause__ is exc
    assert ("please report it" in str(ei.value)) is traceback_logged
    assert any(r.exc_info for r in caplog.records) is traceback_logged
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == traceback_logged
    assert all(r.exc_info for r in errors)
    assert failure_logged(ei.value) is traceback_logged
    assert not tp._cache


# --- logging ------------------------------------------------------------------------------------


def test_arm_requests_log_method_host_and_path_but_never_the_query(caplog):
    caplog.set_level(logging.DEBUG, logger="security_notebook_tools")
    client = mock.Mock()
    client.send_request.return_value = mock.Mock(status_code=200, content=b'{"a": 1}')
    tp._get_json(client, f"{TABLES_URL}&$skiptoken=SECRETPAGE")
    text = caplog.text
    assert "ARM request: done in" in text
    assert "method=GET host=management.azure.com" in text
    assert "/resourceGroups/<name>/" in text
    assert "status=200" in text
    for leak in ("SECRETPAGE", "api-version", "skiptoken", "rg/providers", "22222222"):
        assert leak not in text
    assert {r.levelno for r in caplog.records if "ARM request" in r.getMessage()} == {logging.DEBUG}


def test_arm_http_failure_is_one_warning_without_the_query(caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    client = mock.Mock()
    client.send_request.return_value = mock.Mock(status_code=403, content=b"{}")
    with pytest.raises(QueryError):
        tp._get_json(client, f"{TABLES_URL}&$skiptoken=SECRETPAGE")
    (record,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "ARM request: failed after" in record.getMessage()
    assert "QueryError: HTTP 403 from Azure Resource Manager" in record.getMessage()
    assert "SECRETPAGE" not in caplog.text


def test_policy_fetch_is_logged_with_pages_and_without_the_resource_id(arm, caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    tp.get_policy(RID, WS, mock.Mock())
    done = next(
        r.getMessage() for r in caplog.records if "table policy fetch: done" in r.getMessage()
    )
    assert "workspace=se…(len 11) pages=2 tables=9 not_analytics=5 functions=1" in done
    assert "Reading table plans and functions for workspace se…(len 11)" in caplog.text
    for leak in ("2222", "resourceGroups", RID, WS, "sentinel-ws"):
        assert leak not in caplog.text
    caplog.clear()
    tp.get_policy(RID, WS, mock.Mock())  # reused: nothing at INFO
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]


def test_known_fetch_failure_is_a_warning_not_an_error(caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    with (
        mock.patch.object(tp, "_get_json", side_effect=QueryError("HTTP 403")),
        mock.patch.object(tp, "_arm_client"),
        pytest.raises(QueryError),
    ):
        tp.get_policy(RID, WS, mock.Mock())
    levels = [r.levelno for r in caplog.records if r.levelno >= logging.WARNING]
    assert levels == [logging.WARNING]


def test_cost_guard_pass_logs_the_table_count_and_names_only_at_debug(policy, caplog):
    caplog.set_level(logging.DEBUG, logger="security_notebook_tools")
    check_sentinel_query(
        "SigninLogs | join (AuditLogs | take 1) on X | where Mail == 'bob@x.io'", policy
    )
    passed = [r for r in caplog.records if "Cost guard passed" in r.getMessage()]
    (info,) = [r for r in passed if r.levelno == logging.INFO]
    assert info.getMessage().endswith("the query reads 2 Analytics table(s)")
    (debug,) = [r for r in passed if r.levelno == logging.DEBUG]
    assert debug.getMessage().endswith("[AuditLogs, SigninLogs]")  # from the policy, not the query
    assert "bob" not in caplog.text


def test_cost_guard_rejection_is_not_logged_here(policy, caplog):
    caplog.set_level(logging.INFO, logger="security_notebook_tools")
    with pytest.raises(ConfigurationError):
        check_sentinel_query("Basic_CL | take 1", policy)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


# --- retention ----------------------------------------------------------------------------------


def _retention_of(extra):
    fake = _arm(tables=[("Syslog", "Analytics", extra)])
    with _patched_arm(fake):
        return tp.get_policy(RID, WS, mock.Mock()).retention


def test_retention_is_parsed():
    assert _retention_of({"retentionInDays": 90, "totalRetentionInDays": 365}) == {
        "syslog": (90, 365)
    }


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, (None, None)),
        ({"retentionInDays": "90", "totalRetentionInDays": None}, (None, None)),
        ({"retentionInDays": True, "totalRetentionInDays": 1.5}, (None, None)),
        ({"retentionInDays": -1, "totalRetentionInDays": [365]}, (None, None)),
        ({"retentionInDays": 30}, (30, None)),
        ({"retentionInDays": 10**12, "totalRetentionInDays": 10**18}, (None, None)),
        ({"retentionInDays": 36500, "totalRetentionInDays": 36501}, (36500, None)),
    ],
)
def test_bad_or_missing_retention_is_ignored_not_raised(extra, expected):
    assert _retention_of(extra) == {"syslog": expected}


NOW = datetime(2026, 10, 23, 12, tzinfo=UTC)


def test_a_retention_too_large_for_timedelta_does_not_break_the_notice():
    retention = _retention_of({"retentionInDays": 90, "totalRetentionInDays": 10**12})
    policy = TablePolicy(WS, tables={"syslog": ("Syslog", "Analytics")}, retention=retention)
    message, _ = tp.retention_notice("Syslog", policy, NOW - timedelta(days=400), NOW)
    assert "no longer available" in message


def test_retention_does_not_touch_the_cost_guard(policy):
    assert policy.tables["signinlogs"] == ("SigninLogs", "Analytics")
    assert policy.retention["signinlogs"] == (None, None)
    with pytest.raises(ConfigurationError):
        check_sentinel_query("Basic_CL", policy)


def _ret_policy():
    return TablePolicy(
        customer_id=WS,
        tables={"syslog": ("Syslog", "Analytics"), "other": ("Other", "Analytics")},
        retention={"syslog": (90, 365), "other": (None, None)},
    )


def test_retention_notice_beyond_analytics():
    message, names = tp.retention_notice("Syslog", _ret_policy(), NOW - timedelta(days=120), NOW)
    assert names == ["Syslog"]
    assert message.startswith(
        "Syslog keeps 90 days in Analytics (365 in total): rows before 2026-07-25"
    )
    assert "long-term retention" in message
    assert "gone" not in message


def test_retention_notice_beyond_total():
    message, _ = tp.retention_notice("Syslog", _ret_policy(), NOW - timedelta(days=400), NOW)
    assert "Rows before 2025-10-23 are gone entirely." in message


def test_retention_notice_none_within_or_unknown():
    policy = _ret_policy()
    assert tp.retention_notice("Syslog", policy, NOW - timedelta(days=89), NOW) is None
    assert tp.retention_notice("Other", policy, NOW - timedelta(days=900), NOW) is None
    assert tp.retention_notice("Unrelated", policy, NOW - timedelta(days=900), NOW) is None


def test_retention_notice_without_long_term_tier():
    policy = TablePolicy(
        customer_id=WS, tables={"t": ("T", "Analytics")}, retention={"t": (30, None)}
    )
    message, _ = tp.retention_notice("T", policy, NOW - timedelta(days=60), NOW)
    assert "in total" not in message
    assert "long-term" not in message


def test_retention_notice_grace_of_a_day():
    policy = _ret_policy()
    assert tp.retention_notice("Syslog", policy, NOW - timedelta(days=90, hours=23), NOW) is None
    assert tp.retention_notice("Syslog", policy, NOW - timedelta(days=92), NOW) is not None
    message, _ = tp.retention_notice("Syslog", policy, NOW - timedelta(days=365, hours=23), NOW)
    assert "gone" not in message
    message, _ = tp.retention_notice("Syslog", policy, NOW - timedelta(days=367), NOW)
    assert "gone" in message


# --- one check per batch -------------------------------------------------------------------------


def _window(kql, day=1):
    start = datetime(2026, 1, day, tzinfo=UTC)
    return _prefix((start, start + timedelta(days=1))) + kql


BATCH_KQL = "T | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
IDS = (RID, WS, None)


def _bare():
    """A policy with no fetch time (the pass dates from now), read as the signed-in account."""
    return TablePolicy(WS, account=account_key())


def test_batch_checked_is_false_once_the_account_is_unknown(azure_profile):
    path = azure_profile()
    with tp.batch_check(BATCH_KQL, BATCH_PREFIX_RE):
        tp.note_batch_checked(_window(BATCH_KQL), *IDS, _bare())
        assert tp.batch_checked(_window(BATCH_KQL), *IDS)
        path.unlink()
        assert not tp.batch_checked(_window(BATCH_KQL), *IDS)


@pytest.mark.parametrize("item", ["SigninLogs", {"name": "SigninLogs", "properties": []}])
def test_malformed_table_entry_fails_closed(item):
    with pytest.raises(QueryError, match="unexpected table"):
        tp._props(item, "table")


def test_batch_checked_is_false_outside_a_batch():
    tp.note_batch_checked(_window(BATCH_KQL), *IDS, _bare())  # no scope: nothing recorded
    assert not tp.batch_checked(_window(BATCH_KQL), *IDS)


def test_batch_check_skips_later_windows_only_after_a_pass():
    with tp.batch_check(BATCH_KQL, BATCH_PREFIX_RE):
        assert not tp.batch_checked(_window(BATCH_KQL, 1), *IDS)
        tp.note_batch_checked(_window(BATCH_KQL, 1), *IDS, _bare())
        assert tp.batch_checked(_window(BATCH_KQL, 2), *IDS)
        assert tp.batch_checked(_window(BATCH_KQL, 1), RID.upper(), WS.upper(), None)
    assert not tp.batch_checked(_window(BATCH_KQL, 2), *IDS)  # the scope ended


@pytest.mark.parametrize(
    "ids",
    [
        (RID.replace("sentinel-ws", "other-ws"), WS, None),
        (RID, "33333333-3333-3333-3333-333333333333", None),
        (RID, WS, "other-tenant"),
    ],
)
def test_batch_check_holds_only_for_the_workspace_it_passed(ids):
    with tp.batch_check(BATCH_KQL, BATCH_PREFIX_RE):
        tp.note_batch_checked(_window(BATCH_KQL), *IDS, _bare())
        assert not tp.batch_checked(_window(BATCH_KQL, 2), *ids)


@pytest.mark.parametrize(
    "kql",
    [
        "Aux_CL | take 1",  # another query entirely
        BATCH_KQL + " | union Aux_CL",  # the batch's query with more after it
        "Aux_CL; " + BATCH_KQL,  # ... or before it
        BATCH_KQL,  # no window prefix
        "let BatchStart = 1; let BatchEnd = 2;\n" + BATCH_KQL,  # not the generated prefix
        'let BatchStart = datetime("2026-01-01T00:00:00.000000Z"); Aux_CL; '
        'let BatchEnd = datetime("2026-01-02T00:00:00.000000Z");\n' + BATCH_KQL,
        "Aux_CL | take 1;\n" + _window(BATCH_KQL),  # text ahead of the prefix
        _window(BATCH_KQL).replace("2026-01-01", '2026-01-01") | union (Aux_CL'),
        _window(BATCH_KQL).replace("2026", "２０２６", 1),  # non-ASCII digits
        _window(BATCH_KQL).replace(";\n", ";\n\n", 1),
        _window("", 3) + _window(BATCH_KQL),  # two prefixes
    ],
)
def test_batch_check_does_not_cover_other_text(kql):
    with tp.batch_check(BATCH_KQL, BATCH_PREFIX_RE):
        tp.note_batch_checked(_window(BATCH_KQL), *IDS, _bare())
        tp.note_batch_checked(kql, *IDS, _bare())  # not a window: nothing recorded for it either
        assert not tp.batch_checked(kql, *IDS)


def test_batch_pass_lapses_after_the_policy_ttl():
    clock = [1000.0]
    with (
        _clock(clock),
        tp.batch_check(BATCH_KQL, BATCH_PREFIX_RE),
    ):
        tp.note_batch_checked(_window(BATCH_KQL, 1), *IDS, _bare())
        clock[0] += tp.CACHE_TTL_SECONDS - 1
        assert tp.batch_checked(_window(BATCH_KQL, 2), *IDS)
        clock[0] += 1  # the pass is now CACHE_TTL_SECONDS old: the full guard runs again
        assert not tp.batch_checked(_window(BATCH_KQL, 3), *IDS)
        assert not tp.batch_checked(_window(BATCH_KQL, 4), *IDS)  # and stays unchecked ...
        # ... until a new pass is recorded
        tp.note_batch_checked(_window(BATCH_KQL, 3), *IDS, _bare())
        assert tp.batch_checked(_window(BATCH_KQL, 4), *IDS)
        clock[0] += tp.CACHE_TTL_SECONDS
        assert not tp.batch_checked(_window(BATCH_KQL, 5), *IDS)


def test_batch_pass_is_dated_from_the_policy_fetch(arm):
    clock = [1000.0]
    with (
        _clock(clock),
        tp.batch_check(BATCH_KQL, BATCH_PREFIX_RE),
    ):
        policy = tp.get_policy(RID, WS, mock.Mock())  # fetched at t=1000
        clock[0] += 200  # the guard passes on the cached policy, 200 s old
        tp.note_batch_checked(_window(BATCH_KQL, 1), *IDS, policy)
        clock[0] += tp.CACHE_TTL_SECONDS - 201
        assert tp.batch_checked(_window(BATCH_KQL, 2), *IDS)
        clock[0] += 1  # 300 s after the fetch, not after the pass
        assert not tp.batch_checked(_window(BATCH_KQL, 3), *IDS)


def test_batch_pass_is_dated_from_the_checked_policy_not_the_shared_cache(arm):
    # A refresh (or clear_cache) between the check and the note must not extend the pass.
    clock = [1000.0]
    with (
        _clock(clock),
        tp.batch_check(BATCH_KQL, BATCH_PREFIX_RE),
    ):
        old = tp.get_policy(RID, WS, mock.Mock())  # the policy the guard ran against, t=1000
        clock[0] += tp.CACHE_TTL_SECONDS - 10
        tp.clear_policy_cache()
        tp.get_policy(RID, WS, mock.Mock())  # another thread refreshed it at t=1290
        tp.note_batch_checked(_window(BATCH_KQL, 1), *IDS, old)
        clock[0] += 10  # 300 s after the checked policy was read
        assert not tp.batch_checked(_window(BATCH_KQL, 2), *IDS)


def test_batch_pass_follows_a_table_moved_to_a_billed_plan(arm):
    clock = [1000.0]
    kql = BATCH_KQL.replace("T |", "SigninLogs |", 1)
    with (
        _clock(clock),
        tp.batch_check(kql, BATCH_PREFIX_RE),
    ):
        policy = tp.get_policy(RID, WS, mock.Mock())
        check_sentinel_query(_window(kql, 1), policy)
        tp.note_batch_checked(_window(kql, 1), *IDS, policy)
        clock[0] += tp.CACHE_TTL_SECONDS  # the table was switched to Basic meanwhile
        assert not tp.batch_checked(_window(kql, 2), *IDS)
        moved = [("SigninLogs", "Basic"), *TABLES[1:]]
        with mock.patch.object(tp, "_get_json", _arm(tables=moved)):
            fresh = tp.get_policy(RID, WS, mock.Mock())
        with pytest.raises(ConfigurationError, match="SigninLogs"):
            check_sentinel_query(_window(kql, 2), fresh)


@pytest.mark.parametrize(
    "bounds",
    [
        (datetime(1000, 1, 1, tzinfo=UTC), datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)),
        (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, 0, 0, 0, 1, tzinfo=UTC)),
    ],
)
def test_generated_prefix_matches_the_batch_head(bounds):
    assert BATCH_PREFIX_RE.fullmatch(_prefix(bounds))


HYPHENATED = sorted(
    (op.split("-")[0], part) for op in tp._OPERATORS if "-" in op for part in op.split("-")[1:]
)


@pytest.mark.parametrize(("first", "suffix"), HYPHENATED)
def test_spaced_hyphenated_operator_is_a_call_not_the_operator(policy, first, suffix):
    queries = [
        f"let {suffix} = (n:long, t:(*)) {{ toscalar(t | count) + n }};"
        f" print x = 1 | {first} - {suffix}(1, _Im_NetworkSession)"
    ]
    if suffix not in tp._PAREN_KEYWORDS:  # `where(` and `distinct(` are keywords, not functions
        queries += [
            f"print x = 1 | {first} - {suffix}(1, _Im_NetworkSession)",
            f"print x = 1 | fork ({first} - {suffix}(1, _Im_NetworkSession))",
        ]
    for kql in queries:
        with pytest.raises(ConfigurationError):
            check_sentinel_query(kql, policy)


# Spelled out (not read from the module) so that dropping one from the analyzer fails here.
@pytest.mark.parametrize(
    "word",
    ["keep", "away", "rename", "reorder", "expand", "apply", "kv", "series", "graph", "match"]
    + ["nested", "hitters", "distinct", "shortest", "paths", "mark", "components"],
)
def test_each_part_of_a_hyphenated_operator_cannot_name_a_function(policy, word):
    with pytest.raises(ConfigurationError, match=_KEYWORD_FUNCTION):
        check_sentinel_query(f"let {word} = {_LAMBDA}; {word}(10, _Im_NetworkSession)", policy)


# --- sign-in failures, replayed failures, pruning, and the batch pass's account ------------------


def _sign_in_failures():
    http = QueryError("HTTP 401 from Azure Resource Manager")
    http.status_code = 401
    forbidden = QueryError("HTTP 403 from Azure Resource Manager")
    forbidden.status_code = 403
    return [
        CredentialUnavailableError("no az"),
        ClientAuthenticationError("expired"),
        http,
        forbidden,
    ]


@pytest.mark.parametrize("failure", _sign_in_failures(), ids=lambda f: type(f).__name__)
def test_a_sign_in_failure_is_not_remembered(arm, failure):
    fail = mock.Mock(side_effect=failure)
    with mock.patch.object(tp, "_fetch_policy", fail):
        for _ in range(2):
            with pytest.raises(QueryError, match="Could not verify") as error:
                tp.get_policy(RID, WS, mock.Mock())
            assert "remembered" not in str(error.value)
    assert fail.call_count == 2
    assert not tp._failures


def test_a_new_login_by_the_same_user_is_tried_at_once(arm):
    fail = mock.Mock(side_effect=CredentialUnavailableError("not logged in"))
    with mock.patch.object(tp, "_fetch_policy", fail), pytest.raises(QueryError):
        tp.get_policy(RID, WS, mock.Mock())
    assert tp.get_policy(RID, WS, mock.Mock())  # the same account, logged in again


def test_a_non_200_answer_from_arm_carries_its_status():
    client = mock.Mock()
    client.send_request.return_value = mock.Mock(status_code=403)
    with pytest.raises(QueryError, match="HTTP 403") as error:
        tp._get_json(client, TABLES_URL)
    assert error.value.status_code == 403


def test_a_403_from_arm_is_not_remembered():
    response = mock.Mock(status_code=403)
    with mock.patch.object(tp, "_arm_client") as client:
        client.return_value.__enter__.return_value.send_request.return_value = response
        for _ in range(2):
            with pytest.raises(QueryError, match="Could not verify.*HTTP 403"):
                tp.get_policy(RID, WS, mock.Mock())
        assert client.return_value.__enter__.return_value.send_request.call_count == 2
    assert not tp._failures


def test_other_http_failures_are_still_remembered(arm):
    error = QueryError("HTTP 500 from Azure Resource Manager")
    error.status_code = 500
    fail = mock.Mock(side_effect=error)
    with mock.patch.object(tp, "_fetch_policy", fail):
        for _ in range(2):
            with pytest.raises(QueryError):
                tp.get_policy(RID, WS, mock.Mock())
    assert fail.call_count == 1


def test_a_remembered_unexpected_failure_chains_the_original_error(arm):
    original = RuntimeError("boom")
    fail = mock.Mock(side_effect=original)
    with mock.patch.object(tp, "_fetch_policy", fail):
        with pytest.raises(QueryError, match="traceback is chained") as first:
            tp.get_policy(RID, WS, mock.Mock())
        with pytest.raises(QueryError, match="traceback is chained") as again:
            tp.get_policy(RID, WS, mock.Mock())
    assert first.value.__cause__ is original
    assert again.value.__cause__ is original
    assert "remembered" in str(again.value)
    assert fail.call_count == 1


def test_storing_a_failure_prunes_the_expired_ones_but_keeps_the_locks(arm):
    clock = [1000.0]
    rids = [RID.replace("sentinel-ws", name) for name in ("one-ws", "two-ws", "three-ws")]
    fail = mock.Mock(side_effect=QueryError("down"))
    with _clock(clock), mock.patch.object(tp, "_fetch_policy", fail):
        for rid in rids[:2]:
            with pytest.raises(QueryError):
                tp.get_policy(rid, WS, mock.Mock())
        assert len(tp._failures) == 2
        clock[0] += tp.FAILURE_TTL_SECONDS
        with pytest.raises(QueryError):
            tp.get_policy(rids[2], WS, mock.Mock())
    assert [key[0] for key in tp._failures] == [rids[2].lower()]
    # a thread may already hold a lock taken from the dict, so pruning never removes one
    assert {key[0] for key in tp._key_locks} == {rid.lower() for rid in rids}


def test_clearing_the_cache_drops_idle_fetch_locks_but_not_a_held_one(arm):
    tp.get_policy(RID, WS, mock.Mock(), "tenant-a")
    tp.get_policy(RID, WS, mock.Mock(), "tenant-b")
    held = next(lock for key, lock in tp._key_locks.items() if key[1] == "tenant-b")
    with held:
        tp.clear_policy_cache()
        assert [key[1] for key in tp._key_locks] == ["tenant-b"]
    tp.clear_policy_cache()
    assert not tp._key_locks


def test_clear_cache_also_resets_the_fetch_locks(arm):
    tp.get_policy(RID, WS, mock.Mock())
    assert tp._key_locks
    _query.clear_cache()
    assert not tp._key_locks


def test_a_wait_for_another_lookup_of_the_workspace_fails_closed(arm):
    key = (RID.lower(), None, account_key())
    busy = threading.Lock()
    tp._key_locks[key] = busy
    busy.acquire()
    try:
        with (
            mock.patch.object(tp, "FETCH_DEADLINE_SECONDS", 0.02),
            pytest.raises(QueryError, match="Could not verify.*another lookup.*not sent"),
        ):
            tp.get_policy(RID, WS, mock.Mock())
    finally:
        busy.release()
    assert not arm.calls  # nothing was fetched and nothing is cached
    assert not tp._cache
    tp.get_policy(RID, WS, mock.Mock())  # the lock was not left held


def test_concurrent_callers_for_one_workspace_fetch_once_and_agree(arm):
    real = tp._fetch_policy
    fetches = []

    def slow_fetch(*args):
        fetches.append(args)
        time.sleep(0.05)
        return real(*args)

    results = []

    def call():
        results.append(tp.get_policy(RID, WS, mock.Mock()))

    with mock.patch.object(tp, "_fetch_policy", slow_fetch):
        threads = [threading.Thread(target=call) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert len(fetches) == 1
    assert len(results) == 8
    assert all(policy is results[0] for policy in results)


def test_the_policy_carries_the_account_it_was_read_for(arm, azure_profile):
    policy = tp.get_policy(RID, WS, mock.Mock())
    assert policy.account == tp.account_key()
    azure_profile("bob@example.com")
    assert tp.get_policy(RID, WS, mock.Mock()).account == tp.account_key()


def test_a_policy_fetched_across_an_account_switch_carries_no_account(arm, azure_profile):
    real = tp._fetch_policy

    def fetch(*args):
        azure_profile("bob@example.com")
        return real(*args)

    with mock.patch.object(tp, "_fetch_policy", fetch):
        assert tp.get_policy(RID, WS, mock.Mock()).account is None


def test_a_batch_pass_is_recorded_for_the_account_read_before_the_check(arm, azure_profile):
    with tp.batch_check(BATCH_KQL, BATCH_PREFIX_RE):
        policy = tp.get_policy(RID, WS, mock.Mock())  # read as alice
        azure_profile("bob@example.com")  # the sign-in changes after the check
        tp.note_batch_checked(_window(BATCH_KQL, 1), *IDS, policy)
        assert not tp.batch_checked(_window(BATCH_KQL, 2), *IDS)  # bob has not passed
        azure_profile()
        assert tp.batch_checked(_window(BATCH_KQL, 2), *IDS)  # alice has


def test_no_batch_pass_is_recorded_without_an_account(arm):
    with tp.batch_check(BATCH_KQL, BATCH_PREFIX_RE):
        tp.note_batch_checked(_window(BATCH_KQL, 1), *IDS, TablePolicy(WS))
        assert not tp.batch_checked(_window(BATCH_KQL, 2), *IDS)


def test_logged_table_names_are_truncated_past_the_limit(caplog):
    count = tp._LOGGED_TABLES + 3
    names = [f"T{i:02d}_CL" for i in range(count)]
    big = TablePolicy(
        customer_id="11111111-1111-1111-1111-111111111111",
        tables={n.lower(): (n, "Analytics") for n in names},
    )
    caplog.set_level("DEBUG", logger="security_notebook_tools")
    check_sentinel_query("union " + ", ".join(names), big)
    messages = [r.getMessage() for r in caplog.records]
    assert f"Cost guard passed: the query reads {count} Analytics table(s)" in messages
    shown = ", ".join(names[: tp._LOGGED_TABLES]) + " and 3 more"
    assert f"Cost guard passed: tables read [{shown}]" in messages
    assert names[tp._LOGGED_TABLES] not in caplog.text


def test_logged_table_names_are_not_truncated_at_the_limit(caplog):
    names = [f"T{i:02d}_CL" for i in range(tp._LOGGED_TABLES)]
    big = TablePolicy(
        customer_id="11111111-1111-1111-1111-111111111111",
        tables={n.lower(): (n, "Analytics") for n in names},
    )
    caplog.set_level("DEBUG", logger="security_notebook_tools")
    check_sentinel_query("union " + ", ".join(names), big)
    assert f"tables read [{', '.join(names)}]" in caplog.text
    assert " more" not in caplog.text
