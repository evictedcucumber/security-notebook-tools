"""Cost guard for Sentinel queries: only Analytics-plan tables may be read.

Basic, Auxiliary and Sentinel data lake tables bill per GB scanned, and the Log Analytics query
API cannot refuse them, so this module enforces the rule client-side, before a query is sent:

1. :func:`get_policy` reads the workspace, its tables (with their plan) and its saved functions
   from Azure Resource Manager and caches the result for a few minutes.
2. :func:`check_sentinel_query` tokenizes the KQL (see :mod:`._kql`) and rejects it unless every
   tabular data source is a ``let``-bound name or an Analytics-plan table, and none of the known
   escape hatches (``search``, ``union *``, ``table()``, ``workspace()``, ``externaldata`` ...)
   appears.

A batch (``exec_batch_query``) sends the same query once per window, differing only in the
``let`` prefix that defines the window. Inside :func:`batch_check` the guard runs for the first
window that reaches the service and is skipped for the others, so the table plans are read and
the query analysed once per batch rather than once per window.

Everything fails closed: if the tiers cannot be verified the query is not sent. This is a
client-side guard built on a tokenizer, not a KQL parser, so it is a safety net and not a
guarantee; see the README for the server-side controls that are.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from azure.core import PipelineClient
from azure.core.exceptions import (
    AzureError,
    ClientAuthenticationError,
    ServiceRequestError,
    ServiceResponseError,
)
from azure.core.pipeline.policies import (
    BearerTokenCredentialPolicy,
    HeadersPolicy,
    RequestIdPolicy,
    RetryPolicy,
    UserAgentPolicy,
)
from azure.core.rest import HttpRequest
from azure.identity import AzureCliCredential, CredentialUnavailableError

from ._auth import account_key
from ._errors import describe_network_error, is_network_error, log_unexpected
from ._exceptions import ConfigurationError, QueryConnectionError, QueryError
from ._kql import (
    ALLOWED_PLUGINS,
    BLOCKED_PLUGINS,
    Token,
    _scan,
    arg_source_end,
    forbidden_construct,
    is_builtin_call,
    skip_params,
    tokenize,
)
from ._log import (
    SafeText,
    dependency_call,
    describe_exception,
    mark_failure_logged,
    mask_id,
    mask_name,
    redact,
)

logger = logging.getLogger("security_notebook_tools.tablepolicy")

ARM_HOST = "management.azure.com"
ARM_BASE_URL = f"https://{ARM_HOST}"
ARM_SCOPE = f"https://{ARM_HOST}/.default"
WORKSPACE_API_VERSION = "2025-07-01"
TABLES_API_VERSION = "2025-07-01"
SAVED_SEARCHES_API_VERSION = "2020-08-01"
CACHE_TTL_SECONDS = 300.0
_CONNECT_TIMEOUT = 10
_READ_TIMEOUT = 30
_MAX_PAGES = 100
FETCH_DEADLINE_SECONDS = 60.0
FAILURE_TTL_SECONDS = 10.0
_LOGGED_TABLES = 20
_ANALYTICS = "analytics"

_REASON = "Basic, Auxiliary and Sentinel data lake data bill per GB scanned"
_NOT_SENT = "The query was not sent."

# Keywords are case-sensitive, like the service: ``Print`` is a name, not the keyword.
# Statements that define things rather than produce a result; their start is not a data source.
_SKIP_STATEMENTS = frozenset({"let", "set", "declare", "alias", "pattern", "restrict"})
# Non-table things that can start a tabular expression.
_SOURCE_KEYWORDS = frozenset(
    {"print", "datatable", "range", "materialize", "toscalar", "view", "union", "evaluate"}
)
_LITERALS = frozenset({"true", "false", "null"})
# Operators that form a whole sub-query on their own (``fork (count)``); never table names.
_OPERATOR_WORDS = frozenset({"count", "getschema", "consume", "serialize"})
# The tabular operators allowed after a pipe (hyphenated names count as one operator). Every
# operator with a tabular operand is modelled below: join, lookup, union, invoke, evaluate,
# partition, fork, facet, mv-apply, make-graph. Anything else, including `graph-merge`,
# `search`, `find` and `macro-expand`, is rejected.
_OPERATORS = frozenset(
    """
    where filter project project-away project-keep project-rename project-reorder extend
    summarize count take limit top top-nested top-hitters sort order distinct join lookup union
    mv-expand mvexpand mv-apply mvapply parse parse-where parse-kv evaluate render sample
    sample-distinct serialize as getschema invoke make-series make-graph graph-match
    graph-to-table graph-shortest-paths graph-mark-components partition fork facet scan reduce
    consume
    """.split()  # noqa: SIM905 (a word list is easier to maintain than many quoted strings)
)
# Words that may be followed by "(" without being a function call. After them "(" opens a group
# or list rather than an argument list, so a lone identifier inside is checked as a possible
# table (``x in (T)``, ``join (T)``).
_PAREN_KEYWORDS = frozenset(
    {
        "in", "has_any", "has_all", "join", "lookup", "union", "fork", "on", "with", "declare",
        "to", "where", "filter", "and", "or", "not", "by", "of", "then", "else", "as", "between",
        "print", "project", "extend", "summarize", "distinct", "take", "limit", "top", "sort",
        "order", "parse", "scan", "restrict", "datatable", "materialize", "toscalar", "view",
    }
)  # fmt: skip
# Every word the analyzer gives a meaning of its own; a `let` function may not take such a name.
# That includes each part of a hyphenated operator (`keep` of `project-keep`).
_RESERVED_WORDS = (
    _PAREN_KEYWORDS
    | _SOURCE_KEYWORDS
    | _SKIP_STATEMENTS
    | _OPERATOR_WORDS
    | _OPERATORS
    | _LITERALS
    | {part for operator in _OPERATORS for part in operator.split("-")}
)
# Operators that take a list of values or a tabular expression in "( )": every element of the
# list is checked as a possible table (`x in ("a", Table)`). `~` and `!` are separate tokens.
_LIST_OPERATORS = frozenset({"in", "has_any", "has_all"})
# Values of `kind=` that may be followed by "(" without a space (`join kind=inner(T)`).
_JOIN_KINDS = frozenset(
    """
    inner innerunique leftouter rightouter fullouter leftsemi rightsemi leftanti rightanti
    leftantisemi rightantisemi outer
    """.split()  # noqa: SIM905
)
# Functions whose parenthesised argument may be a table: its first identifier is checked.
_TABULAR_ARG_CALLS = frozenset({"materialize", "toscalar", "view"})
# Words after which "(" opens a scalar expression (``where (a)``, ``by (a)``), never a sub-query.
_SCALAR_WORDS = frozenset(
    {
        "where", "filter", "and", "or", "not", "extend", "project", "summarize", "by", "take",
        "limit", "top", "sort", "order", "distinct", "of",
    }
)  # fmt: skip
# Operators whose ``name = (expr)`` assigns a scalar expression.
_ASSIGNING_OPERATORS = frozenset({"extend", "project", "summarize"})
# Words the tokenizer reads as literals (``dynamic([...])``, ``datetime(...)``): a name like that
# could make the tokenizer misread the call, so nothing may be bound to one.
_LITERAL_WORDS = frozenset({"dynamic", "datetime", "guid"})
# Parameter types of a `let` function that take a scalar value, not a table.
_SCALAR_TYPES = frozenset(
    """
    bool boolean date datetime decimal double dynamic guid int int64 long real string time
    timespan uniqueid
    """.split()  # noqa: SIM905 (a word list is easier to maintain than many quoted strings)
)
# ``evaluate`` plugins whose first argument is a lookup table.
_LOOKUP_PLUGINS = frozenset({"ipv4_lookup", "ipv6_lookup", "geo_polygon_lookup", "geo_line_lookup"})


# Retention is purged at day granularity and a range's start is computed a moment before the
# check runs, so a range up to this much past the retention is not worth a warning.
RETENTION_GRACE = timedelta(days=1)

# The ASIM testing tools (https://aka.ms/ASimTestingTools), as lower-case alias -> alias. A saved
# function with one of these names may be invoked once its body is shown to read only its input.
_TESTERS = {alias.lower(): alias for alias in ("ASimSchemaTester", "ASimDataTester")}
# The `let` that wraps a tester body for analysis; a body that names it is not verified.
_TESTER_LET = "_tester_body"
# The only URLs a tester body may read with `externaldata` (the final slash ends the host).
_TESTER_URLS = ("https://raw.githubusercontent.com/", "https://www.iana.org/")
_CLOSERS = {"(": ")", "[": "]", "{": "}"}


@dataclass(frozen=True)
class TablePolicy:
    """The verified table plans and function names of one workspace.

    Attributes:
        customer_id: The workspace GUID (``customerId``) reported by Azure Resource Manager.
        tables: Lower-case table name -> ``(name, plan)``. A missing plan is ``""``.
        functions: Lower-case saved-function alias -> alias.
        verified_functions: Aliases of the ASIM tester saved functions (:data:`_TESTERS`) spelled
            exactly so whose parameters and body pass the guard's analysis (see
            :func:`_check_tester`); an alias listed twice must pass every time. Only these may be
            invoked, as ``| invoke Alias()``.
        tester_errors: Alias -> why a saved ASIM tester function was not verified.
        retention: Lower-case table name -> ``(retentionInDays, totalRetentionInDays)``: the days
            kept in Analytics and in total. Either is ``None`` when ARM did not report an integer.
            Used only for a warning; it never takes part in the cost guard.
        fetched_at: ``time.monotonic()`` when :func:`get_policy` read this policy from ARM, or
            ``None`` if it was not read by it (tests). Dates a batch's one-time guard pass.
        account: The signed-in account's key (see :func:`account_key`) read before the policy was
            fetched, or ``None`` if it was unknown or changed meanwhile. A batch's one-time guard
            pass is recorded for this account only.
    """

    customer_id: str
    tables: dict[str, tuple[str, str]] = field(default_factory=dict)
    functions: dict[str, str] = field(default_factory=dict)
    verified_functions: frozenset[str] = frozenset()
    tester_errors: dict[str, str] = field(default_factory=dict)
    retention: dict[str, tuple[int | None, int | None]] = field(default_factory=dict)
    fetched_at: float | None = field(default=None, compare=False)
    account: str | None = field(default=None, compare=False)


def _days(value: object) -> int | None:
    """A retention value if it is a positive integer (not a bool), else ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _is_analytics(plan: str) -> bool:
    """True for the Analytics plan (compared case-insensitively); anything else is forbidden."""
    return plan.lower() == _ANALYTICS


# --- ASIM tester functions ---------------------------------------------------------------------
# A saved function named like one of the ASIM testers may be invoked only if its own body, read
# the way the service reads it, passes the same guard as a query. ARM supplies the parameters and
# the body, so they are untrusted: they must not be able to change how the other is read.


def _balanced(tokens: list[Token]) -> bool:
    """True if every bracket token is closed by its own kind, in order."""
    open_brackets: list[str] = []
    for tok in tokens:
        if tok.is_p(*_CLOSERS):
            open_brackets.append(_CLOSERS[tok.text])
        elif tok.is_p(*_CLOSERS.values()) and (
            not open_brackets or open_brackets.pop() != tok.text
        ):
            return False
    return not open_brackets


def _flat_group(tokens: list[Token], i: int, allowed: Callable[[Token], bool]) -> int | None:
    """Index of the ``)`` closing the ``(`` at ``i`` if only ``allowed`` tokens lie between."""
    if i >= len(tokens) or not tokens[i].is_p("("):
        return None
    for j in range(i + 1, len(tokens)):
        if tokens[j].is_p(")"):
            return j
        if not allowed(tokens[j]):
            return None
    return None


def _is_schema_token(tok: Token) -> bool:
    return tok.kind == "id" or tok.is_p(":", ",")


def _is_property_token(tok: Token) -> bool:
    return tok.kind in ("id", "num", "str") or tok.is_p("=", ",")


def _published_externaldata(tokens: list[Token], i: int) -> int | None:
    """End (exclusive) of ``externaldata (schema) [url, ...] [with (props)]`` at ``i``, or None.

    Only that exact shape is accepted: a flat schema, one or more plain string URLs (no
    concatenation, call or name) that start with one of :data:`_TESTER_URLS`, flat properties.
    """
    schema_end = _flat_group(tokens, i + 1, _is_schema_token)
    if schema_end is None:
        return None
    j = schema_end + 1
    if j >= len(tokens) or not tokens[j].is_p("["):
        return None
    while True:
        j += 1
        if (
            j >= len(tokens)
            or tokens[j].kind != "str"
            or not tokens[j].text.startswith(_TESTER_URLS)
        ):
            return None
        j += 1
        if j >= len(tokens) or not tokens[j].is_p(","):
            break
    if j >= len(tokens) or not tokens[j].is_p("]"):
        return None
    j += 1
    if j < len(tokens) and tokens[j].is_kw("with"):
        props_end = _flat_group(tokens, j + 1, _is_property_token)
        return None if props_end is None else props_end + 1
    return j


def _without_published_externaldata(tokens: list[Token]) -> list[Token]:
    """Replace each allowed ``externaldata`` with an empty ``datatable`` of the same schema.

    Raises:
        ConfigurationError: An ``externaldata`` has another shape or reads another URL.
    """
    out: list[Token] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.kind != "id" or tok.quoted or tok.low != "externaldata":
            out.append(tok)
            i += 1
            continue
        end = _published_externaldata(tokens, i)
        if end is None:
            raise _reject(
                "`externaldata` is only accepted as `externaldata (columns) [urls] with (...)` "
                f"reading {' or '.join(_TESTER_URLS)}"
            )
        schema_end = _flat_group(tokens, i + 1, _is_schema_token)
        out += [Token("id", "datatable"), *tokens[i + 1 : schema_end + 1]]
        out += [Token("p", "["), Token("p", "]")]
        i = end
    return out


def _shape(tokens: list[Token]) -> list[tuple[str, str, bool, str]]:
    """The tokens without their whitespace flag, for comparing two tokenizations."""
    return [(t.kind, t.text, t.quoted, t.raw) for t in tokens]


def _check_tester(params: object, body: object, policy: TablePolicy) -> None:
    """Raise unless a saved function's parameters and body pass the guard on their own.

    The text analysed is ``let f = (params) { body };`` followed by a call of ``f``, which must
    be read exactly as the service reads the real function. So the parameters and the body are
    tokenized alone first and must each be balanced (the parameters without ``{ } ; |``,
    comments or defaults other than one string or number literal), and
    the wrapper must tokenize to exactly those tokens: no string, comment or bracket can cross
    from one part into the next. ``externaldata`` is accepted only as described in
    :func:`_published_externaldata`; everything else is the normal guard, with no tester
    verified, so a body that reads a restricted table or calls a saved function fails.

    Raises:
        ConfigurationError: The function is not verified. The message says why.
    """
    if not isinstance(params, str) or not isinstance(body, str):
        raise _reject("its parameters or body are missing or are not text.")
    param_tokens, body_tokens = tokenize(params), tokenize(body)
    if (
        any(t.is_p("{", "}", ";", "|") for t in param_tokens)
        or not _balanced(param_tokens)
        or not _balanced(body_tokens)
    ):
        raise _reject("its parameters or body have unbalanced brackets or a stray `{ } ; |`.")
    if any(kind == "comment" for kind, _ in _scan(params, strict=True)) or any(
        t.is_p("=")
        and not (
            k + 1 < len(param_tokens)
            and param_tokens[k + 1].kind in ("str", "num")
            and (k + 2 == len(param_tokens) or param_tokens[k + 2].is_p(","))
        )
        for k, t in enumerate(param_tokens)
    ):
        raise _reject(
            "its parameters have a comment or a default that is not one string or number literal."
        )
    names = {t.low for t in (*param_tokens, *body_tokens) if t.kind == "id"}
    if _TESTER_LET in names or _TESTER_LET in policy.tables or _TESTER_LET in policy.functions:
        raise _reject(f"its parameters or body use the reserved name `{_TESTER_LET}`.")
    head, mid, tail = f"let {_TESTER_LET} = (", ") {", f"}};\nprint 1 | invoke {_TESTER_LET}()"
    wrapper = tokenize(f"{head}{params}\n{mid}\n{body}\n{tail}")
    expected = [*tokenize(head), *param_tokens, *tokenize(mid), *body_tokens, *tokenize(tail)]
    if _shape(wrapper) != _shape(expected):
        raise _reject("its parameters and body are not read the same way inside the function.")
    _run_guard(_without_published_externaldata(wrapper), policy)


def _short_reason(exc: ConfigurationError) -> str:
    """The text of a guard rejection without its ``Cost guard:`` prefix and ``not sent`` suffix."""
    return str(exc).removeprefix("Cost guard: ").removesuffix(f" {_NOT_SENT}")


def _verify_testers(policy: TablePolicy, searches: dict[str, list[dict[str, Any]]]) -> TablePolicy:
    """Return ``policy`` with the ASIM tester saved functions verified or explained.

    ``searches`` maps the lower-case alias of each saved ASIM tester function to every saved
    search listed under it. A function is verified only if all of them are spelled exactly like
    the tester and pass :func:`_check_tester`. The body and parameters are never logged.
    """
    verified: set[str] = set()
    errors: dict[str, str] = {}
    for low, copies in searches.items():
        alias = policy.functions[low]
        try:
            for props in copies:
                if props["functionAlias"] != _TESTERS[low]:
                    raise _reject(f"the name must be spelled exactly {_TESTERS[low]!r}.")
                _check_tester(props.get("functionParameters"), props.get("query"), policy)
            verified.add(alias)
        except ConfigurationError as exc:
            errors[alias] = _short_reason(exc)
        except Exception as exc:  # fail closed: a function that cannot be analysed is unverified
            errors[alias] = "its body could not be analysed."
            logger.warning("ASIM tester analysis failed (%s)", type(exc).__name__)
        if alias not in verified:
            logger.info("Saved function %s is not a verified ASIM tester", _TESTERS[low])
    return replace(policy, verified_functions=frozenset(verified), tester_errors=errors)


# --- Fetching ----------------------------------------------------------------------------------


def _arm_client(credential: AzureCliCredential) -> PipelineClient:
    """Build a pipeline client for Azure Resource Manager (bearer token, retries, no logging)."""
    with dependency_call(logger, "ARM pipeline client creation", host=ARM_HOST):
        return PipelineClient(
            ARM_BASE_URL,
            policies=[
                RequestIdPolicy(),
                HeadersPolicy(),
                UserAgentPolicy(),
                RetryPolicy(retry_total=3),
                BearerTokenCredentialPolicy(credential, ARM_SCOPE),
            ],
        )


def _get_json(client: PipelineClient, url: str, deadline: float | None = None) -> dict[str, Any]:
    """GET ``url`` and return the JSON object, with timeouts. Raises on any non-200 answer.

    ``deadline`` is a ``time.monotonic()`` instant after which no request is started; the read
    timeout is capped to the time left.

    Only the method, host and path are logged, never the query string.
    """
    remaining = _CONNECT_TIMEOUT + _READ_TIMEOUT
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise QueryError(f"reading table plans took longer than {FETCH_DEADLINE_SECONDS:g}s")
    parts = urlsplit(url)
    with dependency_call(
        logger,
        "ARM request",
        level=logging.DEBUG,
        method="GET",
        host=parts.hostname,
        path=SafeText(redact(parts.path)),
    ) as call:
        response = client.send_request(
            HttpRequest("GET", url),
            connection_timeout=_CONNECT_TIMEOUT,
            read_timeout=min(_READ_TIMEOUT, remaining),
        )
        call["status"] = response.status_code
        if response.status_code != 200:
            error = QueryError(f"HTTP {response.status_code} from Azure Resource Manager")
            error.status_code = response.status_code  # lets get_policy tell sign-in failures apart
            raise error
        data = json.loads(response.content)
        if not isinstance(data, dict):
            raise QueryError("unexpected response from Azure Resource Manager (not a JSON object)")
    return data


def _check_next_link(link: str) -> str:
    """Return ``link`` if it points at Azure Resource Manager over https, else raise.

    The bearer token is attached to every request, so a ``nextLink`` must never lead elsewhere.
    """
    parts = urlsplit(link)
    if (
        parts.scheme != "https"
        or (parts.hostname or "").lower() != ARM_HOST
        or "@" in parts.netloc
        or parts.port not in (None, 443)
    ):
        raise QueryError("a nextLink points outside Azure Resource Manager")
    return link


def _get_all(
    client: PipelineClient,
    url: str,
    stats: dict[str, int] | None = None,
    deadline: float | None = None,
) -> list[Any]:
    """Return the ``value`` items of every page of a list call, following ``nextLink``.

    If ``stats`` is given, its ``"pages"`` count is increased by one for every page read.
    """
    items: list[Any] = []
    for _ in range(_MAX_PAGES):
        page = _get_json(client, url, deadline)
        if stats is not None:
            stats["pages"] = stats.get("pages", 0) + 1
        value = page.get("value")
        if not isinstance(value, list):
            raise QueryError("unexpected response from Azure Resource Manager (no 'value' list)")
        items.extend(value)
        next_link = page.get("nextLink")
        if not next_link:
            return items
        if not isinstance(next_link, str):
            raise QueryError("unexpected response from Azure Resource Manager ('nextLink')")
        url = _check_next_link(next_link)
    raise QueryError(f"more than {_MAX_PAGES} pages from Azure Resource Manager")


def _props(item: Any, what: str) -> dict[str, Any]:
    """Return ``item["properties"]`` or raise if ``item`` is not shaped like an ARM resource."""
    if not isinstance(item, dict):
        raise QueryError(f"unexpected {what} entry from Azure Resource Manager")
    props = item.get("properties", {})
    if not isinstance(props, dict):
        raise QueryError(f"unexpected {what} properties from Azure Resource Manager")
    return props


def _fetch_policy(
    resource_id: str, credential: AzureCliCredential, stats: dict[str, int] | None = None
) -> TablePolicy:
    """Read the workspace, its tables and its saved functions from ARM into a policy.

    ``stats`` receives the number of list pages read (see :func:`_get_all`). No request starts
    after :data:`FETCH_DEADLINE_SECONDS`; the fetch then fails with ``QueryError``.
    """
    deadline = time.monotonic() + FETCH_DEADLINE_SECONDS
    base = f"{ARM_BASE_URL}{resource_id}"
    with _arm_client(credential) as client:
        workspace = _get_json(client, f"{base}?api-version={WORKSPACE_API_VERSION}", deadline)
        tables = _get_all(
            client, f"{base}/tables?api-version={TABLES_API_VERSION}", stats, deadline
        )
        searches = _get_all(
            client,
            f"{base}/savedSearches?api-version={SAVED_SEARCHES_API_VERSION}",
            stats,
            deadline,
        )

    customer_id = _props(workspace, "workspace").get("customerId")
    if not isinstance(customer_id, str) or not customer_id:
        raise QueryError("the workspace has no customerId")

    table_map: dict[str, tuple[str, str]] = {}
    retention: dict[str, tuple[int | None, int | None]] = {}
    for item in tables:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name:
            raise QueryError("a table has no name")
        props = _props(item, "table")
        plan = props.get("plan")
        plan = plan if isinstance(plan, str) else ""
        old = table_map.get(name.lower())
        # A name listed twice keeps the stricter entry: anything but Analytics wins.
        if old is None or _is_analytics(old[1]):
            table_map[name.lower()] = (name, plan)
            retention[name.lower()] = (
                _days(props.get("retentionInDays")),
                _days(props.get("totalRetentionInDays")),
            )
    if not table_map:
        raise QueryError("the workspace reports no tables")

    functions: dict[str, str] = {}
    testers: dict[str, list[dict[str, Any]]] = {}
    for item in searches:
        props = _props(item, "saved search")
        alias = props.get("functionAlias")
        if isinstance(alias, str) and alias:
            functions[alias.lower()] = alias
            if alias.lower() in _TESTERS:
                testers.setdefault(alias.lower(), []).append(props)

    policy = TablePolicy(
        customer_id=customer_id, tables=table_map, functions=functions, retention=retention
    )
    return _verify_testers(policy, testers)


# --- Cache -------------------------------------------------------------------------------------

# Keys are (resource ID, tenant, signed-in account hash): a different account may lack read access.
_PolicyKey = tuple[str, str | None, str | None]
_cache: dict[_PolicyKey, tuple[float, TablePolicy]] = {}
_lock = threading.Lock()  # guards _cache, _key_locks and _generation
_key_locks: dict[_PolicyKey, threading.Lock] = {}  # one fetch at a time per workspace and account
# Recent fetch failures per workspace: (monotonic time, error type, message, cause). Callers
# queued behind a failed fetch re-raise it for FAILURE_TTL_SECONDS instead of repeating the
# fetch. Credential and sign-in failures are not kept (see _is_auth_failure).
_failures: dict[_PolicyKey, tuple[float, type[QueryError], str, BaseException | None]] = {}
_AUTH_STATUS = (401, 403)
_generation = 0  # bumped by clear_policy_cache so a fetch in flight is not stored after it


def clear_policy_cache() -> None:
    """Forget every cached table policy so the next query fetches it again."""
    global _generation
    with _lock:
        logger.debug("Clearing %d cached table policy(ies)", len(_cache))
        _cache.clear()
        _failures.clear()
        _generation += 1


def _is_auth_failure(exc: BaseException) -> bool:
    """Whether ``exc`` is a credential or sign-in failure (HTTP 401, 403) that a re-login fixes."""
    return isinstance(exc, CredentialUnavailableError | ClientAuthenticationError) or (
        getattr(exc, "status_code", None) in _AUTH_STATUS
    )


def _prune_failures(now: float) -> None:
    """Drop the expired remembered failures and the idle fetch locks of keys with no entry left.

    Call with ``_lock`` held.
    """
    for key in [k for k, failure in _failures.items() if now - failure[0] >= FAILURE_TTL_SECONDS]:
        del _failures[key]
        lock = _key_locks.get(key)
        if lock is not None and key not in _cache and not lock.locked():
            del _key_locks[key]


def _account_unchanged(account: str | None) -> bool:
    """Whether the signed-in account is still the known ``account`` (so a fetch may be stored)."""
    return account is not None and account_key() == account


def get_policy(
    resource_id: str,
    workspace_id: str | None,
    credential: AzureCliCredential,
    tenant_id: str | None = None,
) -> TablePolicy:
    """Return the verified table policy for a workspace, cached for five minutes.

    The cache is keyed by resource ID (case-insensitive), tenant and the signed-in Azure CLI
    account (see :func:`account_key`), because another account may lack read access. If the
    account is unknown the cache is neither read nor written, so every call fetches. An entry
    expires after :data:`CACHE_TTL_SECONDS`, counted from the start of the fetch. A table moved
    from Analytics to Basic can therefore still be treated as Analytics for up to that long
    (``clear_cache()`` drops it at once). A failed fetch is remembered for
    :data:`FAILURE_TTL_SECONDS`, so queued callers fail fast with the same error (its message
    says it was remembered, and it chains the original error), except a credential or sign-in
    failure (``CredentialUnavailableError``, ``ClientAuthenticationError``, HTTP 401 or 403),
    which is not, so a new ``az login`` is tried at once. The workspace's ``customerId`` is
    compared with ``workspace_id`` on every call, cached or not.

    Args:
        resource_id: ARM resource ID of the Log Analytics workspace (validated by the caller).
        workspace_id: The workspace GUID the query will be sent to, or None if it is sent to
            ``resource_id`` itself (a workspace URL through the ADX proxy), so they cannot differ.
        credential: Credential for ``https://management.azure.com/.default``.
        tenant_id: Tenant, used only as part of the cache key.

    Returns:
        The policy.

    Raises:
        ConfigurationError: The workspace behind ``resource_id`` has a different ID than
            ``workspace_id``.
        QueryError: The tiers could not be verified (network, authorisation or parse error).
            The query must not be sent. A network failure raises ``QueryConnectionError``.
    """
    account = account_key()
    key = (resource_id.lower(), tenant_id, account)
    workspace = mask_name(resource_id.rsplit("/", 1)[-1])  # not the subscription or group
    with _lock:
        key_lock = _key_locks.setdefault(key, threading.Lock())
    # Only callers for the same workspace wait for a fetch; _lock is never held across it.
    with key_lock:
        with _lock:
            cached = _cache.get(key) if account is not None else None
            failed = _failures.get(key) if account is not None else None
            generation = _generation
        if cached is not None and time.monotonic() - cached[0] < CACHE_TTL_SECONDS:
            logger.debug("Reusing cached table policy for workspace %s", workspace)
            policy = cached[1]
        elif failed is not None and time.monotonic() - failed[0] < FAILURE_TTL_SECONDS:
            logger.debug("Reusing recent table policy failure for workspace %s", workspace)
            raise failed[1](
                f"{failed[2]} (This error was remembered from a failed lookup less than "
                f"{FAILURE_TTL_SECONDS:g} s ago; clear_cache() retries at once.)"
            ) from failed[3]
        else:
            logger.info("Reading table plans and functions for workspace %s", workspace)
            logger.debug("Reading table plans from ARM resource_id=%s", resource_id)
            stats = {"pages": 0}
            fetched = time.monotonic()
            try:
                with dependency_call(logger, "ARM table policy fetch", workspace=workspace) as call:
                    policy = _fetch_policy(resource_id, credential, stats)
                    call["pages"] = stats["pages"]
                    call["tables"] = len(policy.tables)
                    call["not_analytics"] = sum(
                        1 for _, plan in policy.tables.values() if not _is_analytics(plan)
                    )
                    call["functions"] = len(policy.functions)
            except Exception as exc:
                is_network = isinstance(
                    exc, ServiceRequestError | ServiceResponseError
                ) or is_network_error(exc)
                known = is_network or isinstance(exc, QueryError | AzureError | ValueError)
                if not known:
                    log_unexpected(logger, "reading table plans", exc)
                error = QueryConnectionError if is_network else QueryError
                detail = describe_network_error(exc) if is_network else describe_exception(exc)
                report = (
                    ""
                    if known
                    else " This error is unexpected; its traceback is chained: please report it."
                )
                failure = error(
                    "Could not verify Sentinel table tiers "
                    f"({detail}), so the query was not sent. "
                    "Check `az login` and read access to the workspace's tables and saved "
                    f"searches.{report}"
                )
                if not known:
                    mark_failure_logged(failure)
                with _lock:
                    now = time.monotonic()
                    _prune_failures(now)
                    if (
                        generation == _generation
                        and _account_unchanged(account)
                        and not _is_auth_failure(exc)
                    ):
                        _failures[key] = (now, type(failure), str(failure), exc)
                raise failure from exc
            unchanged = _account_unchanged(account)
            policy = replace(policy, fetched_at=fetched, account=account if unchanged else None)
            with _lock:
                if generation == _generation and unchanged:
                    _cache[key] = (fetched, policy)  # not cleared or re-signed-in while fetching
    if workspace_id is not None and policy.customer_id.lower() != workspace_id.lower():
        raise ConfigurationError(
            f"$SENTINEL_WORKSPACE_ID ({mask_id(workspace_id)}) does not match the workspace "
            "behind $SENTINEL_SUBSCRIPTION_ID / $SENTINEL_RESOURCE_GROUP / "
            f"$SENTINEL_WORKSPACE_NAME (customerId {mask_id(policy.customer_id)}). They must "
            "name the same workspace. The query was not sent."
        )
    return policy


# --- Query analysis ----------------------------------------------------------------------------


def check_sentinel_query(kql: str, policy: TablePolicy) -> None:
    """Raise unless ``kql`` can only read Analytics-plan tables of the workspace.

    Rejected, with a message naming the culprit and the cost reason:

    * forbidden constructs: ``search``, ``find``, ``table()``, ``workspace()``, ``app()``,
      ``resource()``, ``adx()``, ``arg()``, ``cluster()``, ``database()``, ``external_table()``,
      ``externaldata`` and ``evaluate`` plugins that read external data;
    * ``union`` with a wildcard operand (``union *``, ``union Sec*``);
    * any identifier anywhere that is the name of a table not on the Analytics plan or of a saved
      function, except the target of ``| invoke ASimSchemaTester(...)`` or
      ``| invoke ASimDataTester(...)`` (no argument or one string) when the saved function
      passes the same analysis itself (see :func:`_check_tester`);
    * any tabular data source that is not a ``let``-bound name or an Analytics table: the start
      of each statement, the right-hand side of ``let``, ``union`` / ``join`` / ``lookup``
      operands, the first name inside ``(`` or ``{`` when followed by ``|``, ``)`` or ``}``
      (subqueries, ``materialize()``, ``toscalar()``, ``view()``) and ``evaluate`` lookup tables.
      A lone name in parentheses is exempt only where it certainly is a scalar (``where (a)``,
      ``x == (a)``, ``extend r = (a) / 2``, an argument of a built-in function), and an argument
      of a `let` function only for a parameter declared with a scalar type; a restricted name
      is rejected in either case by the identifier rule above;
    * a ``let`` function named like a keyword or operator (``let take = (...) { ... }``), a
      ``let`` or parameter named ``dynamic``, ``datetime`` or ``guid``, and a call of a ``view``
      that is not written ``view (...) { ... }`` or of an alias of a function;
    * a name bound by a ``let`` inside ``( )`` or ``[ ]`` and used after the bracket closes, or
      bound by ``as`` anywhere but the ``| as name`` operator;
    * text that cannot be tokenized with certainty, unbalanced brackets, an empty query, or a
      query with no tabular statement.

    ``print``, ``datatable``, ``range`` and ordinary plugins such as ``bag_unpack`` are allowed.

    Args:
        kql: The KQL query.
        policy: The workspace's verified table policy.

    Raises:
        ConfigurationError: The query is rejected. It is not sent.
    """
    tokens = tokenize(kql)
    _run_guard(tokens, policy)
    # Names come from the policy (the workspace's schema), never from the query text.
    names = sorted(policy.tables[low][0] for low in _tables_read(tokens, policy))
    shown = ", ".join(names[:_LOGGED_TABLES]) + (
        f" and {len(names) - _LOGGED_TABLES} more" if len(names) > _LOGGED_TABLES else ""
    )
    logger.info("Cost guard passed: the query reads Analytics tables [%s]", shown)


def _run_guard(tokens: list[Token], policy: TablePolicy) -> None:
    """Raise ConfigurationError unless ``tokens`` pass the forbidden-construct and name rules."""
    found = forbidden_construct(tokens, adx=False)
    if found:
        raise _reject(
            f"{found} is not allowed: it can read Basic, Auxiliary or Sentinel data lake "
            f"tables or other services, and {_REASON}."
        )
    _Analyzer(tokens, policy).run()


def _tables_read(tokens: list[Token], policy: TablePolicy) -> set[str]:
    """Lower-case names of the workspace tables that appear as identifiers in ``tokens``."""
    return {t.low for t in tokens if t.kind == "id" and t.low in policy.tables}


def tables_read(kql: str, policy: TablePolicy) -> set[str]:
    """Lower-case names of the workspace tables ``kql`` mentions."""
    return _tables_read(tokenize(kql), policy)


# --- One check per batch -----------------------------------------------------------------------


@dataclass
class _BatchCheck:
    """The query of a running batch and the workspaces it has passed the cost guard for."""

    kql: str
    head: re.Pattern[str]
    # (workspace, account) -> monotonic time its table policy was fetched when the guard last passed
    passed: dict[tuple, float] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def is_window(self, kql: str) -> bool:
        """Whether ``kql`` is the batch's query behind a window prefix that ``head`` matches."""
        cut = len(kql) - len(self.kql)
        return cut >= 0 and kql[cut:] == self.kql and self.head.fullmatch(kql[:cut]) is not None


_batch: contextvars.ContextVar[_BatchCheck | None] = contextvars.ContextVar(
    "security_notebook_tools_batch_check", default=None
)


@contextlib.contextmanager
def batch_check(kql: str, head: re.Pattern[str]) -> Iterator[None]:
    """Run the cost guard once for all the windows of a batch while the block runs.

    A window's query is ``prefix + kql``, where the prefix is text the batch generates and only
    its literal values change from window to window, so one check decides for every window. The
    first window sent checks as usual (see :func:`batch_checked`); later ones whose text is
    ``kql`` behind a prefix that ``head`` matches in full are not checked again. Any other text
    is checked as usual. Worker threads see the scope if they run in a copy of this context.

    Args:
        kql: The user's query, without the window prefix.
        head: Matches exactly the prefixes the batch generates; it must allow nothing that could
            change what the query reads (only the literal values may vary).

    Yields:
        None.
    """
    token = _batch.set(_BatchCheck(kql, head))
    try:
        yield
    finally:
        _batch.reset(token)


def _batch_key(
    resource_id: str, workspace_id: str | None, tenant_id: str | None, account: str | None
) -> tuple:
    """The workspace and account a batch's check holds for (like :func:`get_policy`'s key).

    The account is None when it is unknown, and then no pass is recorded or found.
    """
    return (resource_id.lower(), workspace_id and workspace_id.lower(), tenant_id, account)


def batch_checked(
    kql: str, resource_id: str, workspace_id: str | None, tenant_id: str | None
) -> bool:
    """Whether ``kql`` is a window of the running batch that already passed for this workspace.

    True means the cost guard may be skipped for ``kql``. Outside :func:`batch_check`, or for
    text that is not one of the batch's windows, it is always false. The pass also lapses once
    the table policy it was based on is :data:`CACHE_TTL_SECONDS` old, so a table moved to a
    billed plan during a long batch is noticed: the next window then runs the full guard again.
    """
    scope = _batch.get()
    if scope is None or not scope.is_window(kql):
        return False
    key = _batch_key(resource_id, workspace_id, tenant_id, account_key())
    if key[-1] is None:
        return False
    with scope.lock:
        since = scope.passed.get(key)
        if since is not None and not 0 <= time.monotonic() - since < CACHE_TTL_SECONDS:
            del scope.passed[key]  # expired (or a clock that went backwards): check again
            since = None
    done = since is not None
    if done:
        logger.debug("Cost guard already passed for this batch's query; window not checked again")
    return done


def note_batch_checked(
    kql: str,
    resource_id: str,
    workspace_id: str | None,
    tenant_id: str | None,
    policy: TablePolicy,
) -> None:
    """Record that ``kql`` passed the cost guard, so the batch's other windows skip it.

    Call it only after :func:`check_sentinel_query` passed for ``kql`` against ``policy``, the
    value :func:`get_policy` returned for the check. Does nothing outside :func:`batch_check` or
    for text that is not one of the batch's windows. The pass is dated from when ``policy`` was
    fetched (``policy.fetched_at``, now if it carries none), not from the shared cache, so a
    concurrent refresh or ``clear_cache()`` cannot extend it: it never outlives the policy it
    was checked against by more than :data:`CACHE_TTL_SECONDS` in total. The pass is recorded
    for ``policy.account``, the account read before the check, never for the one signed in when
    the check ended; with no such account nothing is recorded.
    """
    scope = _batch.get()
    if scope is None or not scope.is_window(kql):
        return
    key = _batch_key(resource_id, workspace_id, tenant_id, policy.account)
    if key[-1] is not None:
        now = time.monotonic()
        stamp = policy.fetched_at
        fetched = min(now, stamp) if isinstance(stamp, float) else now
        with scope.lock:
            scope.passed[key] = fetched


def retention_notice(
    kql: str, policy: TablePolicy, start: datetime, now: datetime
) -> tuple[str, list[str]] | None:
    """Describe the tables whose Analytics retention ends after ``start``, or ``None``.

    Args:
        kql: The KQL query (only used to find the tables it mentions).
        policy: The workspace's table policy.
        start: The start of the queried time range (timezone-aware). Within
            :data:`RETENTION_GRACE` of a retention limit it is not reported.
        now: The current time (timezone-aware).

    Returns:
        ``(message, table names)`` for the tables, named as the workspace spells them, with a
        known retention that ``start`` reaches beyond; ``None`` if there are none.
    """
    sentences: list[str] = []
    names: list[str] = []
    for low in sorted(tables_read(kql, policy)):
        analytics, total = policy.retention.get(low, (None, None))
        if analytics is None or start >= now - timedelta(days=analytics) - RETENTION_GRACE:
            continue
        name = policy.tables[low][0]
        cutoff = (now - timedelta(days=analytics)).date()
        longer = total is not None and total > analytics
        kept = f"{name} keeps {analytics} days in Analytics" + (
            f" ({total} in total)" if longer and total is not None else ""
        )
        if longer and total is not None:
            sentence = (
                f"{kept}: rows before {cutoff} are in long-term retention / the Sentinel data "
                "lake, which these queries cannot read, so that part of the range returns no rows."
            )
            gone = (now - timedelta(days=total)).date()
            if start < now - timedelta(days=total) - RETENTION_GRACE:
                sentence += f" Rows before {gone} are gone entirely."
        else:
            sentence = (
                f"{kept}: rows before {cutoff} are no longer available, so that part of the "
                "range returns no rows."
            )
        sentences.append(sentence)
        names.append(name)
    return (" ".join(sentences), names) if sentences else None


def _reject(message: str) -> ConfigurationError:
    """Build the error for a rejected query, with the common prefix and suffix."""
    return ConfigurationError(f"Cost guard: {message} {_NOT_SENT}")


class _Analyzer:
    """One pass over the tokens enforcing rules (b) and (c) of :func:`check_sentinel_query`."""

    def __init__(self, tokens: list[Token], policy: TablePolicy) -> None:
        self.t = tokens
        self.policy = policy
        # Names bound with `let` or as function parameters, one set per bracket group: `( )` and
        # `[ ]` groups and `{ }` bodies (innermost last). A name is visible in its own scope and
        # the ones inside it, so a `let` inside `( )` is not seen after the `)`. A function
        # defined with `let f = (...) { ... }` also adds the marker "f(": only those can be called.
        # A name bound to a `view` without parameters or to an alias of a function gets "f!" and
        # cannot be called.
        self.scopes: list[set[str]] = [set()]
        # The parameters of the functions bound in each scope (parallel to `scopes`): name ->
        # [(kind, has a default)], kind being "scalar", "table" or "other".
        self.sigs: list[dict[str, list[tuple[str, bool]]]] = [{}]
        self.as_names: list[tuple[int, str]] = []  # (bracket depth, name) from `| as name`
        self.stack: list[tuple[str, str]] = []  # open brackets: (char, kind)
        # `let` statements awaiting their `;`: (bracket depth, scope, name, marker, parameters). The
        # marker is "(" for a function (then the parameters are known), "!" for a view without
        # parameters or an alias of a function, "" for anything else.
        self.lets: list[tuple[int, int, str, str, list[tuple[str, bool]] | None]] = []
        self.noncall: set[int] = set()  # identifiers before "(" that are not function calls
        self.call_opens: set[int] = set()  # "(" of function calls (see `open_bracket`)
        self.plugins: set[int] = set()  # evaluate plugin names (checked against ALLOWED_PLUGINS)
        self.verified: set[int] = set()  # `invoke` targets that are verified saved functions
        self.pattern: set[int] = set()  # "(" of graph-match patterns: not sub-queries
        self.has_body = False
        # `arg("").Table` expressions (Azure Resource Graph, free): start index -> table index
        self.arg_sources = {
            i: end for i in range(len(tokens)) if (end := arg_source_end(tokens, i)) is not None
        }

    # -- helpers --

    def tok(self, i: int) -> Token | None:
        return self.t[i] if 0 <= i < len(self.t) else None

    def p(self, i: int, *chars: str) -> bool:
        t = self.tok(i)
        return t is not None and t.is_p(*chars)

    def is_bound(self, name: str) -> bool:
        """True if ``name`` is a `let` name, a parameter or an `as` name in scope here."""
        return any(name in scope for scope in self.scopes) or any(
            name == n for _, n in self.as_names
        )

    def match(self, i: int) -> int:
        """Index of the bracket closing the one at ``i``."""
        depth = 0
        for j in range(i, len(self.t)):
            if self.t[j].is_p("(", "[", "{"):
                depth += 1
            elif self.t[j].is_p(")", "]", "}"):
                depth -= 1
                if depth == 0:
                    return j
        raise _reject("unbalanced brackets; the query cannot be analysed safely.")

    # -- names --

    def check_name(self, t: Token) -> None:
        """Reject restricted tables and functions, unknown names; accept bound/Analytics."""
        low = t.low
        entry = self.policy.tables.get(low)
        if entry is not None and not _is_analytics(entry[1]):
            plan = entry[1] or "unknown"
            raise _reject(
                f"table {entry[0]!r} is on the {plan} plan; only Analytics-plan tables can be "
                f"queried because {_REASON}."
            )
        self.check_unverified(t)
        if low in self.policy.functions:
            raise _reject(
                f"{self.policy.functions[low]!r} is a saved function or parser in this "
                "workspace. Functions are blocked because they can read tables whose plan "
                f"cannot be verified, and {_REASON}. Query the underlying Analytics tables "
                "instead."
            )
        if self.is_bound(t.text):
            return
        if entry is not None:  # an Analytics table: table names are case-sensitive
            if entry[0] == t.text:
                return
            raise _reject(
                f"{t.text!r} does not match the case of the Analytics table {entry[0]!r}. "
                f"Table names are case-sensitive, so a different spelling might not be that "
                f"table; use {entry[0]!r}."
            )
        raise _reject(
            f"{t.text!r} is not a let-bound name or a known Analytics-plan table of this "
            f"workspace. Unknown names are rejected because they might resolve to data that "
            f"bills per GB scanned ({_REASON})."
        )

    def check_unverified(self, t: Token) -> None:
        """Explain why a saved ASIM tester function named by ``t`` cannot be invoked."""
        alias = self.policy.functions.get(t.low)
        reason = self.policy.tester_errors.get(alias) if alias else None
        if reason is not None:
            raise _reject(
                f"{alias!r} is a saved function that reads data the cost guard cannot verify: "
                f"{reason}"
            )

    def has_marker(self, name: str, marker: str) -> bool:
        """True if ``name + marker`` is recorded in a scope that is still open."""
        return any(name + marker in scope for scope in self.scopes)

    def is_function(self, name: str) -> bool:
        """True if ``name`` was defined as a function with `let` and is still in scope."""
        return self.has_marker(name, "(")

    def forbidden_name(self, t: Token) -> None:
        """Rule (b): a non-Analytics table or function name is rejected wherever it appears."""
        entry = self.policy.tables.get(t.low)
        restricted = entry is not None and not _is_analytics(entry[1])
        if restricted or t.low in self.policy.functions:
            self.check_name(t)

    def check_source(self, j: int, *, allow_scalar: bool = False) -> None:
        """Rule (c): the token at ``j`` is in a tabular source position."""
        t = self.tok(j)
        if t is None:
            return
        if t.kind == "id":
            if t.is_kw(*_SOURCE_KEYWORDS) or j in self.arg_sources:
                return
            self.check_name(t)
        elif t.is_p("(") or (allow_scalar and (t.kind in ("num", "str") or t.is_p("-", "+"))):
            return  # a nested "(" is checked by the bracket rule when it is reached
        else:
            raise _reject(
                f"cannot tell what data source {t.text!r} is; the query cannot be analysed safely."
            )

    def check_operand(self, j: int) -> None:
        """Rule (c) for the operand at ``j``: the first name inside any leading "(" is the source.

        ``union withsource=hash((U))`` looks like a call of ``hash`` but is a parameter and the
        operand ``(U)``, so the bracket rule, which exempts a lone name in a scalar position,
        is not relied on here.
        """
        while self.p(j, "("):
            self.reject_list(j)
            j += 1
        self.check_source(j)

    def reject_list(self, i: int) -> None:
        """Reject a "(" at ``i`` that holds a comma list of operands, as in ``((T), U)``.

        Commas after the first pipe belong to an operator (``(T | project a, b)``), and a
        source keyword such as ``print`` starts an expression that may hold commas.
        """
        first = self.tok(i + 1)
        if first is not None and first.is_kw(*_SOURCE_KEYWORDS):
            return
        for m in self.depth0(i + 1, self.match(i)):
            if self.t[m].is_p("|"):
                return
            if self.t[m].is_p(","):
                raise _reject("an operand with several expressions is ambiguous.")

    def check_call(self, i: int, t: Token) -> None:
        """Every ``name(`` must be a built-in KQL function, a keyword or a `let` function.

        A keyword, an operator name or a plugin name followed by "(" is exempt only while nothing
        in the query binds that name: a `let` name, parameter or `as` name spelled like one is a
        call, not the keyword. A bound name that is not a function this analysis recognises
        (`let f = (...) { ... }`) is rejected, even when it is spelled like a built-in function.
        """
        bound = self.is_bound(t.text)
        if not bound and (
            i in self.noncall
            or i in self.plugins
            or t.is_kw(*_PAREN_KEYWORDS)
            or i in self.arg_sources  # arg("").Table: a source, not a function call
        ):
            return
        if t.quoted:
            raise _reject(f"a call through the escaped name ['{t.text}'] cannot be analysed.")
        if self.has_marker(t.text, "!"):
            raise _reject(
                f"{t.text}() calls a `view` or an alias of a function, which cannot be analysed "
                f"(it might read tables whose plan cannot be verified: {_REASON}). Call the "
                "function defined with `let f = (...) { ... }` directly."
            )
        if self.is_function(t.text):
            self.check_bare_arguments(i)
            return
        if bound:
            raise _reject(
                f"{t.text}() calls a name bound by `let`, a parameter or `as` that is not a "
                f"function defined as `let {t.text} = (...) {{ ... }}`, so what it reads cannot "
                f"be analysed ({_REASON})."
            )
        if is_builtin_call(t.text):
            return
        raise _reject(
            f"{t.text}() is not a built-in KQL function or a function defined with `let` in "
            "this query. Other functions (saved functions, the built-in Sentinel parsers "
            "such as _Im_* and _ASim_*, _GetWatchlist) are rejected because they can read "
            f"tables whose plan cannot be verified, and {_REASON}. If this is a scalar "
            "function that is missing from the built-in list, it is rejected too (fail closed)."
        )

    def check_bare_arguments(self, i: int) -> None:
        """Arguments of a `let` function: a leading name must be let-bound or an Analytics table.

        For every top-level argument, an optional ``name =`` is skipped and then an identifier
        that is not a call is checked as a table source, whatever follows it. The one exception
        is an argument for a parameter declared with a scalar type (``s:string``): it is a
        value, never a table, so a column may stand there. That needs a certain mapping from
        arguments to parameters: the function is a `let` function with a known signature, no
        argument is named, and there are no more arguments than parameters (those left out need a
        default). After ``invoke`` the piped table takes the first parameter. Otherwise, and for
        parameters of a table or unknown type, every argument is checked. A restricted name is
        rejected anywhere regardless (see :meth:`forbidden_name`).
        """
        ranges = self.split_commas(i + 1)
        named = [
            self.t[a].kind == "id" and self.p(a + 1, "=") and not self.p(a + 2, "=")
            for a, _ in ranges
        ]
        kinds = None if any(named) else self.argument_kinds(i, len(ranges))
        for n, (a, b) in enumerate(ranges):
            j = a + 2 if named[n] else a
            arg = self.tok(j)
            is_name = j < b and arg is not None and arg.kind == "id"
            if kinds is not None and kinds[n] == "scalar" and not self.piped(a, b):
                continue
            if is_name and not self.p(j + 1, "(") and not arg.is_kw(*_LITERALS):
                self.check_source(j)

    def split_commas(self, open_i: int) -> list[tuple[int, int]]:
        """Token ranges ``[a, b)`` of the top-level items of the ``(`` at ``open_i``."""
        close = self.match(open_i)
        if close == open_i + 1:
            return []
        out, start, depth = [], open_i + 1, 0
        for k in range(open_i + 1, close + 1):
            tk = self.t[k]
            if tk.is_p("(", "[", "{"):
                depth += 1
            elif tk.is_p(")", "]", "}"):
                depth -= 1
            if (depth == 0 and tk.is_p(",")) or k == close:
                out.append((start, k))
                start = k + 1
        return out

    def piped(self, a: int, b: int) -> bool:
        """True if tokens ``[a, b)`` hold a pipe outside brackets (a tabular expression)."""
        return any(self.t[m].is_p("|") for m in self.depth0(a, b))

    def argument_kinds(self, i: int, count: int) -> list[str] | None:
        """The parameter kinds that ``count`` arguments of the call at ``i`` map to, or None."""
        params = self.function_params(self.t[i].text)
        if params is None:
            return None
        prev = self.tok(i - 1)
        if prev is not None and prev.is_p("."):  # a member, not the function
            return None
        skip = 1 if prev is not None and prev.is_kw("invoke") else 0
        if skip + count > len(params) or not all(d for _, d in params[skip + count :]):
            return None
        return [kind for kind, _ in params[skip : skip + count]]

    def function_params(self, name: str) -> list[tuple[str, bool]] | None:
        """The parameters of the `let` function ``name`` in scope, or None if not certain."""
        for scope, sigs in zip(reversed(self.scopes), reversed(self.sigs), strict=True):
            if name + "(" in scope:
                return sigs.get(name)
            if name in scope:  # shadowed by a name that is not a function
                return None
        return None

    def signature(self, open_i: int) -> list[tuple[str, bool]]:
        """The parameters of the function whose ``(`` is at ``open_i``: (kind, has a default).

        A parameter is ``name:type`` or ``name:(schema)``, optionally ``= default``. The kind is
        "scalar" for a scalar type, "table" for a schema and "other" for anything else.
        """
        return [self.parameter(a, b) for a, b in self.split_commas(open_i)]

    def parameter(self, a: int, b: int) -> tuple[str, bool]:
        """Classify the parameter in tokens ``[a, b)`` (see :meth:`signature`)."""
        default = any(self.t[m].is_p("=") for m in self.depth0(a, b))
        name, colon, typ = self.tok(a), self.tok(a + 1), self.tok(a + 2)
        if name is None or name.kind != "id" or colon is None or not colon.is_p(":") or typ is None:
            return "other", default
        if typ.is_p("("):
            kind, end = "table", self.match(a + 2) + 1
        elif typ.kind == "id" and not typ.quoted and typ.text in _SCALAR_TYPES:
            kind, end = "scalar", a + 3
        else:
            return "other", default
        if end == b or (self.p(end, "=") and end + 1 < b):
            return kind, default
        return "other", default  # something else after the type: not understood

    def statement_start(self, j: int, *, top: bool) -> None:
        t = self.tok(j)
        if t is None or t.is_p(";", ")", "}", "]"):
            return
        if t.is_kw(*_SKIP_STATEMENTS):
            return
        if top:
            self.has_body = True
        self.check_source(j, allow_scalar=True)

    # -- main loop --

    def run(self) -> None:
        if not self.t:
            raise _reject("the query is empty.")
        self.statement_start(0, top=True)
        for i, t in enumerate(self.t):
            if t.kind == "id":
                if i in self.verified:  # set by do_invoke, which ran at the earlier `invoke`
                    continue
                self.forbidden_name(t)
                prev = self.tok(i - 1)
                if self.p(i + 1, "("):
                    self.check_call(i, t)
                if not t.quoted and not (prev is not None and prev.is_p(".")):
                    self.keyword(i, t)
            elif t.is_p("(", "[", "{"):
                self.open_bracket(i, t)
            elif t.is_p(")", "]", "}"):
                self.close_bracket(t)
            elif t.is_p("|"):
                self.check_operator(i + 1)
            elif t.is_p(";"):
                self.commit_lets()
                depth = len(self.stack)
                self.as_names = [x for x in self.as_names if x[0] < depth]
                if not (self.stack and self.stack[-1][1] == "nostmt"):
                    self.statement_start(i + 1, top=not self.stack)
        if self.stack:
            raise _reject("unbalanced brackets; the query cannot be analysed safely.")
        self.commit_lets()
        if not self.has_body:
            raise _reject(
                "the query has no tabular statement, only definitions. End it with a "
                "statement that uses them, such as `MyTable` or `print d`."
            )

    def commit_lets(self) -> None:
        """Bind the names of `let` statements that end here (at this bracket depth or deeper)."""
        depth = len(self.stack)
        for d, scope, name, marker, params in self.lets:
            if d >= depth:
                self.scopes[scope].add(name)
                self.sigs[scope].pop(name, None)
                if marker:
                    self.scopes[scope].add(name + marker)
                if params is not None:
                    self.sigs[scope][name] = params
        self.lets = [x for x in self.lets if x[0] < depth]

    def open_bracket(self, i: int, t: Token) -> None:
        prev = self.tok(i - 1)
        kind = "group"
        if t.text == "(" and prev is not None and prev.kind == "id" and (i - 1) not in self.noncall:
            if prev.is_kw("declare") or (prev.is_kw("with") and self.clause_operator(i) == "scan"):
                kind = "nostmt"  # `scan ... with (step a: ...; step b: ...)`
            elif self.is_bound(prev.text) or not prev.is_kw(*_TABULAR_ARG_CALLS, *_PAREN_KEYWORDS):
                kind = "call"
                self.call_opens.add(i)
        # every group has its own scope, so a `let` inside it is not visible after the closer
        self.scopes.append(set())
        self.sigs.append({})
        if t.text == "{" and prev is not None and prev.is_p(")"):
            self.bind_params(self.matching_open(i - 1), i - 1)
        self.stack.append((t.text, kind))
        if t.text == "[":
            return
        if t.text == "(" and self.is_list_operand(i):
            self.check_list(i)
        first, second = self.tok(i + 1), self.tok(i + 2)
        if i in self.pattern:
            return
        if first is not None and first.is_p("[") and kind == "group":
            raise _reject(
                "cannot tell what data source '[' is; the query cannot be analysed safely."
            )
        if first is None or first.kind != "id" or first.is_kw(*_LITERALS, *_OPERATOR_WORDS):
            return
        if second is None:
            return
        follows = ("|",) if kind == "call" else ("|", ")", "}", ";", ".", "[")
        if second.is_p(*follows):
            if (
                kind == "group"
                and second.is_p(")", ".", "[")
                and not self.piped(i + 1, self.match(i))
                and self.scalar_group(i)
            ):
                return  # `(Bytes) / 2`: a column; a restricted name was rejected by its own rule
            self.check_source(i + 1)

    def is_list_operand(self, i: int) -> bool:
        """Whether the "(" at ``i`` follows ``in``, ``!in``, ``in~``, ``!in~``, ``has_any`` ..."""
        j = i - 1
        if self.p(j, "~"):
            j -= 1
        prev = self.tok(j)
        return prev is not None and prev.kind == "id" and prev.low in _LIST_OPERATORS

    def check_list(self, i: int) -> None:
        """Check every element of ``x in (a, b, ...)``, not only the first.

        A list that starts with a tabular expression (``in (T | project a, b)``) is one
        expression and is covered by the bracket rule. Otherwise every element that starts with
        a name must be let-bound or an Analytics table, and a pipe in any element is rejected.
        """
        close = self.match(i)
        spots = [m for m in self.depth0(i + 1, close) if self.t[m].is_p(",", "|")]
        if not spots or self.t[spots[0]].is_p("|"):
            return
        if any(self.t[m].is_p("|") for m in spots):
            raise _reject(
                "a list of values with a tabular expression after the first element is ambiguous "
                "and cannot be analysed safely."
            )
        self.check_bare_arguments(i - 1)

    def scalar_group(self, i: int) -> bool:
        """True if the ``(`` at ``i`` certainly opens a scalar expression, not a sub-query.

        That is the case after a comparison or arithmetic operator (``a == (b)``, ``a + (b)``),
        after a word that takes a scalar (``where (a)``, ``and (a)``, ``by (a)``), after the ``=``
        of a column assigned in ``extend``, ``project`` or ``summarize``, and as an argument of a
        built-in function or inside another scalar group. Everything else is treated as a
        possible sub-query: statement and `let` starts, ``union`` / ``join`` / ``lookup``
        operands, ``in`` / ``!in`` / ``in~`` / ``!in~`` / ``has_any`` / ``has_all``,
        ``toscalar`` / ``materialize`` / ``view``, arguments of `let` functions and any word or
        punctuation not named here.
        """
        prev = self.tok(i - 1)
        before = self.tok(i - 2)
        if prev is None or self.p(self.match(i) + 1, "("):  # `(f)(x)` might be a call
            return False
        if prev.kind == "id":
            return not prev.quoted and prev.text in _SCALAR_WORDS and not self.is_bound(prev.text)
        if prev.is_p("+", "-", "*", "/", "%", "<", ">"):
            return True
        if prev.is_p("="):  # `==`, `!=`, `<=`, `>=`, or the `=` of an assignment
            if before is not None and before.is_p("=", "!", "<", ">"):
                return True
            return self.clause_operator(i - 1) in _ASSIGNING_OPERATORS
        if prev.is_p("~"):  # `=~` and `!~`, but not `in~`
            return before is not None and before.is_p("=", "!")
        if prev.is_p(",", "("):
            opener = self.enclosing_open(i)
            if opener is None or not self.p(opener, "("):
                return False
            if self.piped(opener + 1, self.match(opener)):  # `((a) | count)`: a sub-query
                return False
            callee = self.tok(opener - 1)
            builtin = (
                opener in self.call_opens
                and callee is not None
                and callee.kind == "id"
                and not callee.quoted
                and is_builtin_call(callee.text)
                and not self.is_function(callee.text)
            )
            return builtin or self.scalar_group(opener)
        return False

    def clause_operator(self, i: int) -> str | None:
        """The operator after the last pipe before token ``i`` at the same depth, if certain."""
        depth = 0
        for j in range(i - 1, -1, -1):
            tk = self.t[j]
            if tk.is_p(")", "]", "}"):
                depth += 1
            elif tk.is_p("(", "[", "{"):
                if depth == 0:
                    return None
                depth -= 1
            elif depth == 0 and tk.is_p("|"):
                op = self.tok(j + 1)
                return op.text if op is not None and op.kind == "id" and not op.quoted else None
            elif depth == 0 and tk.is_p(";"):
                return None
        return None

    def enclosing_open(self, i: int) -> int | None:
        """Index of the bracket that is open at token ``i``, or None at the top level."""
        depth = 0
        for j in range(i - 1, -1, -1):
            if self.t[j].is_p(")", "]", "}"):
                depth += 1
            elif self.t[j].is_p("(", "[", "{"):
                if depth == 0:
                    return j
                depth -= 1
        return None

    @staticmethod
    def reserved(name: Token) -> None:
        """Refuse to bind a name that the tokenizer reads as a literal (see _LITERAL_WORDS)."""
        if name.text in _LITERAL_WORDS:
            raise _reject(
                f"{name.text!r} cannot be used as the name of a `let` or a parameter: it is read "
                "as a literal, so the query cannot be analysed safely."
            )

    def matching_open(self, close: int) -> int:
        depth = 0
        for j in range(close, -1, -1):
            if self.t[j].is_p(")", "]", "}"):
                depth += 1
            elif self.t[j].is_p("(", "[", "{"):
                depth -= 1
                if depth == 0:
                    return j
        raise _reject("unbalanced brackets; the query cannot be analysed safely.")

    def bind_params(self, open_i: int, close_i: int) -> None:
        """Bind ``name:`` parameters of ``(a:int, t:(x:string)) { ... }`` in the body's scope."""
        depth = 0
        for j in range(open_i, close_i + 1):
            if self.t[j].is_p("(", "[", "{"):
                depth += 1
            elif self.t[j].is_p(")", "]", "}"):
                depth -= 1
            elif depth == 1 and self.t[j].kind == "id" and self.p(j + 1, ":"):
                self.reserved(self.t[j])
                self.scopes[-1].add(self.t[j].text)

    def close_bracket(self, t: Token) -> None:
        wanted = {")": "(", "]": "[", "}": "{"}[t.text]
        if not self.stack or self.stack[-1][0] != wanted:
            raise _reject("unbalanced brackets; the query cannot be analysed safely.")
        self.stack.pop()
        depth = len(self.stack)
        self.as_names = [x for x in self.as_names if x[0] <= depth]
        self.scopes.pop()  # the names `let` bound inside the group go with it
        self.sigs.pop()
        self.lets = [x for x in self.lets if x[1] < len(self.scopes)]

    # -- keywords --

    def keyword(self, i: int, t: Token) -> None:
        """Handle words with their own syntax. Exact lower case only: `Union` is just a name."""
        word = t.text
        if word == "let":
            self.do_let(i)
        elif word == "union":
            self.do_union(i)
        elif word in ("join", "lookup"):
            self.do_join(i)
        elif word == "evaluate":
            self.do_evaluate(i)
        elif word == "invoke":
            self.do_invoke(i)
        elif word == "as" and self.p(i - 1, "|"):
            # Only the `| as name` operator binds a name. Other `as` (`parse-kv ... as (...)`,
            # `graph-to-table nodes as N`) names an output column or result, not a table.
            # The only parameter is `hint.materialized=true`, so its value is never a call and
            # must not be exempted from the call check (`hint.x=_Im_Dns() t` is rejected).
            j, _ = skip_params(self.t, i + 1)
            name = self.tok(j)
            if name is not None and name.kind == "id":
                self.as_names.append((len(self.stack), name.text))

    def do_let(self, i: int) -> None:
        name, eq = self.tok(i + 1), self.tok(i + 2)
        if name is None or name.kind != "id" or eq is None or not eq.is_p("="):
            raise _reject("a `let` statement could not be parsed.")
        self.reserved(name)
        j = i + 3
        t = self.tok(j)
        if t is None:
            raise _reject("a `let` statement has no value.")
        marker = ""
        params = None
        open_i = j + 1 if t.is_kw("view") and self.p(j + 1, "(") else j  # `view (x:int) { ... }`
        if self.p(open_i, "(") and self.p(self.match(open_i) + 1, "{"):
            marker, params = "(", self.signature(open_i)
        elif t.is_kw("view") or (
            t.kind == "id"
            and not self.p(j + 1, "(")
            and (self.is_function(t.text) or self.has_marker(t.text, "!"))
        ):
            marker = "!"
        if marker and name.text in _RESERVED_WORDS:
            raise _reject(
                f"the function `{name.text}` is named like a KQL keyword or operator, which could "
                f"hide what its calls read ({_REASON}). Rename the function."
            )
        self.lets.append((len(self.stack), len(self.scopes) - 1, name.text, marker, params))
        if t.kind == "id" and self.p(j + 1, "("):
            return  # a call: checked as one when the main loop reaches it
        if t.is_kw(*_LITERALS):
            return
        self.check_source(j, allow_scalar=True)

    def operand_params(self, i: int) -> int:
        """Skip ``kind=...`` / ``hint.x=...`` parameters after operator ``i``; return the index."""
        j, values = skip_params(self.t, i + 1)
        self.noncall |= self.plain_values(values)
        return j

    def plain_values(self, values: set[int]) -> set[int]:
        """The parameter values that are words, not calls.

        A value followed by "(" is the operand's bracket (``kind=inner (T)``) when a space
        separates them. Without one it is a call (``kind=keep(T, X)``), checked like any other,
        unless it is a join kind.
        """
        return {
            v
            for v in values
            if not self.p(v + 1, "(") or self.t[v + 1].spaced or self.t[v].low in _JOIN_KINDS
        }

    def do_union(self, i: int) -> None:
        j = self.operand_params(i)
        while True:
            t = self.tok(j)
            if t is None:
                raise _reject("`union` has no operands.")
            if t.is_p("*"):
                raise _reject(self._wildcard(""))
            if t.is_p("("):
                close = self.match(j)
                self.check_operand(j + 1)
                depth = 0
                for k in range(j, close):
                    depth += self.t[k].is_p("(", "[", "{") - self.t[k].is_p(")", "]", "}")
                    if depth == 1 and self.t[k].is_p(","):
                        raise _reject("a `union` operand with several expressions is ambiguous.")
                j = close + 1
            elif t.kind == "id":
                if self.p(j + 1, "*"):
                    raise _reject(self._wildcard(t.text))
                self.check_source(j)
                if j in self.arg_sources:
                    j = self.arg_sources[j]  # skip to the table name
                j += 1
                if self.p(j, "("):
                    j = self.match(j) + 1  # a call of a let-bound function
                elif self.p(j, "."):
                    raise _reject("a dotted `union` operand is ambiguous.")
            else:
                raise _reject(f"cannot tell what `union` operand {t.text!r} is.")
            if self.p(j, ","):
                j += 1
                continue
            break
        end = self.tok(j)
        if end is not None and not end.is_p("|", ";", ")", "}"):
            raise _reject(f"cannot parse the `union` operands (unexpected {end.text!r}).")

    @staticmethod
    def _wildcard(prefix: str) -> str:
        return (
            f"`union` with a wildcard ({prefix}*) is not allowed: it matches tables of every "
            f"plan, and {_REASON}. Name the Analytics tables explicitly."
        )

    def do_join(self, i: int) -> None:
        j = self.operand_params(i)
        t = self.tok(j)
        if t is None:
            raise _reject(f"`{self.t[i].text}` has no operand.")
        if t.is_p("("):
            self.check_operand(j)
        elif t.kind == "id":
            self.check_source(j)
        else:
            raise _reject(f"cannot tell what `{self.t[i].text}` operand {t.text!r} is.")

    def do_evaluate(self, i: int) -> None:
        j = self.operand_params(i)
        plugin = self.tok(j)
        if plugin is None or plugin.kind != "id":
            raise _reject("`evaluate` is not followed by a plugin name.")
        if plugin.low in BLOCKED_PLUGINS:
            raise _reject(
                f"the `{plugin.low}` plugin is not allowed: it reads external data or calls "
                f"other services, and {_REASON}."
            )
        if plugin.quoted or plugin.text not in ALLOWED_PLUGINS:
            raise _reject(
                f"the `{plugin.text}` plugin is not on the list of plugins known to read only "
                f"their input, so it is rejected ({_REASON})."
            )
        self.plugins.add(j)
        if plugin.text in _LOOKUP_PLUGINS and self.p(j + 1, "("):
            self.check_operand(j + 2)

    def do_invoke(self, i: int) -> None:
        target = self.tok(i + 1)
        if self.is_verified_call(i):
            self.verified.add(i + 1)
            return
        if target is None or target.kind != "id" or not self.is_function(target.text):
            if target is not None and target.kind == "id":
                self.check_unverified(target)
            raise _reject(
                f"the target of `invoke` ({target.text if target else 'none'}) must be a function "
                "defined with `let` in this query (other functions can read tables whose plan "
                f"cannot be verified: {_REASON})."
            )

    def is_verified_call(self, i: int) -> bool:
        """True for ``| invoke Alias()`` or ``| invoke Alias('text')`` at the ``invoke`` at ``i``.

        ``Alias`` must be a verified saved function (see :attr:`TablePolicy.verified_functions`),
        written exactly and not bound in the query. Any other argument or form is not accepted.
        """
        alias, arg = self.tok(i + 1), self.tok(i + 3)
        if alias is None or alias.kind != "id" or alias.quoted:
            return False
        if alias.text not in self.policy.verified_functions:
            return False
        if not (self.p(i - 1, "|") and self.p(i + 2, "(")):
            return False
        if alias.low in self.policy.tables or self.is_bound(alias.text):
            return False
        close = i + 4 if arg is not None and arg.kind == "str" and arg.raw[:1] in "'\"" else i + 3
        return self.p(close, ")") and (
            self.tok(close + 1) is None or self.p(close + 1, "|", ";", ")", "}")
        )

    # -- operators --

    def operator_at(self, j: int) -> tuple[str, int] | None:
        """The longest allowed operator name starting at ``j`` and the index after it."""
        t = self.tok(j)
        if t is None or t.kind != "id" or t.quoted:
            return None
        parts, ends, k = [t.text], [j + 1], j + 1
        while self.p(k, "-") and (n := self.tok(k + 1)) is not None:
            # `project-keep` is one operator only without spaces: `project - keep(x)` is a
            # `project` of a call.
            if n.kind != "id" or n.quoted or self.t[k].spaced or n.spaced:
                break
            parts.append(n.text)
            k += 2
            ends.append(k)
        for count in range(len(parts), 0, -1):
            name = "-".join(parts[:count])
            if name in _OPERATORS:
                return name, ends[count - 1]
        return None

    def check_operator(self, j: int) -> None:
        """The token after a pipe must be an allowed tabular operator; model its operands."""
        found = self.operator_at(j)
        if found is None:
            t = self.tok(j)
            shown = t.text if t is not None else "end of query"
            raise _reject(
                f"{shown!r} after a pipe is not a tabular operator the cost guard knows to be "
                "safe, so it is rejected (operators such as graph-merge, search, find and "
                f"macro-expand can read other data, and {_REASON})."
            )
        self.dispatch_operator(*found, j)

    def dispatch_operator(self, name: str, k: int, j: int) -> None:
        """Model the tabular operands of operator ``name`` (token ``j``, operands from ``k``)."""
        if self.p(k, "("):
            self.noncall.add(k - 1)  # `graph-match (a)-[e]->(b)`, `mv-expand (x)` ...
        if name == "partition":
            self.do_partition(k)
        elif name == "fork":
            self.do_fork(k)
        elif name == "facet":
            self.do_facet(k)
        elif name in ("mv-apply", "mvapply"):
            self.do_mv_apply(k)
        elif name == "make-graph":
            self.do_make_graph(k)
        elif name in ("graph-match", "graph-shortest-paths"):
            self.do_graph_match(k)

    def check_branch_start(self, j: int) -> None:
        """The first token of a sub-query without its own source: an operator or a table."""
        while self.p(j, "("):  # `partition by c ((U))`: see check_operand
            self.reject_list(j)
            j += 1
        t = self.tok(j)
        if t is None or t.is_p(")", "}"):
            return
        found = self.operator_at(j)
        if found is not None:
            self.dispatch_operator(*found, j)
        else:
            self.check_source(j)

    def clause_end(self, k: int) -> int:
        """Index of the pipe, `;` or closing bracket that ends the clause starting at ``k``."""
        depth = 0
        for m in range(k, len(self.t)):
            tk = self.t[m]
            if tk.is_p("(", "[", "{"):
                depth += 1
            elif tk.is_p(")", "]", "}"):
                depth -= 1
                if depth < 0:
                    return m
            elif depth == 0 and tk.is_p("|", ";"):
                return m
        return len(self.t)

    def depth0(self, start: int, end: int) -> list[int]:
        """Indices in ``[start, end)`` that are not inside brackets."""
        depth, out = 0, []
        for m in range(start, end):
            tk = self.t[m]
            if tk.is_p(")", "]", "}"):
                depth -= 1
            if depth == 0:
                out.append(m)
            if tk.is_p("(", "[", "{"):
                depth += 1
        return out

    def do_partition(self, k: int) -> None:
        """``partition [hints] by col ( sub-query )``; the column is not a function call."""
        m, values = skip_params(self.t, k)
        col = self.tok(m + 1)
        by = self.tok(m)
        if by is None or by.text != "by" or col is None or col.kind != "id" or col.quoted:
            raise _reject("cannot parse `partition`: expected `by <column>` and a sub-query.")
        if not self.p(m + 2, "(", "{"):
            raise _reject("cannot parse `partition`: expected `by <column>` and a sub-query.")
        close = self.match(m + 2)
        after = self.tok(close + 1)
        if after is not None and not after.is_p("|", ";", ")", "}"):
            raise _reject("cannot parse `partition`: unexpected text after the sub-query.")
        if self.p(m + 3, ")", "}"):
            raise _reject("cannot parse `partition`: the sub-query is empty.")
        self.noncall |= self.plain_values(values)
        self.noncall.add(m + 1)
        self.check_branch_start(m + 3)

    def do_fork(self, k: int) -> None:
        """Check ``fork [name =] ( sub-query ) [name =] ( sub-query ) ...``."""
        j = k
        while True:
            if self.tok(j) is not None and self.t[j].kind == "id" and self.p(j + 1, "="):
                j += 2
            if not self.p(j, "("):
                raise _reject("cannot parse `fork`: expected a parenthesised sub-query.")
            self.check_branch_start(j + 1)
            j = self.match(j) + 1
            nxt = self.tok(j)
            if nxt is not None and (nxt.is_p("(") or (nxt.kind == "id" and self.p(j + 1, "="))):
                continue
            return

    def do_facet(self, k: int) -> None:
        """``facet by col[, col] with ( sub-query ) ...``: every `with` opens a sub-query."""
        for m in self.depth0(k, self.clause_end(k)):
            if self.t[m].is_kw("with"):
                if not self.p(m + 1, "("):
                    raise _reject("cannot parse `facet`: expected `with ( sub-query )`.")
                self.check_branch_start(m + 2)

    def do_mv_apply(self, k: int) -> None:
        """Check ``mv-apply [x =] expr on ( sub-query )``."""
        for m in self.depth0(k, self.clause_end(k)):
            if self.t[m].is_kw("on") and self.p(m + 1, "("):
                self.check_branch_start(m + 2)
                return
        raise _reject("cannot parse `mv-apply`: expected `on ( sub-query )`.")

    def do_make_graph(self, k: int) -> None:
        """``make-graph a --> b with Nodes on id, Nodes2 on id``: every table is a source."""
        end = self.clause_end(k)
        spots = self.depth0(k, end)
        withs = [m for m in spots if self.t[m].is_kw("with")]
        if not withs:
            return
        start = withs[0] + 1
        for m in [*[x for x in spots if x > withs[0] and self.t[x].is_p(",")], end]:
            if self.tok(start) is None or start >= m:
                raise _reject("cannot parse `make-graph`: expected `<table> on <column>`.")
            self.check_operand(start)
            start = m + 1

    def do_graph_match(self, k: int) -> None:
        """Check ``graph-match`` and ``graph-shortest-paths`` patterns ``(a)-[e]->(b)``.

        The patterns are not sub-queries, so their parentheses are not table positions.
        """
        m, _ = skip_params(self.t, k)
        for x in self.depth0(m, self.clause_end(m)):
            tk = self.t[x]
            if tk.is_kw("where", "project"):
                return
            if tk.is_p("("):
                self.pattern.add(x)
