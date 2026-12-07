"""Microsoft Sentinel / Log Analytics queries via ``azure-monitor-query``.

Results are converted to DataFrames, with ``datetime`` columns as UTC-aware timestamps. Every
query passes the cost guard (:mod:`._tablepolicy`) first: only Analytics-plan tables may be read.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import warnings
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pandas as pd
import requests
from azure.core.exceptions import (
    AzureError,
    ClientAuthenticationError,
    DecodeError,
    HttpResponseError,
    ServiceRequestError,
    ServiceRequestTimeoutError,
    ServiceResponseError,
    ServiceResponseTimeoutError,
    TooManyRedirectsError,
)
from azure.core.pipeline.transport import RequestsTransport
from azure.identity import AzureCliCredential, CredentialUnavailableError
from azure.monitor.query import (
    LogsQueryClient,
    LogsQueryPartialResult,
    LogsQueryResult,
    LogsQueryStatus,
    LogsTable,
)
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection
from urllib3.util.retry import Retry

from ._auth import get_credential
from ._config import resolve_tenant_id, resolve_workspace_id, resolve_workspace_resource_id
from ._errors import (
    TRANSIENT_STATUS,
    azure_error_codes,
    azure_kql_error,
    describe_codes,
    describe_network_error,
    hints_for,
    is_timeout,
    kql_query_error,
    unexpected_errors,
)
from ._exceptions import (
    PartialResultError,
    QueryConnectionError,
    QueryError,
    QueryThrottledError,
    QueryTimeoutError,
    QueryTransientError,
)
from ._format import KQL_TYPES_ATTR
from ._log import (
    dependency_call,
    describe_timespan,
    fingerprint,
    in_current_context,
    mask_id,
    redact_exception_text,
)
from ._profile import STATISTICS_ATTR
from ._render import set_visualization
from ._tablepolicy import (
    batch_checked,
    check_sentinel_query,
    get_policy,
    note_batch_checked,
    retention_notice,
)
from ._timerange import Timespan, timespan_start

logger = logging.getLogger("security_notebook_tools.sentinel")
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep

_TOO_MANY_REQUESTS = 429

# Extra seconds the HTTP read waits beyond ``server_timeout``, so the server's own timeout
# error arrives before the socket gives up (azure-core's default read timeout is 300 s).
_CLIENT_SERVER_DELTA = 30


# A long query leaves the connection silent until the answer; a firewall, NAT or load balancer
# drops silent connections after a few minutes (Azure's default is 4). Probe well inside that.
_KEEPALIVE_IDLE = 30
_KEEPALIVE_INTERVAL = 30
_KEEPALIVE_PROBES = 8


def _keepalive_options() -> list[tuple[int, int, int]]:
    """Socket options that turn TCP keepalive on, with the timings the platform lets us set."""
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    idle = "TCP_KEEPIDLE" if hasattr(socket, "TCP_KEEPIDLE") else "TCP_KEEPALIVE"  # macOS
    for name, value in (
        (idle, _KEEPALIVE_IDLE),
        ("TCP_KEEPINTVL", _KEEPALIVE_INTERVAL),
        ("TCP_KEEPCNT", _KEEPALIVE_PROBES),
    ):
        if hasattr(socket, name):
            options.append((socket.IPPROTO_TCP, getattr(socket, name), value))
    return options


class _KeepAliveAdapter(HTTPAdapter):
    """A requests adapter whose connections send TCP keepalive probes while they wait."""

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        """Create the pool with the keepalive options and azure-core's read block size."""
        kwargs["socket_options"] = [*HTTPConnection.default_socket_options, *_keepalive_options()]
        kwargs["blocksize"] = 32768
        super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, proxy: str, **kwargs: Any) -> Any:
        """Give connections to a proxy the same keepalive options."""
        kwargs["socket_options"] = [*HTTPConnection.default_socket_options, *_keepalive_options()]
        return super().proxy_manager_for(proxy, **kwargs)


def _keepalive_transport() -> RequestsTransport:
    """The azure-core transport, on a session that keeps idle connections alive."""
    session = requests.Session()
    # Like azure-core's own session: its pipeline retries, not urllib3.
    adapter = _KeepAliveAdapter(
        max_retries=Retry(total=False, redirect=False, raise_on_status=False)
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return RequestsTransport(session=session)


def _deadline_for(server_timeout: int | None) -> float | None:
    """The most seconds a request may take in total: ``server_timeout`` plus the client delta.

    None (no ``server_timeout``) means no total deadline; the SDK's own limits apply.
    """
    return server_timeout + _CLIENT_SERVER_DELTA if server_timeout else None


def _call_with_deadline[T](func: Callable[[], T], deadline: float, message: str) -> T:
    """Run ``func`` on a helper thread and give up on it after ``deadline`` seconds.

    The read timeout of the HTTP transport restarts with every socket read, so it does not bound
    the total time (a server that trickles data, or an SDK retry after a 504, can run on for
    many minutes). This does: the caller waits at most ``deadline`` seconds, then gets a
    ``QueryTimeoutError(message)`` and the result, if it ever arrives, is dropped.

    A timed-out call is not cancelled: its thread and socket stay busy until the SDK call ends.

    The helper is a daemon thread (it never keeps the interpreter alive), runs in a copy of the
    caller's context (so a ``debug=True`` scope keeps printing) and is never shared, so at most
    one is left over per timed-out request. It ends when the SDK call returns or fails; the
    request's own read timeout (and the retry budget given to the SDK) bounds that. The shared
    client is not closed to abort it: that would break other requests using the same client.

    Raises:
        QueryTimeoutError: ``func`` did not finish within ``deadline`` seconds.
    """
    outcome: dict[str, Any] = {}
    finished = threading.Event()
    started = time.perf_counter()

    def work() -> None:
        try:
            outcome["value"] = func()
        except BaseException as exc:
            outcome["error"] = exc
        finally:
            finished.set()
            if outcome.get("abandoned"):
                logger.debug(
                    "The abandoned Log Analytics request ended after %.1fs (%s); its result "
                    "was dropped",
                    time.perf_counter() - started,
                    "failed" if "error" in outcome else "returned",
                )

    thread = threading.Thread(
        target=in_current_context(work), name="snt-sentinel-request", daemon=True
    )
    thread.start()
    if not finished.wait(deadline):
        outcome["abandoned"] = True
        logger.debug(
            "Log Analytics request still running after %.1fs; abandoning its helper thread",
            deadline,
        )
        raise QueryTimeoutError(message)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def _table_to_df(table: LogsTable) -> pd.DataFrame:
    """Convert a result table to a DataFrame, parsing datetime columns as UTC.

    Each column's KQL type is recorded in ``df.attrs["kql_types"]`` for :func:`display_dataframe`.
    """
    df = pd.DataFrame([list(row) for row in table.rows], columns=list(table.columns))
    kql_types = {}
    columns = zip(table.columns, table.columns_types, strict=False)
    for position, (name, typ) in enumerate(columns):
        kql_types[name] = str(typ).lower()
        if kql_types[name] != "datetime":
            continue
        try:  # by position: a repeated column name would select a frame
            df.isetitem(position, pd.to_datetime(df.iloc[:, position], utc=True))
        except ValueError:  # a value the SDK and pandas cannot parse: keep the rows
            logger.warning("A datetime column could not be parsed; its values are left as returned")
            logger.debug("Unparsed datetime column %r", name, exc_info=True)
    df.attrs[KQL_TYPES_ATTR] = kql_types
    return df


# Start of the ValueError azure-core's RequestsTransport.open() raises after close()
# (azure/core/pipeline/transport/_requests_basic.py).
_TRANSPORT_CLOSED = "HTTP transport has already been closed."
_CLOSED_MESSAGE = "Sentinel query failed: the client was closed; create a new one"


class SentinelClient:
    """Run KQL against a Log Analytics workspace (Microsoft Sentinel)."""

    def __init__(
        self,
        workspace_id: str | None = None,
        credential: AzureCliCredential | None = None,
        *,
        resource_id: str | None = None,
        tenant_id: str | None = None,
    ) -> None:
        """Create a client.

        Args:
            workspace_id: Log Analytics workspace ID. Defaults to ``$SENTINEL_WORKSPACE_ID``.
            credential: Credential to use. Defaults to :func:`get_credential`.
            resource_id: ARM resource ID of the same workspace, used to read table plans for
                the cost guard. Defaults to the ID built from
                ``$SENTINEL_SUBSCRIPTION_ID``, ``$SENTINEL_RESOURCE_GROUP`` and
                ``$SENTINEL_WORKSPACE_NAME``.
            tenant_id: Tenant, used for the credential and the policy cache. Defaults to
                ``$AZURE_TENANT_ID``.

        Raises:
            ConfigurationError: No workspace ID or resource ID was given or set, or one is
                malformed.
        """
        self.workspace_id = resolve_workspace_id(workspace_id)
        self.resource_id = resolve_workspace_resource_id(resource_id)
        self.tenant_id = resolve_tenant_id(tenant_id)
        self._closed = False
        with unexpected_errors(logger, "Sentinel client setup"):
            self.credential = credential or get_credential(self.tenant_id)
            with dependency_call(logger, "LogsQueryClient creation"):
                self._client = LogsQueryClient(self.credential, transport=_keepalive_transport())
        logger.info("Sentinel client ready for workspace %s", mask_id(self.workspace_id))
        logger.debug(
            "Sentinel client workspace_id=%s resource_id=%s", self.workspace_id, self.resource_id
        )

    def close(self) -> None:
        """Close the underlying Log Analytics client; later requests fail with a ``QueryError``.

        Only the client object is closed: idle pooled connections are dropped, but a request
        already on the wire (including one abandoned after its deadline, see
        :func:`_call_with_deadline`) finishes on its own connection and its result is used or
        dropped as before. A request that has not started yet, or that the SDK retries after
        the close, fails and is reported as ``QueryError``.
        """
        self._closed = True
        self._client.close()

    def _send(
        self, kql: str, timespan: Timespan | None, server_timeout: int | None, profile: bool = False
    ) -> LogsQueryResult | LogsQueryPartialResult:
        """Send the query to the SDK, with the HTTP read timeout and the total deadline.

        Raises:
            QueryTimeoutError: The request took longer than ``server_timeout`` plus
                ``_CLIENT_SERVER_DELTA`` seconds in total.
        """
        transport: dict[str, Any] = {}
        if profile:
            transport["headers"] = {"Cache-Control": "no-cache"}
        if self._closed:
            raise QueryError(_CLOSED_MESSAGE)
        deadline = _deadline_for(server_timeout)
        if server_timeout:
            transport["read_timeout"] = server_timeout + _CLIENT_SERVER_DELTA
        if deadline is not None:
            transport["timeout"] = deadline  # azure-core's retry budget: no attempt after it

        def send() -> LogsQueryResult | LogsQueryPartialResult:
            return self._client.query_workspace(
                self.workspace_id,
                kql,
                timespan=timespan,
                server_timeout=server_timeout,
                include_visualization=True,
                include_statistics=profile,
                **transport,
            )

        if deadline is None:
            return send()
        return _call_with_deadline(
            send,
            deadline,
            f"Sentinel query failed: no answer within {deadline:g} s (server_timeout "
            f"{server_timeout} s plus {_CLIENT_SERVER_DELTA} s), so the request was abandoned "
            "(the server did not time the query out in time, or the connection hung). Narrow "
            "the time range or raise `timeout`; in a batch, use a smaller `interval` or set "
            "`min_interval`",
        )

    def _run(
        self, kql: str, timespan: Timespan | None, server_timeout: int | None, profile: bool = False
    ) -> LogsQueryResult | LogsQueryPartialResult:
        """Send the query and map every known SDK failure to a ``QueryError`` that explains it.

        Anything not mapped here propagates; the caller turns it into an "unexpected" error.
        """
        try:
            with dependency_call(
                logger,
                "Log Analytics query",
                workspace=mask_id(self.workspace_id),
                kql=fingerprint(kql),
                timespan=describe_timespan(timespan),
                server_timeout=server_timeout,
            ) as call:
                result = self._send(kql, timespan, server_timeout, profile)
                call["status"] = getattr(result.status, "value", result.status)
                return result
        except CredentialUnavailableError as exc:
            message = (
                f"Sentinel query failed: no Azure credential available ({exc}). Install the "
                "Azure CLI and run `az login`"
            )
            raise QueryError(message) from exc
        except ClientAuthenticationError as exc:
            message = (
                f"Sentinel query failed: {exc.message or exc} (not authenticated: run "
                "`az login`; the token may have expired)"
            )
            raise QueryError(message) from exc
        except (ServiceRequestTimeoutError, ServiceResponseTimeoutError) as exc:
            # Spent azure-core retry budget ("Response timeout"/"Request timeout", no inner error)
            # or a read timeout: the query was too slow. A connect timeout (inner error set) is
            # a network failure and falls through to the connection error below.
            if isinstance(exc, ServiceRequestTimeoutError) and exc.inner_exception is not None:
                message = (
                    "Sentinel query failed: could not reach the service: "
                    f"{describe_network_error(exc)}"
                )
                raise QueryConnectionError(message) from exc
            message = (
                f"Sentinel query failed: no answer in time ({exc.message or exc}); the query ran "
                "longer than `timeout` allows. Narrow the time range or raise `timeout`; in a "
                "batch, use a smaller `interval` or set `min_interval`"
            )
            raise QueryTimeoutError(message) from exc
        except (ServiceRequestError, ServiceResponseError) as exc:
            message = (
                f"Sentinel query failed: could not reach the service: {describe_network_error(exc)}"
            )
            raise QueryConnectionError(message) from exc
        except HttpResponseError as exc:
            status = exc.status_code
            codes = azure_error_codes(exc)
            if kql_error := azure_kql_error(exc):
                raise kql_query_error("Sentinel query failed", kql_error, codes, kql) from None
            message = f"Sentinel query failed: {exc.message or exc}"
            if isinstance(exc, DecodeError):
                message += " (the service sent a response that could not be read; retry)"
            elif isinstance(exc, TooManyRedirectsError):
                message += " (too many redirects: check the endpoint and any proxy)"
            else:
                message += hints_for(status, codes)
            if is_timeout(status, codes):
                error = QueryTimeoutError
            elif status == _TOO_MANY_REQUESTS:
                error = QueryThrottledError
            elif status in TRANSIENT_STATUS:
                error = QueryTransientError
            else:
                error = QueryError
            raise error(message) from exc
        except AzureError as exc:
            message = f"Sentinel query failed: {type(exc).__name__}: {exc}"
            raise QueryError(message) from exc
        except ValueError as exc:
            if not (self._closed and str(exc).startswith(_TRANSPORT_CLOSED)):
                raise
            raise QueryError(_CLOSED_MESSAGE) from exc

    def warn_retention(self, kql: str, timespan: Timespan | None) -> None:
        """Warn if ``timespan`` reaches back past what the tables ``kql`` reads keep in Analytics.

        Logs at WARNING (table names, never the query) and issues a ``UserWarning``. Nothing is
        said without a known start (``timespan`` of ``None``) or a known retention. This is
        advice only: it never raises and never changes what a query does, so any problem here
        (such as the policy not being readable) is left to the query itself to report.
        """
        try:
            now = datetime.now(UTC)
            start = timespan_start(timespan, now)
            if start is None:
                return
            policy = get_policy(
                self.resource_id, self.workspace_id, self.credential, self.tenant_id
            )
            notice = retention_notice(kql, policy, start, now)
        except Exception:  # advice must not break a query
            logger.debug("Retention check skipped", exc_info=True)
            return
        if notice is None:
            return
        message, names = notice
        logger.warning(
            "The time range starts before the Analytics retention of %s: %s",
            ", ".join(names),
            message,
        )
        # Attribute the warning to the first caller outside the package (the notebook cell).
        warnings.warn(message, skip_file_prefixes=(_PACKAGE_DIR,))

    def query_tables(
        self,
        kql: str,
        timespan: Timespan | None = None,
        *,
        raise_on_partial: bool = False,
        server_timeout: int | None = None,
        profile: bool = False,
    ) -> list[pd.DataFrame]:
        """Run ``kql`` and return every result table as a DataFrame.

        Before anything is sent, the query is checked against the workspace's table plans: it
        may only read Analytics-plan tables (see :func:`check_sentinel_query`). Inside a batch
        (see :func:`batch_check`) only the first window to be sent is checked; the others are
        the same query with a different window prefix.

        Args:
            kql: The KQL query.
            timespan: A ``timedelta``, a ``(start, end)`` / ``(start, timedelta)`` tuple, or
                ``None`` (no time restriction beyond the query itself).
            raise_on_partial: Raise instead of warning when the result is partial.
            server_timeout: Server-side timeout in seconds. The HTTP read timeout is raised to
                match (plus 30 seconds), so a value above azure-core's 300-second default
                takes effect.
            profile: Ask the service for query statistics and keep them in
                ``attrs["_statistics"]`` of the first table.

        Returns:
            One DataFrame per result table.

        Raises:
            ConfigurationError: The query is rejected by the cost guard (it could read a table
                that is not on the Analytics plan), or the workspace ID does not match the
                resource ID.
            QueryError: The table plans could not be verified, or the service returned an error.
                A KQL syntax or semantic error is reported as one short message with its line and
                column, and a note showing the offending query line with a caret (the SDK
                traceback is not chained). Other messages add hints for the HTTP status and the
                service error code (``PathNotFoundError``, ``InsufficientAccessError`` ...), and
                say to run `az login` for authentication problems. An error nobody anticipated
                is logged at ERROR with its traceback and raised as a ``QueryError`` that
                chains the original.
            QueryTimeoutError: The query ran out of time: HTTP 504/408 (``GatewayTimeout``) or no
                answer within ``server_timeout`` plus 30 seconds in total (the request is then
                abandoned). It is a ``QueryError``, not a transient one.
            QueryTransientError: A failure that may succeed if retried (HTTP 502/503). It is a
                ``QueryError``.
            QueryThrottledError: The service throttled the request (HTTP 429). It is a
                ``QueryTransientError``.
            QueryConnectionError: The connection failed before a response arrived (reset,
                refused, timed out, DNS); the message explains the cause. It is a
                ``QueryTransientError``.
            PartialResultError: The result was partial and ``raise_on_partial`` is set.
        """
        ids = (self.resource_id, self.workspace_id, self.tenant_id)
        if not batch_checked(kql, *ids):
            policy = get_policy(
                self.resource_id, self.workspace_id, self.credential, self.tenant_id
            )
            check_sentinel_query(kql, policy)
            note_batch_checked(kql, *ids, policy)
        logger.info(
            "Running Sentinel query (timespan=%s, kql=%s)",
            describe_timespan(timespan),
            fingerprint(kql),
        )
        logger.debug(
            "Sentinel query text (workspace_id=%s, timespan=%r):\n%s",
            self.workspace_id,
            timespan,
            kql,
        )
        start = time.perf_counter()
        with unexpected_errors(logger, "Sentinel query"):
            result = self._run(kql, timespan, server_timeout, profile)

        if result.status == LogsQueryStatus.SUCCESS:
            tables = result.tables
        elif result.status == LogsQueryStatus.PARTIAL:
            err = result.partial_error
            hint = describe_codes([c for c in [getattr(err, "code", None)] if c])
            msg = f"Sentinel query returned partial results: {err}"
            if hint:
                msg += f" ({hint})"
            logger.warning(
                "Sentinel query returned partial results: %s%s",
                redact_exception_text(str(err)),
                f" ({hint})" if hint else "",
            )
            if raise_on_partial:
                error = PartialResultError(
                    msg,
                    partial_error=err,
                    partial_data=result.partial_data,
                    visualization=result.visualization,
                )
                error.statistics = result.statistics if profile else None
                raise error
            warnings.warn(msg, skip_file_prefixes=(_PACKAGE_DIR,))
            tables = result.partial_data
        else:  # pragma: no cover - the SDK raises for failures, kept as a safeguard
            raise QueryError(f"Sentinel query failed: {getattr(result, 'error', result)}")

        with (
            unexpected_errors(logger, "converting the Sentinel result to a DataFrame"),
            dependency_call(logger, "pandas DataFrame conversion", target="sentinel") as call,
        ):
            dfs = [_table_to_df(t) for t in tables]
            set_visualization(dfs, result.visualization)
            call["rows"] = [len(df) for df in dfs]
        if profile and dfs:
            dfs[0].attrs[STATISTICS_ATTR] = result.statistics
        logger.info(
            "Sentinel query returned %d table(s), rows=%s in %.2fs",
            len(dfs),
            [len(df) for df in dfs],
            time.perf_counter() - start,
        )
        return dfs

    def query(
        self,
        kql: str,
        timespan: Timespan | None = None,
        *,
        raise_on_partial: bool = False,
        server_timeout: int | None = None,
    ) -> pd.DataFrame:
        """Run ``kql`` and return the first result table (empty DataFrame if none).

        Takes the same arguments and raises the same errors as :meth:`query_tables`.
        """
        tables = self.query_tables(
            kql,
            timespan,
            raise_on_partial=raise_on_partial,
            server_timeout=server_timeout,
        )
        return tables[0] if tables else pd.DataFrame()
