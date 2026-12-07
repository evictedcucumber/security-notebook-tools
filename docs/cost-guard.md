# Security and cost guard

What the package refuses to do, and what it trusts.

## Security

- **Authentication** is only via the Azure CLI (`az login`). The package stores no secrets;
  tokens are cached by the Azure CLI and `azure-identity` in memory.
- **ADX is read-only.** Only a single `.show` management command is accepted: a second
  statement (`;` or a new command) or a command hidden behind a leading comment raises
  `ConfigurationError` before any request. Every ADX request is also sent with the
  server-enforced `request_readonly` option, which callers cannot turn off.
- **Sentinel** queries use the Log Analytics query API, which is read-only, and pass the cost
  guard described [below](#cost-guard).
- **ADX cannot reach the Sentinel data lake, and reaches Log Analytics only through the cost
  guard.** The cluster URI host must be a Kusto cluster domain (`*.kusto.windows.net`,
  `*.kusto.fabric.microsoft.com`,
  `*.kusto.azuresynapse.net`, the US government, China and other sovereign-cloud Kusto domains;
  the list is taken from `azure-kusto-data`'s trusted endpoints). The Sentinel data lake
  (`*.securityplatform.microsoft.com`) and the Log Analytics / Application Insights / Azure
  Monitor ADX proxy (`ade.loganalytics.io`, `ade.applicationinsights.io`, `adx.*`) are rejected,
  with one exception: the URL of a single workspace on `adx.monitor.azure.com` or
  `ade.loganalytics.io` (see [the workspace URL](api.md#environment-variables)).
  Every query on it passes the cost guard, which reads plans from `management.azure.com`, so
  sovereign-cloud proxies and URLs for a whole subscription or resource group stay rejected.
  ADX queries and `.show` commands using `cluster()`, `external_table()`, `externaldata`, calls
  through escaped names (`['cluster'](...)`) or data-reading `evaluate` plugins (`sql_request`,
  `http_request`, `python`, `r`, `ai_*` ...) are rejected before any request is made, as is ADX
  text that cannot be tokenized with certainty (an unterminated string, control characters, or
  non-ASCII characters outside strings and comments). The client cannot see functions stored in
  the ADX database, so a stored function that calls `cluster()` is not caught: for that, add an
  ADX callout policy on the cluster that denies the data lake and proxy hosts.
- **Configuration is validated** on every call: workspace ID must be a GUID, workspace resource
  ID a strict `/subscriptions/<GUID>/resourceGroups/<group>/providers/Microsoft.OperationalInsights/workspaces/<name>`
  ID, tenant ID a GUID or domain name, cluster URI a plain `https://<host>` URI (no user info, port other than 443,
  path, query or fragment; the one path allowed is that of a workspace URL), and the database name
  non-blank without control characters.
- **Every call is logged.** INFO and above always go to `notebooks.log`, redacted, with KQL as a
  fingerprint rather than text (see [logging.md](logging.md)). Keep the file out of version control.
- **Output is escaped.** `display_dataframe` and `display_dataframe_by` HTML-escape cell values,
  headings, column headers (all `MultiIndex` levels), index labels and index and column names, because telemetry can control
  them (for example a value that becomes a header through `pivot_dataframe`). `notebooks.log`
  shows control and bidirectional override characters as escapes, and is set to 0600.
- **Partial results are marked.** Every frame has `df.attrs["partial"]`, and batch frames have
  `attrs["partial_windows"]`; `merge_dataframe`, `pivot_dataframe` and `transpose_dataframe` carry them on. Check them
  before relying on counts, or use `raise_on_partial=True`.
- **`.env` is trusted input.** VS Code loads it into the kernel (`python.envFile`). It sets
  `ADX_CLUSTER_URI`, and can also set `HTTPS_PROXY`, `REQUESTS_CA_BUNDLE` / `SSL_CERT_FILE` and
  `PATH` (which `az` runs from). The cluster check only requires a Microsoft Kusto domain (such as
  `*.kusto.windows.net`), so any cluster on those domains, including one in another tenant, is
  accepted and would receive the query and a Kusto access token. Review `.env`, check the cluster
  host, and never use a `.env` from an untrusted source.
- **Notebook outputs are data.** See [Notebook outputs](logging.md#notebook-outputs).
- **The result cache ignores who is signed in.** See [Caching](api.md#caching).
- **Supply chain.** Install pinned to a full commit SHA rather than a tag (tags can be moved, and
  an unpinned install takes whatever `main` is). The package's runtime dependencies are capped
  below their next major version, and a notebook project resolves them itself within those
  ranges. `uv.lock` in this repository pins only this repository's development environment
  (hashes included); use `uv sync --locked` there.

## Cost guard

The guard applies to every `target="sentinel"` query and to every `target="adx"` query sent to a
workspace URL.

**Allowed:** Analytics tables (exact case); `let`-bound names; `join`, `lookup` and `union` of Analytics tables
(named explicitly); subqueries over them; `print`, `datatable`, `range`; the built-in KQL
scalar, aggregate and window functions (`ago`, `tostring`, `count`, `dcount`, `arg_max`,
`row_number`, the `array_*`, `bag_*`, `set_*`, `series_*`, `geo_*`, `ipv4_*`, `datetime_*`,
`parse_*`, `format_*`, `url_*` families, listed by exact name ...); functions you define with `let f = (...) { ... }`;
and ordinary `evaluate` plugins such as `bag_unpack`, `pivot` and `narrow`. Names that appear
only inside string literals or comments are ignored.

Unquoted `datetime(2026-01-01T00:00:00Z)` and `guid(...)` literals are accepted and analysed like
the quoted forms. Also read as literals, not names: `h"..."`, `h'...'` and `h@"..."` strings,
even as a `let` value; a single string in square brackets that is an array element in
`dynamic(["C:\\Windows"])`, a `datatable` row or an index (`Props['key']`); a lone name in
parentheses in a scalar expression (`extend r = (Bytes) / 2`, `where (IsAdmin)`), which counts
as the bare name; and a column passed to a scalar parameter of a `let` function
(`let norm = (s:string) { tolower(s) }; T | extend u = norm(UserPrincipalName)`).
`let f = view (x:int) { ... }` works like a function `let`, and its body is checked. A nested
`(` ends a `dynamic(...)` literal, so `['T']` in `dynamic([(['T'] | count)])` is a table name.

**How it works.** Basic, Auxiliary and Sentinel data lake tables bill per GB scanned, and the Log
Analytics query API cannot refuse them, so a Sentinel query may only read tables on the **Analytics** plan
(Defender XDR tables streamed into the workspace count when they are on that plan). The check
runs client-side before the query is sent, in `exec_query` and in the Sentinel client:

1. The workspace, its tables (with their plan) and its saved functions are read from Azure
   Resource Manager for the workspace named by `SENTINEL_SUBSCRIPTION_ID`,
   `SENTINEL_RESOURCE_GROUP` and `SENTINEL_WORKSPACE_NAME`, using the Azure CLI credential
   (needs `Microsoft.OperationalInsights/workspaces/tables/read` and `.../savedSearches/read`,
   for example Log Analytics Reader). The workspace's `customerId` must equal
   `SENTINEL_WORKSPACE_ID`. The reads have a 60 second deadline in total. The result is cached for 5 minutes per workspace, tenant and
   signed-in account (not at all if the account is unknown). A failed read is remembered for 10
   seconds, except a sign-in failure; the repeated error says so, and `clear_cache()` retries at
   once.
   `exec_batch_query` does this, and the analysis below, once per batch rather than per window,
   until the table plans it used are 5 minutes old; the next window then checks again.
2. If that fails for any reason the query is not sent (`QueryError`: the tiers could not be
   verified). There is no fallback to "allow".
3. The KQL is tokenized (comments and string literals are ignored) and rejected if it contains:
   - `search`, `find`, `table()`, `workspace()`, `app()`, `resource()`, `adx()`, `arg()`,
     `cluster()`, `database()`, `external_table()`, `externaldata`, a call through an escaped
     name (`['table']('x')`), or the `evaluate` plugins `sql_request`, `cosmosdb_sql_request`,
     `http_request`, `http_request_post`, `mysql_request`, `postgresql_request`,
     `azure_digital_twins_query_request`, `infer_storage_schema`, `ai_embeddings`,
     `ai_chat_completion`, `ai_chat_completion_prompt`, `python`, `r`, or any plugin not known
     to read only its input;
   - `union` with a wildcard operand (`union *`, `union Sec*`);
   - any identifier, anywhere, equal to a table that is not on the Analytics plan (a missing
     plan counts as not Analytics) or to a saved function alias (the one exception is the
     target of `| invoke ASimSchemaTester(...)` or `| invoke ASimDataTester(...)`, below);
   - **an operator after a pipe that is not on the allowlist** of tabular operators:
     `where`/`filter`, `project`, `project-away`, `project-keep`, `project-rename`,
     `project-reorder`, `extend`, `summarize`, `count`, `take`/`limit`, `top`, `top-nested`,
     `top-hitters`, `sort`/`order`, `distinct`, `join`, `lookup`, `union`, `mv-expand`,
     `mv-apply`, `parse`, `parse-where`, `parse-kv`, `evaluate`, `render`, `sample`,
     `sample-distinct`, `serialize`, `as`, `getschema`, `invoke`, `make-series`, `make-graph`,
     `graph-match`, `graph-to-table`, `graph-shortest-paths`, `graph-mark-components`,
     `partition`, `fork`, `facet`, `scan`, `reduce`, `consume`. Hyphenated names are one
     operator. Others (`graph-merge`, `macro-expand`, ...) are rejected. The tabular operands of
     `join`, `lookup`, `union`, `invoke`, `evaluate`, `make-graph` (every `with` table), `fork`,
     `facet`, `partition` and `mv-apply` are checked as sources;
   - **a call `name(...)` where `name` is not a built-in KQL scalar, aggregate or window
     function and not a function defined with `let f = (...) { ... }` that is in scope.** This
     rejects saved functions and the built-in Sentinel parsers (`_Im_*`, `_ASim_*`, which are
     not saved searches) and `_GetWatchlist()`. The target of `invoke` must be a `let`
     function, except the two ASIM testers described below; a lone name passed to a tabular
     parameter of one must be `let`-bound or an Analytics table (a column may be passed to a
     scalar parameter such as `(s:string)`, unless the call uses named arguments, has too many
     or too few arguments, or the function was redefined or shadowed). A call to a name bound by
     `let`, a parameter or `as` is rejected unless that name is a `let` function, even if it is also a built-in name (`let min = 1; print min(2, 3)`);
   - an `invoke` of the ASIM tester functions unless it is exactly `| invoke ASimSchemaTester()`
     or `| invoke ASimDataTester()`, each with no argument or one plain string literal. The
     name must be spelled as shown and not bound by `let`, a parameter or `as`. The workspace's
     own saved function of that name, whatever its version, must pass the rules in this list
     itself, so it may read only its piped input and Analytics tables. Its parameters may have
     no comments, and each default must be one string or number literal. The one exception is
     `externaldata (columns) [urls]`, allowed in these bodies only when every URL is a plain
     string starting `https://raw.githubusercontent.com/` or `https://www.iana.org/`, as the
     published functions use. A function that fails is rejected with the reason when invoked.
     The piped input is checked as usual, and every other use of the name is rejected;
   - a function defined with `let` (a `(...) { ... }` lambda, a `view`, or an alias of one)
     whose name is a KQL keyword or operator, or any part of a hyphenated operator (`take`,
     `project`, `keep`, `kv`, `away` ...). Scalar and tabular `let`s may use such names
     (`let limit = 10`);
   - a `let` or a parameter named `dynamic`, `datetime` or `guid` (lower case), which could make
     a literal read as a call; and a call of a `view` that is not written `view (...) { ... }`;
   - a tabular source that is not a `let`-bound name or an Analytics table. Sources are the
     start of every statement (other than `let`, `set`, `declare`, `alias`, `pattern`,
     `restrict`), the value of `let x =`, `union`/`join`/`lookup` operands (the first name inside
     any number of leading `(`), the first name inside `(` or `{` when followed by `|`, `)`,
     `}` or `;` (subqueries, function bodies, `materialize()`,
     `toscalar()`, `view()`, `x in (T)`), every element that starts with a name in an `in`,
     `!in`, `in~`, `!in~`, `has_any` or `has_all` list (so a column reference there, as in
     `x in (colA, "b")`, is rejected unless `let`-bound), sub-queries of `partition`, `fork`,
     `facet` and `mv-apply`, the `with` tables of `make-graph`, and a lone name at the start of
     an argument to a tabular parameter of a `let` function (`f(t=Name)`). A lone name in
     parentheses elsewhere is the bare name only where it certainly is a scalar (`where (a)`,
     `x == (a)`, `extend r = (a) / 2`, an argument of a built-in function); otherwise, as a
     statement or `let` start, an operand, after `toscalar`/`materialize`/`view`, or wherever
     the guard cannot be sure, it is checked as a table. A single string in square brackets
     in a name position (`union T, ['My Table']`, `join kind=inner ['T']`, a statement start)
     is an escaped name and is checked as one; several adjacent strings (`['My' ' Table']`)
     are refused. A comma list inside an operand's parentheses (`join ((T), U)`) is refused at
     every nesting level, as is a dotted or indexed name, or `[`, first in a sub-query
     (`toscalar(X.T | count)`). Only `scan ... with (` and `declare(` hold statement lists;
     `facet ... with (...)` is checked as a sub-query. A `let` name is visible after its statement
     and only inside the brackets it was defined in, parameters only inside their body, and only
     the `| as name` operator binds a name, visible within its statement. A hyphenated operator
     must be written without spaces (`project-keep`): `project - keep(...)` is `project`
     followed by a call. Keywords and function
     names are case-sensitive (`Print` is a name). Table names must match the workspace's
     spelling exactly (`signinlogs` is rejected with a hint to use `SigninLogs`);
   - text it cannot analyse with certainty (unterminated strings, control characters or line
     separators anywhere, non-ASCII characters outside strings and comments, a name glued to a
     number such as `10AuxT`, unbalanced brackets, no query body, a `datetime(...)` or
     `guid(...)` that is not a literal and whose contents, other than a single plain string or a
     name, hold a quote, backtick, `~`, `;`, `|`, `//` or a line break, which could hide code
     from the guard).


**Azure Resource Graph.** `arg("").<table>` is allowed as a table source everywhere a source is
checked (statement start, `let` values, `union`/`join`/`lookup` operands, sub-queries, `let`
function arguments, `make-graph` tables ...), because Azure Resource Graph is free and
cross-service queries are read-only. Only an empty plain string (`""` or `''`) is accepted,
followed by `.` and one of: Resources, ResourceContainers, SecurityResources, AdvisorResources,
AlertsManagementResources, AuthorizationResources, ComputeResources, HealthResources,
PolicyResources, ResourceChanges, ResourceContainerChanges, ServiceHealthResources,
TagResources, AppServiceResources, NetworkResources, KubernetesConfigurationResources,
ExtendedLocationResources, GuestConfigurationResources, MaintenanceResources,
PatchAssessmentResources, PatchInstallationResources, DesktopVirtualizationResources,
IoTSecurityResources, InsightsResources, RecoveryServicesResources (matched case-insensitively).
Any other `arg(...)` form, or another table after `arg("").`, is rejected with this list.
Whitespace and comments between the tokens are ignored. It is an Azure Monitor Preview feature:
results are capped at 1,000 rows, and a `join` with a Log Analytics table needs
`hint.remote=left|right` (`union` needs no hint). `target="adx"` is unchanged.

Limits: this is a guard, not a guarantee. It is a tokenizer-based text check, not a KQL parser.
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
