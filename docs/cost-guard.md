# Security and cost guard

What the package refuses to do, and what it trusts.

## Security

- **Authentication** is only via the Azure CLI (`az login`). The package stores no secrets;
  tokens come from the Azure CLI.
- **ADX is read-only.** Only a single `.show` management command is accepted, and every request
  is sent with the server-enforced `request_readonly` option.
- **ADX cannot reach the Sentinel data lake or the Log Analytics proxy** (both bill per GB
  scanned) except through the cost guard: the cluster URI must be a Kusto cluster, or the URL of
  one workspace (see [api.md](api.md#environment-variables)), whose queries pass the guard.
  `cluster()`, `external_table()`, `externaldata`, data-reading `evaluate` plugins and ADX text
  that cannot be analysed with certainty are rejected before any request is made. The client
  cannot see functions stored in the ADX database, so for a stored function that calls
  `cluster()`, add an ADX callout policy on the cluster that denies the data lake and proxy
  hosts.
- **Configuration is validated** on every call; an invalid value raises `ConfigurationError`.
- **Every call is logged** to `notebooks.log`, redacted, with KQL as a fingerprint rather than
  text. Keep the file out of version control. See [logging.md](logging.md).
- **Output is escaped.** `display_dataframe` and `display_dataframe_by` HTML-escape values and
  headers, because telemetry can control them.
- **Partial results are marked** with `df.attrs["partial"]`. Check it before relying on counts,
  or use `raise_on_partial=True`.
- **`.env` is trusted input.** VS Code loads it into the kernel (`python.envFile`). It sets
  `ADX_CLUSTER_URI`, and can also set `HTTPS_PROXY`, `REQUESTS_CA_BUNDLE` / `SSL_CERT_FILE` and
  `PATH` (which `az` runs from). The cluster check only requires a Microsoft Kusto domain (such as
  `*.kusto.windows.net`), so any cluster on those domains, including one in another tenant, is
  accepted and would receive the query and a Kusto access token. Review `.env`, check the cluster
  host, and never use a `.env` from an untrusted source.
- **Notebook outputs are data.** See [Notebook outputs](logging.md#notebook-outputs).
- **The result cache is kept per signed-in account.** See [Caching](api.md#caching).
- **Supply chain.** Install pinned to a full commit SHA (see the [README](../README.md#install)).

## Cost guard

Basic, Auxiliary and Sentinel data lake tables bill per GB scanned, and the Log Analytics query
API cannot refuse them. So every `target="sentinel"` query, and every `target="adx"` query sent
to a workspace URL, may only read tables on the **Analytics** plan. The check runs client-side
before the query is sent: the workspace's table plans and saved functions are read from Azure
Resource Manager and the KQL is analysed against them.

It refuses a query that:

- reads a table that is not on the Analytics plan (or whose plan is unknown), or whose name is
  spelled in another case;
- uses `search`, `find`, `union *`, saved functions or the built-in Sentinel parsers
  (`_Im_*`, `_ASim_*`, `_GetWatchlist()`), or a function that is not a KQL built-in or defined
  with `let`;
- uses an operator or `evaluate` plugin it does not know to read only its input (for example
  `sql_request`, `http_request`, `python`);
- reads another workspace, cluster or database (`workspace()`, `cluster()`, `database()`,
  `app()`, `resource()`, `adx()`, `table()`, `external_table()`, `externaldata`). The one
  exception is Azure Resource Graph as `arg("").<table>`, which is free;
- contains text it cannot analyse with certainty (unterminated strings, control characters,
  unbalanced brackets and the like).

The error says why the query was rejected, and nothing is sent. If the table plans cannot be
read, the query is not sent either: there is no fallback to "allow". Plans are cached for 5
minutes per workspace and account; `clear_cache()` forces a new read.

Your identity needs `Microsoft.OperationalInsights/workspaces/tables/read` and
`.../savedSearches/read` on the workspace (for example Log Analytics Reader), and
`SENTINEL_SUBSCRIPTION_ID`, `SENTINEL_RESOURCE_GROUP` and `SENTINEL_WORKSPACE_NAME` must name the
workspace of `SENTINEL_WORKSPACE_ID`.

## Limits

This is a guard, not a guarantee. It is a tokenizer-based text check, not a KQL parser.
It can reject harmless KQL (a column named like a non-Analytics table or a saved function; a
column named `search`, `find`, `join`, `lookup` or `union`; `x in (SomeColumn)` (use
`x in (dynamic([...]))` or a `let`-bound name); a column or key spelled as an escaped name in a
name position; a column passed to a tabular parameter of a `let` function; a scalar
function missing from the built-in list; a tabular operator not on the allowlist; a table name in the wrong case; ASIM parsers and `_GetWatchlist()`), and could miss a
construct it does not know of: a table created or moved to another plan during the 5-minute
cache, a name used only as an argument of an ordinary built-in call, graph-match patterns (not modelled as sources), or a difference between its
tokenizer and the service's lexer in rare literal forms. For a server-enforced guarantee use an
identity with table-level RBAC limited to the Analytics tables and no Sentinel data lake roles,
and set Azure budget alerts on the Basic, Auxiliary and data lake meters. For ADX, whose stored
functions the client cannot see, add a callout policy denying the data lake and proxy hosts.
