"""Read-only Azure Data Explorer queries and ``.show`` commands; the Sentinel cost guard applies."""

from __future__ import annotations

import copy
import logging
import re
import time
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import pandas as pd
from azure.core.credentials import TokenCredential
from azure.identity import CredentialUnavailableError
from azure.kusto.data import ClientRequestProperties, KustoClient, KustoConnectionStringBuilder
from azure.kusto.data.exceptions import (
    KustoAuthenticationError,
    KustoClientError,
    KustoClosedError,
    KustoError,
    KustoNetworkError,
    KustoServiceError,
    KustoThrottlingError,
)
from azure.kusto.data.helpers import dataframe_from_result_table

from ._auth import get_credential
from ._config import (
    resolve_adx_database,
    resolve_cluster_uri,
    resolve_database,
    resolve_tenant_id,
    workspace_of_cluster,
)
from ._errors import (
    TRANSIENT_STATUS,
    describe_network_error,
    hints_for,
    is_timeout,
    kql_query_error,
    kusto_error_codes,
    kusto_kql_error,
    unexpected_errors,
)
from ._exceptions import (
    ConfigurationError,
    PartialResultError,
    QueryConnectionError,
    QueryError,
    QueryThrottledError,
    QueryTimeoutError,
    QueryTransientError,
)
from ._format import KQL_TYPES_ATTR
from ._kql import reject_adx_constructs, tokenize
from ._log import dependency_call, fingerprint, mask_name, redact_exception_text
from ._profile import STATISTICS_ATTR, adx_statistics
from ._render import set_visualization
from ._sentinel import _CLIENT_SERVER_DELTA, _call_with_deadline
from ._tablepolicy import batch_checked, check_sentinel_query, get_policy, note_batch_checked

logger = logging.getLogger("security_notebook_tools.adx")


def _table_to_df(table: Any) -> pd.DataFrame:
    df = dataframe_from_result_table(table)
    df.attrs[KQL_TYPES_ATTR] = {c.column_name: str(c.column_type).lower() for c in table.columns}
    return df


def _visualizations(response: Any) -> dict[Any, Any]:
    """Map ``TableId`` to the raw render spec from the ``QueryProperties`` table."""
    found: dict[Any, Any] = {}
    tables = getattr(response, "tables", None)
    if not isinstance(tables, list | tuple):
        return found
    for table in tables:
        kind = getattr(table, "table_kind", None)
        if getattr(kind, "value", kind) != "QueryProperties":
            continue
        for row in table.rows:
            try:
                if row["Key"] == "Visualization":
                    found.setdefault(row["TableId"], row["Value"])
            except KeyError, IndexError, TypeError:
                logger.debug("Skipping a malformed QueryProperties row", exc_info=True)
    return found


def _visualization_of(dfs: list[pd.DataFrame]) -> Any:
    return dfs[0].attrs.get("visualization") if dfs else None


def _partial_error(response: Any) -> str | None:
    """The errors the service reported next to a result it did return, or None.

    The SDK does not raise for them: a result cut at ``truncationmaxrecords`` or
    ``truncationmaxsize`` reports it only in the ``QueryCompletionInformation`` table.
    """
    count = getattr(response, "errors_count", 0)
    if not isinstance(count, int) or count <= 0:
        return None
    return "; ".join(response.get_exceptions()) or "the service reported an error"


def _attach_visualizations(response: Any, dfs: list[pd.DataFrame]) -> None:
    specs = _visualizations(response)
    if not specs or not dfs:
        return
    ids = [getattr(t, "table_id", None) for t in response.primary_results]
    for table_id, raw in specs.items():
        set_visualization(dfs, raw, ids.index(table_id) if table_id in ids else 0)


Properties = dict[str, Any] | ClientRequestProperties | None

# On a workspace URL a command may not carry anything that could run a query after it (a pipe, a
# second statement, a new line), because the cost guard cannot analyse commands.
_PLAIN_SHOW_RE = re.compile(r"\.show(?:[ \t]+[A-Za-z0-9_.-]+)+", re.IGNORECASE | re.ASCII)
_SHOW_ONLY = "Only '.show' management commands are allowed; ADX access is read-only."
# A server-side throttle can arrive as a KustoServiceError rather than a KustoThrottlingError.
_THROTTLED_RE = re.compile(r"TooManyRequests|throttl", re.IGNORECASE)
_TOO_MANY_REQUESTS = 429
# Kusto's server-enforced read-only request option (the SDK has no constant for it).
_READONLY_OPTION = "request_readonly"


def _check_read_only_command(text: str) -> None:
    """Refuse a management command that is not one plain ``.show`` statement.

    Raises:
        ConfigurationError: The command is not a single read-only ``.show``.
    """
    tokens = tokenize(text)
    if len(tokens) < 2 or not (
        tokens[0].is_p(".")
        and tokens[1].kind == "id"
        and not tokens[1].quoted
        and not tokens[1].spaced
        and tokens[1].low == "show"
        and (len(tokens) == 2 or tokens[2].spaced or tokens[2].is_p("|"))
    ):
        raise ConfigurationError(_SHOW_ONLY)
    for i, token in enumerate(tokens[2:], start=2):
        if token.is_p(";"):
            raise ConfigurationError(f"{_SHOW_ONLY} A second statement is not allowed.")
        if token.is_p(".") and not (
            i + 1 < len(tokens)
            and not token.spaced
            and not tokens[i + 1].spaced
            and (tokens[i - 1].kind == "id" or tokens[i - 1].is_p(")") or tokens[i - 1].is_p("]"))
            and tokens[i + 1].kind == "id"
        ):
            raise ConfigurationError(f"{_SHOW_ONLY} A second command is not allowed.")


def _check_not_a_command(text: str) -> None:
    """Refuse a command hidden behind a comment in query text.

    Raises:
        ConfigurationError: The query starts with a management command.
    """
    tokens = tokenize(text)
    if tokens and tokens[0].is_p("."):
        raise ConfigurationError(
            "Management commands are not allowed as a query: a command must start the text "
            "(no comment before it), and only '.show' is allowed."
        )


def _throttled(exc: KustoError, status: int | None, codes: list[str]) -> bool:
    """Whether the service throttled the request, judged by status and error codes only.

    The message is not searched: it echoes query text, so a column named ``ThrottledCount`` in a
    semantic error would make a permanent failure look retryable.
    """
    if isinstance(exc, KustoThrottlingError) or status == _TOO_MANY_REQUESTS:
        return True
    names = [*codes, *kusto_error_codes(exc, "type")]
    return any(_THROTTLED_RE.search(name) for name in names)


def _status(exc: KustoServiceError) -> int | None:
    status = getattr(getattr(exc, "http_response", None), "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


class ADXClient:
    """Run KQL and ``.show`` commands against an ADX cluster or workspace URL, strictly read-only.

    On a workspace URL every query must also pass the Sentinel cost guard.
    """

    def __init__(
        self,
        cluster_uri: str | None = None,
        database: str | None = None,
        credential: TokenCredential | None = None,
        *,
        tenant_id: str | None = None,
    ) -> None:
        """Create a client; arguments default to the ``ADX_*`` and ``AZURE_TENANT_ID`` variables.

        Raises:
            ConfigurationError: No cluster URI, or the cluster URI or database name is invalid.
        """
        self.cluster_uri = resolve_cluster_uri(cluster_uri)
        self.database = resolve_database(database)
        self.tenant_id = resolve_tenant_id(tenant_id)
        self.workspace_resource_id = workspace_of_cluster(self.cluster_uri)
        host = mask_name(urlsplit(self.cluster_uri).hostname)
        with unexpected_errors(logger, "ADX client setup"):
            self.credential = credential or get_credential(self.tenant_id)
            with dependency_call(logger, "Kusto client creation", host=host):
                kcsb = KustoConnectionStringBuilder.with_azure_token_credential(
                    self.cluster_uri, self.credential
                )
                self._client = KustoClient(kcsb)
        logger.info(
            "ADX client ready for %s (default database: %s)", host, mask_name(self.database)
        )
        logger.debug("ADX cluster_uri=%s database=%s", self.cluster_uri, self.database)

    def close(self) -> None:
        """Close the underlying Kusto client; later requests fail with a ``QueryError``."""
        self._client.close()

    def _db(self, database: str | None) -> str:
        """Resolve the database; on a workspace URL it is always the workspace."""
        return resolve_adx_database(self.cluster_uri, database or self.database)

    def _check_workspace(self, kind: str, text: str) -> None:
        """Apply the cost guard to a workspace-URL request (no-op on a real cluster)."""
        resource_id = self.workspace_resource_id
        if resource_id is None:
            return
        if kind == "command":
            if not _PLAIN_SHOW_RE.fullmatch(text.strip()):
                raise ConfigurationError(
                    "On a workspace URL a '.show' command can only be plain words (no pipe or "
                    "second statement): anything else could read tables the cost guard cannot "
                    "check. The request was not sent."
                )
            return
        if not batch_checked(text, resource_id, None, self.tenant_id):
            policy = get_policy(resource_id, None, self.credential, self.tenant_id)
            check_sentinel_query(text, policy)
            note_batch_checked(text, resource_id, None, self.tenant_id, policy)

    @staticmethod
    def _props(properties: Properties) -> ClientRequestProperties:
        """Copy ``properties`` with read-only forced on, in any spelling.

        A plain copy, not the caller's object or subclass, so serialisation cannot be altered.
        """
        props = ClientRequestProperties()
        if isinstance(properties, ClientRequestProperties):
            options = properties._options  # the SDK has no public way to list them
            props._parameters = copy.deepcopy(properties._parameters)
            for field in ("client_request_id", "application", "user"):
                setattr(props, field, getattr(properties, field, None))
        else:
            options = properties or {}
        for name, value in options.items():
            if name.lower() != _READONLY_OPTION:
                props.set_option(name, copy.deepcopy(value))
        props.set_option(_READONLY_OPTION, True)
        return props

    @staticmethod
    def _send(kind: str, execute: Any, db: str, text: str, props: Any) -> Any:
        """Send the request; with a ``servertimeout``, give up after it plus the client delta.

        The SDK's read timeout restarts with every socket read, so it cannot bound the total time.
        """
        timeout = props.get_option(ClientRequestProperties.request_timeout_option_name, None)
        if not isinstance(timeout, timedelta) or timeout <= timedelta(0):
            return execute(db, text, props)
        deadline = timeout.total_seconds() + _CLIENT_SERVER_DELTA
        return _call_with_deadline(
            lambda: execute(db, text, props),
            deadline,
            f"ADX {kind} failed: no answer within {deadline:g} s (servertimeout "
            f"{timeout.total_seconds():g} s plus {_CLIENT_SERVER_DELTA} s), so the request was "
            "abandoned (the server did not time the query out in time, or the connection hung). "
            "Narrow the query or raise `timeout`",
        )

    @staticmethod
    def _call(kind: str, execute: Any, db: str, text: str, props: Any) -> Any:
        """Send the request and map known SDK failures to a ``QueryError``."""
        try:
            with dependency_call(
                logger, f"Kusto {kind}", database=mask_name(db), kql=fingerprint(text)
            ):
                return ADXClient._send(kind, execute, db, text, props)
        except CredentialUnavailableError as exc:
            message = (
                f"ADX {kind} failed: no Azure credential available ({exc}). Install the Azure "
                "CLI and run `az login`"
            )
            raise QueryError(message) from exc
        except KustoNetworkError as exc:
            message = (
                f"ADX {kind} failed: could not reach the service: {describe_network_error(exc)}"
            )
            raise QueryConnectionError(message) from exc
        except (KustoServiceError, KustoThrottlingError) as exc:
            # KustoApiError / KustoMultiApiError are KustoServiceErrors with error codes.
            status = _status(exc) if isinstance(exc, KustoServiceError) else None
            codes = kusto_error_codes(exc)
            if kql_error := kusto_kql_error(exc):
                raise kql_query_error(f"ADX {kind} failed", kql_error, codes, text) from None
            message = f"ADX {kind} failed: {exc}{hints_for(status, codes)}"
            if _throttled(exc, status, codes):
                error = QueryThrottledError
            elif status in TRANSIENT_STATUS:
                error = QueryTransientError
            elif is_timeout(status, codes):
                error = QueryTimeoutError
            else:
                error = QueryError
            raise error(message) from exc
        except KustoAuthenticationError as exc:
            message = (
                f"ADX {kind} failed: authentication failed: {exc} (run `az login`, and check "
                "that your account may access the cluster)"
            )
            raise QueryError(message) from exc
        except KustoClosedError as exc:
            message = f"ADX {kind} failed: the client was closed; create a new one"
            raise QueryError(message) from exc
        except KustoClientError as exc:
            message = f"ADX {kind} failed on the client side: {type(exc).__name__}: {exc}"
            raise QueryError(message) from exc
        except KustoError as exc:
            message = f"ADX {kind} failed: {type(exc).__name__}: {exc}"
            raise QueryError(message) from exc

    def _execute(
        self,
        kind: str,
        text: str,
        database: str | None,
        properties: Properties,
        profile: bool = False,
    ) -> list[pd.DataFrame]:
        """Run a ``"query"`` or ``"command"`` read-only and return its primary result tables."""
        if kind == "command":
            _check_read_only_command(text)
        else:
            _check_not_a_command(text)
        reject_adx_constructs(text)
        db = self._db(database)
        self._check_workspace(kind, text)
        props = self._props(properties)
        execute = self._client.execute_mgmt if kind == "command" else self._client.execute_query
        logger.info("Running ADX %s on %s (kql=%s)", kind, mask_name(db), fingerprint(text))
        logger.debug(
            "ADX %s text (cluster_uri=%s, database=%s):\n%s", kind, self.cluster_uri, db, text
        )
        start = time.perf_counter()
        with unexpected_errors(logger, f"ADX {kind}"):
            response = self._call(kind, execute, db, text, props)
            partial_error = _partial_error(response) if kind == "query" else None
            with dependency_call(logger, "pandas DataFrame conversion", target="adx") as call:
                dfs = [_table_to_df(t) for t in response.primary_results]
                _attach_visualizations(response, dfs)
                if profile and dfs:
                    dfs[0].attrs[STATISTICS_ATTR] = adx_statistics(response)
                call["rows"] = [len(df) for df in dfs]
        logger.info(
            "ADX %s returned %d table(s), rows=%s in %.2fs",
            kind,
            len(dfs),
            [len(df) for df in dfs],
            time.perf_counter() - start,
        )
        if partial_error:
            message = f"ADX query returned partial results: {partial_error}"
            logger.warning(
                "ADX query returned partial results: %s", redact_exception_text(partial_error)
            )
            error = PartialResultError(message, partial_error, dfs, _visualization_of(dfs))
            error.statistics = dfs[0].attrs.get(STATISTICS_ATTR) if dfs else None
            raise error
        return dfs

    def query_tables(
        self,
        kql: str,
        database: str | None = None,
        *,
        properties: Properties = None,
        profile: bool = False,
    ) -> list[pd.DataFrame]:
        """Run ``kql`` and return all primary result tables as DataFrames.

        Args:
            kql: The KQL query.
            database: Defaults to the client's database.
            properties: Request options, as a dict or ``ClientRequestProperties``.
            profile: Keep resource statistics in ``attrs["_statistics"]`` of the first table.

        Raises:
            ConfigurationError: No database, the KQL uses a construct that could reach the Sentinel
                data lake or a workspace, or, on a workspace URL, the database is not that
                workspace or the cost guard rejects the query.
            QueryError: The table plans of a workspace URL could not be verified, or the service
                returned an error.
            QueryTransientError: A failure that may succeed if retried.
            QueryConnectionError: The connection failed before a response arrived.
            QueryThrottledError: The service throttled the request (HTTP 429 or a throttling
                error).
            QueryTimeoutError: The service timed the query out (HTTP 408/504 or a timeout code),
                or, with a ``servertimeout`` option, did not answer within it plus 30 s.
            PartialResultError: The service returned only part of the result, for example cut at
                a ``truncationmaxrecords`` or ``truncationmaxsize`` limit. ``partial_data`` holds
                the tables.
        """
        return self._execute("query", kql, database, properties, profile)

    def query(
        self,
        kql: str,
        database: str | None = None,
        *,
        properties: Properties = None,
    ) -> pd.DataFrame:
        """Run ``kql`` like ``query_tables`` (no ``profile``); return the first table."""
        tables = self.query_tables(kql, database, properties=properties)
        return tables[0] if tables else pd.DataFrame()

    def show(
        self,
        command: str,
        database: str | None = None,
        *,
        properties: Properties = None,
    ) -> pd.DataFrame:
        """Run a ``.show`` command like ``query``; any other command is refused."""
        tables = self._execute("command", command, database, properties)
        return tables[0] if tables else pd.DataFrame()
