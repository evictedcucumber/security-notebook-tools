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
- **`.env` is trusted input.** VS Code loads it into the kernel (`python.envFile`). It sets
  `ADX_CLUSTER_URI`, and can also set `HTTPS_PROXY`, `REQUESTS_CA_BUNDLE` / `SSL_CERT_FILE` and
  `PATH` (which `az` runs from). The cluster check only requires a Microsoft Kusto domain (such as
  `*.kusto.windows.net`), so any cluster on those domains, including one in another tenant, is
  accepted and would receive the query and a Kusto access token. Review `.env`, check the cluster
  host, and never use a `.env` from an untrusted source.
- **Supply chain.** Install pinned to a full commit SHA (see the [README](../README.md#install)).

## Cost guard

Basic, Auxiliary and Sentinel data lake tables bill per GB scanned, and the Log Analytics query
API cannot refuse them. So every `target="sentinel"` query, and every `target="adx"` query sent
to a workspace URL, may only read tables on the **Analytics** plan. The check runs client-side
before the query is sent: the workspace's table plans and saved functions are read from Azure
Resource Manager and the KQL is analysed against them.

It refuses a query that:

- reads a table that is not on the Analytics plan (or whose plan is unknown), or spells a table
  name in another case;
- uses `search`, `find`, `union *` (or a wildcard such as `union (Sec*)`), or an operator,
  function or `evaluate` plugin it cannot show to read only its input (for example
  `sql_request`, `http_request`, `python`);
- calls a function other than a built-in KQL function or one defined with `let` in the query:
  saved functions, the built-in Sentinel parsers (`_Im_*`, `_ASim_*`, `_GetWatchlist()`), a `view`
  or an alias of a function, a parameter or other name that is not a `let` function, and
  `invoke` of anything but a `let` function.
  The one exception is the ASIM testers (`ASimSchemaTester`, `ASimDataTester`), which may be
  invoked when the saved function's own body passes the guard; its `externaldata` may read only
  `https://raw.githubusercontent.com/` and `https://www.iana.org/`;
- reads another workspace, cluster or database (`workspace()`, `cluster()`, `database()`,
  `app()`, `resource()`, `adx()`, `table()`, `external_table()`, `externaldata`). The one
  exception is Azure Resource Graph as `arg("").<table>`, which is free;
- contains text it cannot analyse with certainty (such as unterminated strings or unbalanced
  brackets).

The error says why, and nothing is sent. If the table plans cannot be read, the query is not
sent either. Plans are cached for 5 minutes; a failed read is remembered for 10 seconds (not a
sign-in failure, which is retried at once). `clear_cache()` forces a new read in both cases.

Your identity needs `Microsoft.OperationalInsights/workspaces/tables/read` and
`.../savedSearches/read` on the workspace (for example Log Analytics Reader), and
`SENTINEL_SUBSCRIPTION_ID`, `SENTINEL_RESOURCE_GROUP` and `SENTINEL_WORKSPACE_NAME` must name the
workspace of `SENTINEL_WORKSPACE_ID`.

## Limits

This is a best-effort text check, not a KQL parser, and not a guarantee.

- It can reject harmless KQL: a column named like a non-Analytics table, a saved function or a
  keyword (`search`, `find`, `join`, `lookup`, `union`); `x in (SomeColumn)` (use
  `x in (dynamic([...]))` or a `let`-bound name); a scalar function or tabular operator it does
  not know.
- It can miss a table created or moved to another plan during the 5-minute cache (a table switched
  to Basic in that window is still treated as Analytics), graph-match patterns, or rare literal
  forms the service reads differently.
- For a server-enforced guarantee, use an identity with table-level RBAC limited to the Analytics
  tables and no Sentinel data lake roles, and set Azure budget alerts on the Basic, Auxiliary and
  data lake meters.
- For ADX, whose stored functions the client cannot see, add a callout policy denying the data
  lake and proxy hosts.
