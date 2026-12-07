# Logging and debug output

## Logging

Every log record at INFO and above is appended to `notebooks.log` in your project root. Nothing
is printed to the notebook cell unless you ask for it with `debug=True` (see
[Debug output](#debug-output-in-the-cell)); errors that cannot be recovered from still reach the cell as
exceptions. The project root is the first directory, walking up from the current working
directory, that contains `.git` or `pyproject.toml`. The walk stops at your home directory (it
never looks above it); outside home it stops at the first directory you do not own. The working
directory itself is used if no marker is found by then.
The path follows `os.chdir`, and the file is created, with permissions 0600, when the first record
is written. It is opened without following symbolic links, and records are dropped unless it
is a regular file you own with a single link. If the file is deleted or replaced (for example
rotated) it is reopened. An existing file with group or other
permission bits is set to 0600 when opened. The file keeps only the current UTC day: before a
record is written, a file last modified on an earlier UTC date is truncated in place, with no
backup or archive. Kernels sharing the file can lose a few records written around midnight UTC.
Add `notebooks.log` to your `.gitignore`.

Each line is an RFC 3339 UTC timestamp with milliseconds, the level, the logger name, the
notebook in brackets and the message; tracebacks follow on the next lines:

```
2026-10-23T14:03:12.345Z INFO security_notebook_tools.sentinel [hunt.ipynb]: Running Sentinel query ...
```

The notebook is the file name (without its directory) of the notebook the kernel runs, so lines
from several notebooks writing to the same `notebooks.log` can be told apart. It is looked up on
every record: VS Code's `__vsc_ipynb_file__` variable, then ipykernel's `__session__` variable,
then the `JPY_SESSION_NAME` environment variable set by Jupyter Server 2.0 and later. Characters
other than letters, digits, space and `_.+()-` become `?`, and the name is cut to 64 characters.
When none of these is set (a plain script or IPython console) the ` [<notebook>]` part is left
out and the line looks as before. The `debug=True` cell output shows it too.

If the file cannot be opened or written, the records are dropped and a `RuntimeWarning` names the
path once per path; logging never breaks a query. The records come from these loggers:

| Logger | Emits |
| --- | --- |
| `security_notebook_tools` | Parent of all the below; does not propagate to the root logger (see below) |
| `security_notebook_tools.query` | `exec_query` entry and result summary, result cache hit, miss and bypass, `clear_cache` |
| `security_notebook_tools.batch` | `exec_batch_query` entry and summary, each window, retries, fail-fast, pandas merge and aggregation |
| `security_notebook_tools.sentinel` | Client creation, the Log Analytics call and the pandas conversion (with durations), partial results |
| `security_notebook_tools.adx` | Kusto client creation, the Kusto call and the pandas conversion (with durations) |
| `security_notebook_tools.auth` | Credential creation (tenant masked) |
| `security_notebook_tools.config` | Where each setting came from (DEBUG only; never the value) |
| `security_notebook_tools.timerange` | Time range decisions ("set in query", default, both applied) |
| `security_notebook_tools.tablepolicy` | Cost guard: Azure Resource Manager requests (method, host, path), table plan fetch with page count, tables read by an accepted query |
| `security_notebook_tools.render` | `render_dataframe` entry and summary, the chart plan |
| `security_notebook_tools.compare` | `compare_performance` entry and summary |
| `security_notebook_tools.profile` | Reading and showing query profiles |
| `security_notebook_tools.profile_render` | Rendering the profile summary and chart |
| `security_notebook_tools.error_display` | Showing the HTML error card |
| `security_notebook_tools.agg` | The group-and-aggregate step shared by `exec_batch_query` and `merge_dataframe` |
| `security_notebook_tools.format` | `display_dataframe` and `display_dataframe_by` entry and summary, the pandas Styler |
| `security_notebook_tools.pivot` | `pivot_dataframe` entry and summary, the pandas steps |
| `security_notebook_tools.transpose` | `transpose_dataframe` entry and summary, the pandas transpose |
| `security_notebook_tools.merge` | `merge_dataframe` entry and summary, the pandas steps |
| `azure` (and `azure.core`, `azure.identity` ...) | WARNING and above from the Azure SDKs, written by the same handler; their levels are not changed |

Levels:

| Level | Meaning |
| --- | --- |
| DEBUG | Internal detail: cached client, credential or table policy reused, the start of each dependency call. Never written to the file. |
| INFO | An operation starting or completing: a public function's entry and result summary (rows, columns, duration), result cache hit, miss or bypass, client or credential created, each dependency call completing with its duration, cost guard passed, table policy fetched, `clear_cache`. |
| WARNING | Recoverable or refused: a dependency call that failed (exception type and redacted message, no traceback), each batch retry, partial results (in a batch, each partial window), a call rejected by validation or the cost guard (`ConfigurationError`). |
| ERROR | The operation failed and an exception reaches you. Logged once per failed public call, at the public function. An unanticipated error is logged once, with a traceback. |

The `security_notebook_tools` logger does not propagate to the root logger: its DEBUG records
carry raw KQL, identifiers and tracebacks, so a `logging.basicConfig` call or a root handler
(such as a log shipper) does not receive the package's records, not even without `debug=True`. To
capture them, attach a handler to the `security_notebook_tools` logger; it then sees every record,
DEBUG included, unredacted, and where that goes is up to you. Setting
`logging.getLogger("security_notebook_tools").propagate = True` restores the routing to the root
logger, with the same caveat. `notebooks.log` is unaffected.

Warnings and errors from the Azure SDK loggers (`azure.*`) go to `notebooks.log`, not the
notebook cell's stderr. Importing the package attaches the log handler to the `azure` loggers.

What is never logged: KQL text (only `kql=hmac:<12 hex> len=<n>`, an HMAC under a random key that
exists only for the running process, so fingerprints compare within a session but cannot be
guessed from), result values and DataFrame contents, environment variable values, HTTP headers,
bodies and query strings, tokens, credentials, request properties, the notebook namespace, and a
`timespan` value (only a duration or dates are logged, otherwise
`<TypeName>`). Workspace, cluster host and database names are masked (`co…(len 12)`), and fields
are written only as plain numbers, dates and short identifier-like strings. SDK error messages
are best effort: shortened to 200 characters, with quoted text (`'…'`, `"…"`, backticks, `b'…'`),
known secret shapes and identifiers removed; unquoted fragments of a message may remain.
The file formatter redacts every line as a backstop: JWTs and bearer tokens, `Authorization`
values, URL query strings, `sig=`, `code=`, `token=`, `access_token=`, `client_secret=`,
`password=`, `key=` and `AccountKey=` values, email addresses, IPv4 and IPv6 addresses, GUIDs
(only the first four hex digits are kept), the subscription, resource group and workspace
segments of Azure resource paths, cookies and API key headers, and user names in home
directories. Line breaks in a message are escaped, so one record is one line, and control characters (ESC and
other C0/C1 controls, DEL) and bidirectional override characters (U+202A to U+202E, U+2066 to
U+2069, U+2028, U+2029) are written as visible escapes such as `\x1b` and `\u202e` (tab is kept),
so a value from telemetry cannot hide text or drive a terminal when you read the file. Tracebacks list files and lines but no source text, and their messages get the same
treatment as above.

## Debug output in the cell

`exec_query`, `exec_query_file`, `exec_query_replace`, `exec_query_runs`, `exec_batch_query`,
`display_dataframe`, `display_dataframes`, `display_dataframe_by`, `pivot_dataframe`,
`merge_dataframe`, `transpose_dataframe`, `render_dataframe`, `render_dataframes` and
`compare_performance` take a keyword-only `debug=False`. With it, the package's log records at DEBUG
and above are also printed to that notebook cell's output for as long as the call runs, in the same
format as the file but unredacted: KQL text, workspace IDs and cluster URIs are shown in full. Debug
output is not written to the file; be careful when sharing a notebook saved with debug output:

```python
df = exec_query("SigninLogs | take 100", debug=True)
```

```
2026-10-23T14:02:11.402Z INFO security_notebook_tools.query: exec_query: started target=sentinel timeout=300 cache=True kql=hmac:1a2b3c4d5e6f len=24
2026-10-23T14:02:11.403Z DEBUG security_notebook_tools.config: SENTINEL_WORKSPACE_ID: read from the environment
2026-10-23T14:02:11.404Z INFO security_notebook_tools.query: Result cache miss; running the query on Sentinel
...
2026-10-23T14:02:12.247Z INFO security_notebook_tools.query: exec_query: finished in 0.85s tables=1 rows=10 columns=4
```

- **Scope.** The call and everything it calls are covered: nested public calls
  (`exec_batch_query` covers every window, including those run on worker threads with
  `max_workers`). A nested call with `debug=False` does not
  switch it off, and a nested `debug=True` inside a call without it covers just that inner call.
- **Only that call.** Other calls, including ones running at the same time in other threads, print
  nothing, and nothing is printed once the call has returned or raised.
- **Where it goes.** To the output stream the cell had when the call started (`sys.stdout`).
  Only the package's own records are printed, not the `azure` loggers'.
- **Never in the file.** DEBUG records are not written to `notebooks.log`; what the file gets at
  INFO and above is the same with or without `debug`. They are not passed to the root logger
  either (see [Logging](#logging)); a handler you attach to `security_notebook_tools` does get
  them.
- **Cost.** Off by default; the package logger itself is at DEBUG so the records can be created,
  but nothing is formatted or printed unless a call asked for it.

## Notebook outputs

An `.ipynb` stores query results, rendered tables, `debug=True` output and error tracebacks, and
errors can include raw service messages (UPNs, resource IDs, query fragments). Strip outputs (for
example with `nbstripout` or "Clear All Outputs") before committing or sharing a notebook, and
avoid `%xmode Verbose` with these calls.
