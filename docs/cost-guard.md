# Security and cost guard

## Security

- **Authentication** is only via the Azure CLI (`az login`). The package stores no secrets.
- **ADX is read-only.** Only a single `.show` management command is accepted, and every request
  is sent with the server-enforced `request_readonly` option.
- **ADX cannot reach the Sentinel data lake or the Log Analytics proxy** (both bill per GB
  scanned) except through the cost guard. The cluster URI must be a Kusto cluster or the URL of
  one workspace (see [api.md](api.md#environment-variables)). The client cannot see functions
  stored in the ADX database, so for a stored function that calls `cluster()`, add an ADX callout
  policy on the cluster that denies the data lake and proxy hosts.
- **`.env` is trusted input.** VS Code loads it into the kernel. It sets `ADX_CLUSTER_URI`, and
  can also set `HTTPS_PROXY`, `REQUESTS_CA_BUNDLE` / `SSL_CERT_FILE` and `PATH` (which `az` runs
  from). Any cluster on a Microsoft Kusto domain (such as `*.kusto.windows.net`) is accepted,
  including one in another tenant, and would receive the query and a Kusto access token. Review
  `.env`, check the cluster host, and never use a `.env` from an untrusted source.
- **Supply chain.** Pin the install to a full commit SHA; see
  [notebook-setup.md](notebook-setup.md#install-variants).

## Cost guard

Basic, Auxiliary and Sentinel data lake tables bill per GB scanned, and the Log Analytics query
API cannot refuse them. So every `target="sentinel"` query, and every `target="adx"` query sent
to a workspace URL, may only read tables on the **Analytics** plan. The check runs on your
machine before the query is sent. It fails closed: a query it cannot verify is rejected, and
nothing is sent. The same applies if the table plans cannot be read.

The error says why. If a query is rejected:

- Name Analytics-plan tables directly, with their exact case, and avoid `search`, `find`,
  `union *`, other workspaces or clusters, saved functions and the built-in Sentinel parsers.
  Define helpers with `let` in the query instead. Two exceptions are allowed: Azure Resource
  Graph as `arg("").<table>`, which is free, and the ASIM testers (`ASimSchemaTester`,
  `ASimDataTester`) when their saved body passes the check.
- Rewrite the query to avoid the construct the error names; it may be harmless but unverifiable
  (see Limits).
- If a table plan was just changed, call `clear_cache()` to read the plans again (they are cached
  for 5 minutes).

Setup: your identity needs `Microsoft.OperationalInsights/workspaces/tables/read` and
`.../savedSearches/read` on the workspace (for example Log Analytics Reader), and
`SENTINEL_SUBSCRIPTION_ID`, `SENTINEL_RESOURCE_GROUP` and `SENTINEL_WORKSPACE_NAME` must name the
workspace of `SENTINEL_WORKSPACE_ID`.

## Limits

This is a best-effort text check, not a KQL parser, and not a guarantee.

- It can reject harmless KQL, such as a column named like a non-Analytics table, a saved
  function or a keyword, or a scalar function or operator it does not know.
- It can miss a table moved to another plan within the 5-minute cache window, graph-match
  patterns, or rare literal forms the service reads differently.
- For a server-enforced guarantee, use an identity with table-level RBAC limited to the Analytics
  tables and no Sentinel data lake roles, and set Azure budget alerts on the Basic, Auxiliary and
  data lake meters.
- For ADX, add a callout policy denying the data lake and proxy hosts.
