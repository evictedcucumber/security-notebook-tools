# Changelog

## 17.1.2 - 2026-12-26

### Changed

- Integration tests run the public functions through the real Azure SDKs with only HTTP and
  sign-in faked, and more unit tests cover the cost guard, batch filter and error paths.

## 17.1.1 - 2026-12-22

### Changed

- The repository's commands are `just` recipes, used by CI too, and lefthook runs lint before a
  commit and tests and build before a push. The dev shell provides both tools.
- Internal clean-up of the source, and more tests.

### Fixed

- The error for a missing Plotly gives an install command that works: the package is not on PyPI,
  so the old one failed and could have installed someone else's package.
- `merge_dataframe` and `exec_batch_query` raise `ConfigurationError` instead of `TypeError` when
  `merge_on` or `agg_column` is not a name or a list of names, such as a number.
- Tables show every kind of null as an empty cell, including `Decimal("NaN")`, 32-bit NaN and
  NumPy's `NaT`, and `display_dataframe_by` groups them under `(null)`.

### Docs

- `docs/api.md` describes every function in full: arguments, return value, errors and examples.
  `help()` now gives a short summary.
- Shorter README and guides; the install variants are in `docs/notebook-setup.md`.

## 17.1.0 - 2026-12-21

### Added

- `exec_query_file_replace(path, replace, values, ...)` runs the KQL in a `.kql` file with
  `exec_query_replace`, one DataFrame per set of replacements.
- `exec_query`, `exec_query_file`, `exec_query_replace`, `exec_query_file_replace` and
  `exec_batch_query` take `parse_dynamic=False`; when true, JSON text in `dynamic` columns is
  parsed with `json.loads`.

## 17.0.0 - 2026-12-14

### Breaking

- Sentinel `long` and `int` columns that contain nulls are now nullable `Int64`, not `float64`,
  so large values stay exact.
- `exec_query_file` raises `ConfigurationError` for a file over 4 MiB or one that is not a
  regular file.
- `merge_dataframe` raises `ConfigurationError` when a frame lacks the named columns; a frame
  with no columns used to give an empty copy.
- `transpose_dataframe` uses at most the first 1000 rows, with a warning.
- The cost guard rejects a wildcard inside a parenthesised `union` operand, such as
  `union (Sec*)`, which it used to allow.
- A Sentinel table-plan lookup that waits on another lookup for the same workspace raises
  `QueryError` after 2 minutes instead of waiting without a limit; the query is not sent.

### Added

- `pivot_dataframe` supports `agg_func="size"`.
- Azure Data Explorer queries have a client-side deadline of the server timeout plus 30 seconds,
  raising `QueryTimeoutError`.

### Changed

- `notebooks.log` also starts over when it passes 10 MiB.
- `requests` and `urllib3`, which the Sentinel client imports directly, are now declared
  dependencies; `ipykernel`, `pytest` and `ruff` have upper bounds.
- `exec_batch_query` stops at the first failure: no new window starts, running windows give up
  before their next query or retry, and the earliest failure is raised.
- `exec_batch_query` retry waits now total at most `timeout` seconds per window.
- The batch profile's total client time covers only the window runs.
- A failure to show a profile is logged as a redacted WARNING.
- A truncated or partly failed Azure Data Explorer result is flagged `attrs["partial"]` with a
  warning, like Sentinel, and `raise_on_partial=True` raises `PartialResultError` for it; in
  `exec_batch_query` a truncated window is listed in `attrs["partial_windows"]`.
- Charts and tables draw at most 10,000 rows, and `display_dataframe_by` shows at most 100
  groups, each with a warning.
- Tables show the index unless it is an unnamed default `RangeIndex`.
- `pivot_dataframe` keeps integer cells as `Int64` when some cells are missing.
- The hidden-legend warning gives a count of series instead of their names.
- `clear_cache` is logged like other public calls and clears every cache even if one step fails.

### Fixed

- The KQL error position now comes from the deepest `innererror` that has one.
- A whitespace-only environment variable is treated as unset, and set values are stripped.
- `logging.config.dictConfig` can no longer disable the package loggers or the log file.
- A missing working directory now warns once instead of dropping log records silently.
- A missing home directory no longer breaks Azure CLI account detection.
- `KeyboardInterrupt`, `SystemExit` and cancellation are logged as interrupts, not failures.
- The error card for a `TypeError` suggests checking argument types before reporting a bug.
- `exec_batch_query` raises `ConfigurationError`, not `OverflowError`, for a `start` or `end`
  outside the supported date range.
- `profile=True` no longer fails on Kusto timespans too long for a `timedelta`.
- `exec_query_replace` checks placeholders the same way it replaces them (longest first), so
  `TEST` no longer matches inside `TEST1`.
- The result cache's size estimate counts nested dynamic values.
- The client cache is bounded (16 clients), and one query uses one Azure CLI account key for
  every cache key.
- A naive and a UTC-aware `datetime` for the same instant share one cache entry.
- `exec_query_file` maps `PermissionError` to `ConfigurationError`.
- Charts sort NaN and NaT last without repeating or dropping rows.
- Years below 1000 and repeated column labels are formatted correctly.
- A `None` `kql_types` attribute no longer breaks `pivot_dataframe` or `merge_dataframe`;
  `pivot_dataframe` rejects repeated column names.
- `merge_dataframe` no longer shares stale attributes or one profile between results.
- The ARM table-plan lookup is bounded by its deadline, with retry pauses capped at 10 seconds.
- Retention values above 36,500 days or that are not integers are treated as unknown instead of
  raising `OverflowError`.
- `clear_cache()` resets the per-workspace table-plan lookup locks.

### Security

- The traceback in the error card is now redacted.
- More credential keys (`assertion`, `jwt`, `cookie`, `session_id`, `session=`) and single-case
  opaque tokens of 32 or more characters are masked in the log.
- Closed a cost guard bypass: `union (Table*)` could read Basic or Auxiliary tables.
- Cost guard rejection messages quote the user's table and function names, so they are redacted
  in `notebooks.log`, even when a name contains a backtick; the INFO line for a passed check
  gives only a table count.

### Docs

- `docs/logging.md` covers the log file's location, mode and size cap, the unredacted `azure`
  records, and the `dictConfig` guard.
- The `exec_batch_query` docstring explains window alignment, fail-fast and the retry bound.
- The `display_dataframe_by` docstring says `columns` may include `key`.
- `docs/cost-guard.md` covers the 10-second failure memory, the plan-cache limit, the
  function-call rules and the ASIM tester exception.
## 16.1.0 - 2026-12-14

### Added

- `ignore_empty=True` on `display_dataframes`, `render_dataframes`, `merge_dataframe`,
  `exec_query_replace` and `compare_performance` accepts an empty list that would otherwise raise
  (empty `titles`, `df=[]`, no `values`, empty query lists) and shows nothing or returns an empty
  result. Default false keeps the current errors.

## 16.0.0 - 2026-12-14

### Breaking

- `render_dataframes(dfs, hidden=...)` takes one legend entry or list of them and applies it to
  every chart, instead of one entry per frame.

## 15.2.2 - 2026-12-09

### Docs

- Each fact in the README and `docs/` now lives in one place; `docs/api.md` drops its cost guard
  section and points to `docs/cost-guard.md`.
- Trimmed docstrings to what users need, removed Sphinx roles that `help()` shows as raw text,
  and fixed `exec_batch_query`'s description of when windows run in parallel.

## 15.2.1 - 2026-12-07

### Fixed

- `merge_dataframe` on a single frame keeps its query profile when aggregating with a callable;
  pandas drops `attrs` in that case.

### Docs

- `docs/api.md` is now an index of the functions plus the topics that span them (environment
  variables, time ranges, caching, row count, errors); per-function details are in `help()`.
- Trimmed the README, `docs/cost-guard.md`, `docs/logging.md` and `docs/notebook-setup.md` to
  what users need, and the package docstring likewise.
- Fixed links to README sections that do not exist, and the `QueryCostError` name.
- Stated that the cost guard is a best-effort client-side check, not a guarantee.
- Trimmed docstrings and fixed ones that disagreed with the code.

## 15.2.0 - 2026-12-07

### Added

- `display_dataframes(dfs, titles=..., ...)` and `render_dataframes(dfs, titles=..., hidden=...,
  ...)` show every DataFrame of a list, such as the one `exec_query_replace` returns, with
  `display_dataframe` or `render_dataframe`. Per-table arguments take one entry per frame.

## 15.1.0 - 2026-12-07

### Added

- `exec_query_replace(kql, replace, values, ...)` runs a query once per set of text replacements
  and returns one DataFrame per run: each string in `replace` is a placeholder and the matching
  entry of `values` lists its value for each run.

## 15.0.0 - 2026-12-07

### Breaking

- `format_dataframe` and `format_dataframe_by` are replaced by `display_dataframe` and
  `display_dataframe_by`, which show the table in the cell output themselves, wherever the call
  is in the cell, and return `None`. Replace `display(format_dataframe(df))`, or a trailing
  `format_dataframe(df)`, with `display_dataframe(df)`. They raise `ConfigurationError` when no
  IPython kernel is running.

### Added

- `display_dataframe` takes `title=`, a heading shown above the table like those of
  `display_dataframe_by`.

## 14.5.0 - 2026-12-05

### Added

- The Sentinel cost guard accepts the built-in `dynamic_to_json()`, `toobject()` and
  `extract_json()` functions.

### Changed

- A query made only of `let` definitions is still rejected, but the message now says to end it
  with a statement that uses them, such as `MyTable` or `print d`.

## 14.4.0 - 2026-12-02

### Added

- `transpose_dataframe` rotates a table, so columns become rows and rows become columns, without
  grouping or aggregating.

## 14.3.0 - 2026-12-01

### Changed

- The Sentinel cost guard no longer requires the ASIM tester saved functions to match
  Microsoft's published text. `| invoke ASimSchemaTester()` and `| invoke ASimDataTester()` are
  accepted when the workspace's own saved function passes the guard's normal rules, so older or
  edited versions work, and `externaldata` is allowed in them only from
  `https://raw.githubusercontent.com/` and `https://www.iana.org/`. A function that fails is
  rejected with the reason.

## 14.2.0 - 2026-12-01

### Added

- The Sentinel cost guard accepts `| invoke ASimSchemaTester()` and `| invoke ASimDataTester()`
  (no argument or one string), the ASIM testing tools from <https://aka.ms/ASimTestingTools>,
  but only when the workspace's saved function has exactly the published parameters and body.
  A saved function that differs is still rejected.

## 14.1.1 - 2026-12-01

### Fixed

- In a notebook, an error from a public function shows its card once instead of twice (above
  and below the error line). IPython renders the error a second time to store it in history.

## 14.1.0 - 2026-12-01

### Added

- `exec_query`, `exec_query_file`, `exec_query_runs` and `exec_batch_query` take `append`, KQL
  added after the query for one call (such as `"| sample 10"`), so a saved query can be reused
  with an extra step. For `exec_batch_query` it applies per window.

## 14.0.0 - 2026-11-30

### Breaking

- The KQL tokenizer, for both targets, refuses a `datetime(...)` or `guid(...)` that is not a
  literal and whose contents, other than a single plain string or a name, contain a quote,
  backtick, `~`, `;`, `|`, `//` or a line break (`datetime(\n2024-01-01\n)`,
  `datetime(2024-01-01 // c\n)`), since such a body could hide code from the cost guard. It
  raises `ConfigurationError`; these used to be accepted.
- The Sentinel cost guard refuses a `let` or function parameter named `dynamic`, `datetime` or
  `guid` (lower case), which could otherwise make a literal read as a call.
- The KQL tokenizer, for both targets, refuses an escaped name written as several adjacent
  strings (`['My' ' Table']`), which KQL joins into one name. It raises `ConfigurationError`;
  write the name as one string.
- The Sentinel cost guard refuses a parenthesised group whose first token is `[` or a dotted or
  indexed name when the group is a sub-query rather than a scalar (`toscalar(X.T | count)`).

### Fixed

- The Sentinel cost guard no longer rejects a single string in square brackets that is an array
  element in `dynamic(...)`, a `datatable` row or an index (`dynamic(["C:\\Windows"])`,
  `datatable(a:string)[""]`). In name positions (`union T, ['My Table']`) it is still an
  escaped name and is checked. ADX accepts these forms too.
- The Sentinel cost guard no longer rejects a lone name in parentheses in a scalar expression
  (`extend r = (Bytes) / 2`, `where (IsAdmin)`). After `in`, `has_any` and the like, in
  `toscalar()`/`materialize()`, as a `let` value and as an operand it is still checked as a table.
- The Sentinel cost guard no longer rejects a column passed to a scalar parameter of a `let`
  function (`let norm = (s:string) { tolower(s) }; T | extend u = norm(UserPrincipalName)`).
  Tabular parameters still need a `let`-bound name or an Analytics table.
- The Sentinel cost guard no longer rejects `h"..."`, `h'...'` and `h@"..."` obfuscated strings
  as a `let` value (`let key = h"secret"`).
- The Sentinel cost guard no longer rejects a call to a parameterised view
  (`let f = view (x:int) { ... }; f(3)`); it is treated like a function `let` and its body is
  checked. A view not written `view (...) { ... }` and an alias of a function still cannot be
  called.

### Security

- The Sentinel cost guard now checks the first statement of a `let` function body that ends in
  `;` (`let f = () { Unknown; }; f()`), which it used to skip.
- The Sentinel cost guard no longer misses a table read through adjacent strings in an escaped
  name (`['B' '']`), a dotted first name in a sub-query (`toscalar(X.U | count)`), a comma list
  in a nested operand (`join ((T), U)`, `join hint.remote=hash((T), (U))`, `lookup`, the lookup
  plugins of `evaluate`, `partition`) or a statement after `;` in `facet ... with (take 1; U)`.
  Only `declare(` and `scan ... with (` hold statement lists; `facet with (...)` is checked as a
  sub-query.

### Docs

- The time-range rules now say that a time filter anywhere in the query, including one in a
  `let` statement or a `join` subquery, counts as "set in query" for the whole query, so other
  tables it reads are not bounded by the 1-day default. The `exec_query` docs say why, and the
  `exec_batch_query` docs say to filter every table on `BatchStart` and `BatchEnd`.

## 13.1.0 - 2026-11-30

### Added

- `format_dataframe_by` takes `sort_by` and `ascending` (one bool, or one per `sort_by` column)
  to sort each table's rows, and `head` or `tail` to show only each table's first or last rows
  (for example the top 10 by count per value). A `tail` cut is captioned
  `Showing the last N of M rows.`.

## 13.0.0 - 2026-11-30

### Breaking

- `exec_batch_query` with `max_workers` raises the first failure seen, not the lowest-numbered
  failed window's, and does not wait for running windows. Windows failing together can now raise a
  different error than before.
- `pivot_dataframe(..., totals=True)` keeps column dtypes. An `int` or `bool` column that the
  totals leave with missing cells becomes the nullable `Int64` or `boolean`, so code that expects
  NumPy `int64` or `bool` there may break.
- `compare_performance` shows an infinite change (`+∞%`) for a zero baseline, credits every
  query that ties for the lead with the win, and raises `ConfigurationError` for an unusable
  `attrs["profile"]`.
- A log file that cannot be opened or written now issues one `RuntimeWarning` per path instead
  of dropping records silently, which fails notebooks that run with warnings as errors.
- `timeout` above `MAX_TIMEOUT` raises `ConfigurationError` in `exec_query` and
  `exec_batch_query`. The bound is the platform's thread-wait limit less the Sentinel deadline
  margin: about 292 years on Linux and macOS, about 49 days on Windows. A larger value used to
  fail with `OverflowError` on Sentinel.
- ADX management commands must be a single `.show` (see Security): other input that used to be
  sent now raises `ConfigurationError`.
- `notebooks.log` keeps only the current UTC day: a file last modified on an earlier UTC date is
  truncated in place before the next record is written, with no backup or archive. Kernels
  sharing the file may lose a few records written around midnight UTC.
- `exec_batch_query` with `min_interval` stops splitting a timed-out window once it and its halves
  have run for 4 × `timeout` (wall clock, retries and waits included) and raises
  `QueryTimeoutError`. A slow batch that used to finish after many splits can now fail; a re-run
  reuses the cached halves and the remembered timeouts.

### Added

- Dependabot updates for GitHub Actions and uv (`.github/dependabot.yml`), and a CI workflow
  under `.github/workflows/`.
- `tests/test_version.py` checks that every copy of the version and the install pins agree.
- The error of a failed `merge_on` aggregation in `exec_batch_query` carries the merged rows in
  `partial_data`.

### Changed

- Result cache limits: a result over 128 MiB is returned but not cached (logged at INFO), each
  store holds at most 512 MiB and 32 entries, and the batch store the windows of 4 batches.
  `clear_cache()` also closes the ADX clients.
- Batch windows ending less than 30 minutes before now are not cached (ingestion lag).
- The cost guard's table-plan lookup has a 60 second deadline, and a failed lookup is remembered
  for 10 seconds.
- The log root search stops at the first directory the user does not own when outside the home
  directory, and the log file is reopened when it is deleted or replaced.
- The HTML error card is shown only in notebook (ZMQ) front ends; elsewhere the text traceback.
- Runtime dependencies are capped below their next major version, and `azure-core>=1.41.0,<2` is
  declared.
- The dev shell runs `uv sync --locked --inexact --quiet` on every entry, `.envrc` watches
  `uv.lock`, and ruff comes from the lock, not from Nix.
- `exec_batch_query` waits for a transient failure's `Retry-After` time (seconds or an HTTP date,
  at most 300 s, plus up to 5 s of jitter) before retrying, instead of the 2-30 s backoff, so
  throttling that lasts minutes no longer uses up the 4 retries in about 30 s.
- A throttled `exec_batch_query` window (HTTP 429) halves how many windows may start at once,
  down to 1, for the rest of the batch, logged at INFO.
- Cached results, batch windows, remembered timeouts, table plans and the Sentinel and ADX
  clients are kept per signed-in Azure CLI account (user, managed identity, tenant and cloud of
  the default subscription in `azureProfile.json`, hashed; the file is read on every call, at most
  1 MiB). `az login` and `az account set` no longer need
  `clear_cache()`. If the account cannot be determined, nothing is cached and no client is
  reused, logged once at INFO.
- `clear_cache()` also closes the cached Sentinel clients.
- An error repeated from a failed table-plan lookup says it was remembered (for 10 seconds) and
  that `clear_cache()` retries at once. Sign-in failures are no longer remembered.

### Fixed

- `merge_dataframe` no longer raises `TypeError` on frames with a query profile (from
  `exec_query(profile=True)` or `exec_query_runs`), and no longer removes `attrs["profile"]`
  from the frames passed in.
- A partial-result warning is shown on every partial query. It was attributed to a line inside
  the package, so Python's default filter showed each message only once per session.
- The cost guard accepts unquoted `datetime(2026-01-01T00:00:00Z)` and
  `guid(74be27de-1e4e-49d9-b579-fe0b331d3642)` literals, which it refused as an "ambiguous
  number literal". They are analysed exactly like the quoted forms.
- `exec_query_file` raises a clear `ConfigurationError` for a path with a NUL byte or one that is
  not a regular file.
- `format_dataframe` renders every cell, no longer stopping at pandas' Styler element cap.
- `render_dataframe` plots `timedelta` y values in seconds, with "(seconds)" in the axis title.
- `.env.*` files are gitignored, except `.env.example`.
- Windows still running after a failed `exec_batch_query` no longer store results or remember
  timeouts once `clear_cache()` has run.
- `exec_batch_query` remembers a timed-out window in the last 30 minutes too (its result is still
  not cached), so a re-run with `min_interval` splits it at once instead of retrying it whole.
- Warnings from the package skip its frames by directory prefix with a trailing separator, so a
  sibling directory with a longer name is not skipped as well.

### Security

- ADX management commands must be a single `.show`: a second statement (`.show tables; .drop
  table T`, or a command on a new line) is refused on every cluster before any request, and
  query text that starts with a command after a comment (`// c` then `.drop table T`) is refused
  instead of being sent to the query endpoint. Member access after `.show` (`parse_json(x).Foo`,
  `a[0].b`) is still accepted.
- A result being fetched while `clear_cache()` runs is not stored afterwards, so a stale result
  cannot outlive the clear.
- ADX copies caller-supplied `ClientRequestProperties` into a plain base object, so a subclass
  cannot change how `request_readonly` is serialised.
- The log file is opened with `O_NOCTTY`, and the path in the unwritable-log warning has control
  characters escaped.
- A cached result or table plan can no longer be served to a different signed-in account, and a
  cached client no longer sends the previous account's token after `az login` (see Changed).
- A rejected configuration value is shown as scheme and host for a URL (nothing more if it has
  user info), in full only when it is short and has no long run of letters or digits, and
  otherwise as its length and first characters, so a misplaced secret is not echoed.

### Docs

- README: the Security section described logging as off by default with KQL text in the log;
  logging is always on and KQL is written only as a fingerprint.
- README is now install and usage only. Its sections on batch queries, caching, profiling,
  display, charts, pivot, merge and errors moved into `docs/api.md`; logging and debug output
  moved to the new `docs/logging.md`, and the security notes and cost guard to
  `docs/cost-guard.md`. The allowlist, `.env` trust, caching by identity and notebook outputs are
  each stated once.
- `docs/api.md`: query profile is its own section; logger tables list every logger; the debug
  function lists include `render_dataframe`; blocked-query wording corrected (the 12.0.0 entry
  below calls the service error `QueryCostError`, which is not an exception class here).
- Documented import side effects (log handler on the `azure` loggers, the DataFrame HTML
  formatter in IPython), the Development setup, and what `uv.lock` pins (this repository's
  development environment, not a notebook project's dependencies). `uv init` in the notebook
  setup passes `--python 3.14`.

## 12.1.0 - 2026-11-20

### Added

- An exception that escapes a public function is shown in the notebook cell as an HTML card
  (title, message, notes, collapsed traceback). Errors the package does not handle yet are titled
  "Unknown error" and ask to be reported. The exception is still raised unchanged.

### Changed

- The message of an unexpected error no longer ends with "This case is not handled yet ...
  Please report it."; the cell card says that instead.

## 12.0.0 - 2026-11-18

### Breaking

- `exec_query_runs` now defaults to `raise_on_partial=True`: the first partial run raises
  `PartialResultError`. Partial runs skewed the timings, and Log Analytics counts them as
  failures, so repeating one got the query blocked for several minutes. Pass
  `raise_on_partial=False` for the old behaviour.

### Fixed

- A Sentinel query blocked by Log Analytics for failing too many times (`QueryCostError`) now
  says so and to wait, instead of hinting at a KQL syntax error.

## 11.1.0 - 2026-11-17

### Added

- `compare_performance` renders a short analysis after the table in a notebook: the best query per
  category and overall, judged by clear wins outside the run-to-run noise, with a note when a
  query ran once. The overall verdict weights categories: Time and CPU 2, Data scanned, Memory
  and Network 1, Cache 0. `to_html()` and `.data` are unchanged.

## 11.0.0 - 2026-11-17

### Breaking

- `compare_performance` now compares every query with the best one in each row: each query has a
  `vs best` column, instead of `vs <first label>` columns for the later queries. Worse changes
  are red; the best value is green only when its runs clear every other query's. The caption no
  longer names a baseline.

### Changed

- The `compare_performance` Styler uses the `format_dataframe` table style: alignment, borders,
  zebra rows and escaped headers.

## 10.5.0 - 2026-11-17

### Added

- `compare_performance(*queries, labels=None)` shows the `profile=True` statistics of two or more
  queries side by side, with the change against the first query and the better or worse side
  coloured. A query can be a list of runs: its value is the median and a "Spread" column shows
  the range. With several runs, a change is coloured only when the runs' ranges do not overlap.
  `labels` names the columns.
- `exec_query_runs(kql, runs, ...)` runs a query 1 to 100 times, one after another and profiled,
  and returns one DataFrame per run (`attrs["run"]` is the run number), for `compare_performance`.
  `warmup` (default 2) unmeasured runs go first, so cold data caches do not skew the measurements.

### Fixed

- `profile=True` on Sentinel could report the statistics of a response the Log Analytics API served
  from its 2-minute cache; it now sends `Cache-Control: no-cache`.

## 10.4.0 - 2026-11-17

### Changed

- A KQL syntax or semantic error from Sentinel or ADX is now one short `QueryError` message with
  the problem, line and column, plus a note showing the offending query line with a caret. The
  SDK's raw JSON, stacked hints and chained traceback are no longer shown.

## 10.3.0 - 2026-11-16

### Changed

- The `profile=True` output is now a grouped, human-readable summary with share bars, a
  collapsible list of the other statistics and, for `exec_batch_query`, a per-window table and,
  with the `charts` extra installed, a chart of execution and CPU time per window.

## 10.2.0 - 2026-11-16

### Added

- In a notebook, importing the package makes every displayed DataFrame (`display(df)`, or `df` as
  the last expression of a cell) show its row count above the table, such as `1,234 rows`.
- `format_dataframe` and each table of `format_dataframe_by` show the row count in a caption above
  the table. A table cut by `max_rows` keeps its `Showing the first N of M rows.` caption.

## 10.1.0 - 2026-11-16

### Added

- `exec_query` and `exec_query_file` take `profile=False`. With `profile=True` the DataFrame is
  returned as usual and a "Query profile" table shows the wall time and the service's query
  statistics (written to stderr outside IPython), also kept as a flat dict in
  `df.attrs["profile"]`. The query always runs, skipping the result caches.
- `exec_batch_query` takes `profile=False`. With `profile=True` every window runs fresh and a
  "Query profile (N windows)" table totals the windows; `df.attrs["profile"]` lists each window's
  statistics.

## 10.0.0 - 2026-11-16

### Breaking

- The `%%kql` cell magic and `load_ipython_extension` (`%load_ext security_notebook_tools`) are
  removed, along with the `security_notebook_tools.magic` logger. Use `exec_query` with
  `format_dataframe` or `render_dataframe` instead.

## 9.0.0 - 2026-11-14

### Breaking

- `exec_batch_query` counts the `>= BatchStart` and `< BatchEnd` comparisons only when each is a
  condition of a `where` (or `filter`), not under `or`, inside a function call such as `not(...)`
  or `iff(...)`, or in another operator such as `extend`. Such a query passed the check but did
  not restrict the rows to the window, so on ADX every window returned rows of the others. It is
  now rejected with a `ConfigurationError` before any query is sent.
- `exec_batch_query` raises a `ConfigurationError` when `interval` would cut the range into more
  than 10,000 windows, instead of building them all.
- ADX queries use the service's query results cache with `cache=True` (the default): a query
  first run in a new kernel may return a result the service cached up to 5 minutes ago. A
  result from before the last `clear_cache()` is never accepted, and `cache=False` does not use
  the cache. `target="sentinel"` is unchanged.
- pandas 3.0 or later is required. The package already failed on pandas 2.x
  (`render_dataframe` uses `Styler.format_index_names`), so the declared `pandas>=2.2` was wrong.

### Changed

- ADX queries ask for a result limit of 10,000,000 rows and 2 GB instead of the default 500,000
  rows and 64 MB, so a query that failed on the default limit now returns its rows.
- `cache=False` results are returned without the extra deep copy of `dynamic` cells: nothing else
  holds them, so the copy only cost time.
- Reading the table plans of one workspace no longer blocks cost guard checks for other
  workspaces in other threads.

### Fixed

- Sentinel: connections send TCP keepalive probes while a query runs, so a firewall, NAT or load
  balancer that drops silent connections no longer cuts a long query off before `timeout`.
- ADX: an error is treated as throttling only by its type, HTTP 429 or service error code, no
  longer by its message. A permanent error that named a column such as `ThrottledCount` was
  retried by `exec_batch_query` as if it were throttling.
- Sentinel: a `datetime` column holding a value that cannot be parsed no longer fails the whole
  query; the column is returned as received and a WARNING is logged. A repeated column name with
  a `datetime` type no longer fails either.
- `format_dataframe` no longer raises `RecursionError` on very deeply nested JSON text in a
  `dynamic` column; the text is shown as is.

### Security

- The error raised when the table plans cannot be read passes the underlying message through the
  log redaction (quoted text and secrets removed), and the workspace mismatch error shows only the
  first four characters of the two workspace IDs. Both messages are also written to
  `notebooks.log`.

### Docs

- A result cache hit sends no query, but on Sentinel the retention warning may still re-read the
  table plans from ARM. The README, `docs/api.md` and the `exec_query` docstring said no request
  was sent.

## 8.1.0 - 2026-11-12

### Added

- `exec_query_file(path, timespan=None, *, ...)` runs the KQL in a `.kql` file with `exec_query`,
  taking the same arguments, so validation, the cost guard and caching are the same.

## 8.0.0 - 2026-11-12

### Breaking

- In IPython, `exec_batch_query` writes its partial-results summary to the cell's stderr as a
  short multi-line notice instead of issuing a `UserWarning`, so it no longer shows the file, line
  and source echo of a warning. `warnings` filters no longer apply to it there. Outside IPython it
  is still a `UserWarning`, with the new text.

## 7.7.0 - 2026-11-05

### Added

- `format_dataframe_by(df, key, columns=None, max_rows=1000)` shows one headed, formatted table per
  distinct value of `key`, without the `key` column, as one notebook cell output.

## 7.6.0 - 2026-11-03

### Added

- `render_dataframe(df, title=...)` sets the chart's title, replacing any `title` in the render
  properties. `title=""` draws no title.

## 7.5.0 - 2026-11-03

### Changed

- `render_dataframe` draws charts in a dark theme with the Dracula colours instead of Plotly's
  `plotly_dark`, and puts the legend underneath the chart. A template set in
  `plotly.io.templates.default` still replaces the theme; the legend stays underneath with it.

## 7.4.0 - 2026-11-03

### Added

- `render_dataframe(df, hidden=...)` starts the named legend entries switched off. They stay in the
  legend, and clicking one draws it. Works for every chart with a legend, including slices of a
  `piechart`. A name the legend does not have warns and is otherwise ignored.

## 7.3.0 - 2026-11-03

### Added

- `ADX_CLUSTER_URI` may be the URL of one Sentinel / Log Analytics workspace
  (`https://adx.monitor.azure.com/subscriptions/<GUID>/resourcegroups/<group>/providers/microsoft.operationalinsights/workspaces/<name>`,
  or the same path on `https://ade.loganalytics.io`), so ADX-only features such as
  `render anomalychart` run on Sentinel data with `target="adx"`. `ADX_DATABASE` is not needed
  (the database is the workspace name; if set, it must name that workspace). Every query passes
  the same cost guard as `target="sentinel"`. `.show` commands there may be plain words only.
  `timespan` is still rejected.

### Security

- The ADX proxy block is loosened for a single-workspace URL only, and every query sent to it
  passes the cost guard (Analytics-plan tables only, fail closed). Bare proxy hosts, URLs for a
  whole subscription or resource group, other proxy hosts, sovereign-cloud proxies and the
  Sentinel data lake are still rejected.

### Docs

- README, API reference and notebook setup describe the workspace URL option.

## 7.2.1 - 2026-10-30

### Fixed

- Re-running `exec_batch_query` after a failure or an interrupt now reuses every window that
  already succeeded and runs only the rest, also for batches with more than 32 windows. Windows
  were kept in the 32-entry result cache of `exec_query`, so a longer batch evicted its own
  earlier windows (and a re-run then evicted the rest before reaching them), and other queries in
  between could push them out too. Batch windows now have their own store: every window of the 4
  most recently run batch queries is kept, however many there are. `clear_cache()` clears it.

## 7.2.0 - 2026-10-29

### Changed

- Charts from `render_dataframe` and `%%kql` use Plotly's dark theme (`plotly_dark`) by default.
  A template set with `plotly.io.templates.default` is still respected, and
  `fig.update_layout(template="plotly")` makes a chart light.

## 7.1.1 - 2026-10-29

### Fixed

- `render_dataframe` (and `%%kql`) now draws `make-series ... | render timechart` results.
  `make-series` puts the aggregate columns before the time axis column, and the first array column
  was taken as the x axis, so these charts failed with "no numeric column to plot". A time-valued
  array column is now preferred as the x axis.

## 7.1.0 - 2026-10-29

### Added

- A query that ends in `| render <charttype> [with (...)]` keeps its chart spec in
  `df.attrs["visualization"]`, a dict with lower-case keys (`visualization`, `title`, `xcolumn`,
  `ycolumns`, `series`, `kind` ...) that is the same for Sentinel and ADX. Absent when there is no
  `render`; kept through the result cache (as a copy), on partial results, and by
  `exec_batch_query` when every window agrees on it. `merge_dataframe` and
  `exec_batch_query(merge_on=...)` drop it, since re-aggregating changes the columns.
- `render_dataframe(df, *, debug=False)` draws it with Plotly (`timechart`, `linechart`,
  `areachart`, `stackedareachart`, `columnchart`, `barchart`, `piechart`, `scatterchart`,
  `anomalychart`, `card`, `table`). Other chart types raise `ConfigurationError`.
- The `charts` extra (`security-notebook-tools[charts]`) installs Plotly (and `nbformat`, which
  Plotly's notebook renderer needs). Plotly is only imported
  when a chart is drawn; without it `render_dataframe` raises `ConfigurationError` with the
  install command.
- `render_dataframe` expands `make-series` results (array cells) into points, including
  `anomalychart` arrays, refuses charts with more than 100 traces (`ConfigurationError`
  suggesting `top`/`where`), and draws string categories on a category axis.
- `PartialResultError.visualization` holds the raw render spec of the partial result.
- `%%kql` shows the chart for a query that ends in `render`, and takes `--table` to show the table
  instead. Without Plotly, for an unsupported chart type, or on any other error while drawing, it
  shows the table with one warning.

### Security

- Text from the data (category and series values, column names) and the render title and axis
  titles is HTML-escaped before Plotly sees it, so markup in telemetry such as `<a href>` is shown
  as text in titles, tick labels, legends and hover text. `$` is escaped too, so plotly.js cannot
  hand `$...$` text from the data to MathJax (TeX injection).
- An oversized or deeply nested render spec (`ymax=10**400`, `'['*100000`) is dropped instead of
  raising, and any failure reading a spec never loses the query's data.

### Docs

- README and `docs/api.md` document charts, `render_dataframe` and `%%kql --table`.

## 7.0.0 - 2026-10-28

### Breaking

- The `security_notebook_tools` logger no longer propagates to the root logger. Its DEBUG records
  carry raw KQL, identifiers and tracebacks, and a `logging.basicConfig` call or other root
  handler would have received them unredacted even without `debug=True`. Code that relied on a
  root handler to see the package's records no longer sees them. Attach a handler to the
  `security_notebook_tools` logger instead (it sees every record, DEBUG included, unredacted);
  `logging.getLogger("security_notebook_tools").propagate = True` restores the old routing with
  the same caveat. The content and location of `notebooks.log` are unchanged.
- The Sentinel cost guard rejects more queries (see Security). Newly rejected legitimate forms:
  a column reference in an `in`, `!in`, `in~`, `!in~`, `has_any` or `has_all` list unless it is
  `let`-bound (`x in (colA, "b")`); a `let` function, `view` or function alias named like a KQL
  keyword or operator or any part of a hyphenated operator (`let take = (...) {...}`,
  `let keep = ...`); a call to a name bound by `let`, a parameter or `as` that is not a `let`
  function, including a built-in name (`let min = 1; print min(2, 3)`); a call-like parameter
  value with no space before the bracket (`hint.shufflekey=Col(T)`); a `let` name used outside
  the `( )` or `[ ]` it was defined in; and a name bound by `as` anywhere but the `| as name`
  operator (`graph-to-table nodes as N`).

### Added

- `exec_query` and `exec_batch_query` take `raise_on_partial: bool = False` (Sentinel only; no
  effect on ADX). A partial result raises `PartialResultError`, a `QueryError` whose
  `partial_error` is the service error and `partial_data` the list of DataFrames received (each
  with `attrs["partial"]` True). In a batch the partial window raises, named, and is not retried
  or split.
- Every frame returned by `exec_query` and `exec_batch_query` has `df.attrs["partial"]`, a bool:
  True if Sentinel returned only a partial result, False otherwise, including on ADX. Batch
  frames also have `attrs["partial_windows"]`, the list of `(start, end)` UTC datetimes of the
  partial windows (empty if none). `merge_dataframe` always sets `attrs["partial"]` (True if any
  input was partial) and carries `partial_windows` if an input had it; `pivot_dataframe` carries
  both over from its input when present.

### Changed

- `exec_batch_query` emits one summary warning for the partial windows ("Batch query returned
  partial results for N of M windows ...", naming the first five) instead of one warning per
  window, which Python's warning de-duplication could hide. The totals are undercounted when
  this happens.

### Security

- The Sentinel cost guard failed open on queries that could read names it does not know (such
  as the built-in `_Im_*` / `_ASim_*` parsers or a table created after the table plans were
  read). It now checks the arguments of `let` functions named like KQL keywords or hyphenated
  operator parts, keeps a `let` inside `( )` or `[ ]` local to that group, checks every element
  of `in` / `has_any` / `has_all` lists rather than only the first, reads a spaced
  `project - keep(...)` as a call instead of the `project-keep` operator, rejects calls to
  bound names that are not `let` functions and call-like parameter values (`kind=keep(...)`),
  and lets only the `| as name` operator bind a name.
- `exec_batch_query` on Sentinel no longer keeps the cost guard's verdict for the whole batch:
  it lapses once the table plans it used are 5 minutes old, and the next window is checked
  again, so a table moved to a billed plan during a long batch is noticed.
- `format_dataframe` HTML-escapes column headers (all `MultiIndex` levels), index labels and
  index and column names. They used to render raw, so attacker-controlled telemetry (for example
  a value that became a column header through `pivot_dataframe`) could run script in the
  notebook output.
- `notebooks.log` writes control characters (ESC and other C0/C1 controls, DEL) and
  bidirectional override characters (U+202A to U+202E, U+2066 to U+2069, U+2028, U+2029) as
  visible escapes such as `\x1b` and `\u202e`; tab is kept.
- An existing `notebooks.log` with group or other permission bits is set to 0600 when opened.
- Returned frames no longer share nested `dynamic` dict, list and set values with the in-memory
  result cache, so changing them cannot alter later cached results.

### Docs

- The README and `docs/notebook-setup.md` now recommend installing by full commit SHA over a tag
  (tags can be moved) and say the tag and unpinned forms are less strict.
- New security guidance: `.env` is trusted input (it sets `ADX_CLUSTER_URI`, which accepts any
  Microsoft Kusto domain, and can set `HTTPS_PROXY`, `REQUESTS_CA_BUNDLE` / `SSL_CERT_FILE` and
  `PATH`); notebook outputs hold results, `debug=True` output and tracebacks, so strip them before
  sharing; the result cache is keyed on tenant, workspace and query, not on the `az` account, so
  call `clear_cache()` after changing account or permissions.

## 6.0.1 - 2026-10-26

### Changed

- `exec_batch_query` on Sentinel runs the cost guard once per batch instead of once per window:
  the first window sent is checked (table plans read, query analysed) and the other windows,
  which differ only in `BatchStart` and `BatchEnd`, are not checked again. This removes the
  per-window table-plan lookups (and their re-reads from Azure Resource Manager when a batch
  outlives the 5-minute table-plan cache) and the per-window "Cost guard passed" log line. The
  table plans read at the start of a batch hold until it ends; a new batch reads them again.

## 6.0.0 - 2026-10-26

### Breaking

- `exec_batch_query` with a period relative to now (`start` a `timedelta`, no `end`) now cuts
  its windows at multiples of `interval` from 1970-01-01 UTC (midnight UTC for the default
  1 day) instead of at `start`, so the first window is clipped as well as the last and there
  may be one window more. The period covered is unchanged. A per-window `summarize` without
  `merge_on` can therefore return one more row, and `BatchStart`/`BatchEnd` values differ.
  Absolute periods, and a `timedelta` `start` with an explicit `end`, are cut as before.

### Fixed

- Re-running `exec_batch_query` with a relative period (such as
  `exec_batch_query(kql, timedelta(days=30))`) no longer misses the result cache for every
  window: the windows used to be anchored to the exact current time, so their bounds changed on
  every run. Now only the first and last windows run again; the rest come from the cache, and
  windows remembered as timed out are split straight away on a re-run too.

## 5.3.0 - 2026-10-26

### Added

- `merge_dataframe(df, merge_on, agg_column, agg_func="sum", *, debug=False)`: the
  `merge_on`/`agg_column`/`agg_func` step of `exec_batch_query` on DataFrames you already have,
  without running a query. `df` is one DataFrame or a list of them (concatenated like batch
  windows, for example `exec_query` results over different periods). Logs to the new
  `security_notebook_tools.merge` logger.

## 5.2.0 - 2026-10-23

### Added

- Every `notebooks.log` line (and the `debug=True` cell output) now names the notebook that
  wrote it, in brackets after the logger:
  `2026-10-23T14:03:12.345Z INFO security_notebook_tools.query [hunt.ipynb]: ...`, so several
  notebooks sharing one log file can be told apart. The name is the notebook's file name only,
  taken from VS Code's `__vsc_ipynb_file__`, ipykernel's `__session__` or Jupyter Server's
  `JPY_SESSION_NAME`, sanitised and cut to 64 characters. When none is set the bracket is left
  out and the line is unchanged; everything up to the logger name and the `: ` before the
  message stays where it was.

## 5.1.0 - 2026-10-23

### Added

- `min_interval` keyword-only argument on `exec_batch_query` (default `None`: unchanged, a
  window that times out fails the batch). With a `timedelta`, a window that times out (HTTP
  504/408 or a timeout error code on either target, no answer within `timeout` plus 30 seconds
  on Sentinel, or a connection reset after the window ran for half of `timeout`) is split into two halves that run in time order as windows of their own,
  recursively, until a half would be shorter than `min_interval`; then the batch fails and the
  error names the smallest window tried. Each split is logged at WARNING. The result has the
  same shape as an unsplit run. `min_interval` must be positive and not longer than `interval`
  (`ConfigurationError` otherwise). With `cache=True` a window that timed out is remembered
  until `clear_cache()`, so a re-run splits it at once instead of waiting for another timeout.

- Sentinel queries and `exec_batch_query` now warn (a `UserWarning` plus a WARNING log line, no
  KQL text) when the time range starts more than a day before the Analytics retention
  (`retentionInDays`) of a
  table the query reads, for example 120 days on a table that keeps 90. The older rows are in
  long-term retention / the Sentinel data lake, which the cost guard keeps these queries away
  from, so they used to come back empty without a hint. The warning gives the cutoff date and
  says when the data is past the total retention as well. Nothing is skipped or raised and
  results are unchanged. No warning when the range is set in the query, the retention is
  unknown, or for ADX. It also fires for cached results; a batch warns once, not per window.

### Fixed

- A Sentinel request now has a total deadline of `timeout` plus 30 seconds. Before, only the
  HTTP read timeout applied, which restarts with every socket read, and azure-core also retries
  a 504 on a POST up to 3 times on its own, so one window could run for 15 to 20 minutes with
  `timeout=300`. A request that is not answered in time is abandoned (its helper thread ends
  when the SDK call does) and raises a timeout error instead of hanging.
- `exec_batch_query` no longer retries a connection reset (or connection timeout) that arrives
  after the window's attempt ran for at least half of `timeout`. That is a query cut off for being
  too slow, not a network blip, and each retry wasted another 4 to 15 minutes (30 minutes for one
  window). It now fails at once with a timeout error that says how long the window ran and
  suggests a smaller `interval` or a larger `timeout`. Early resets are still retried.
- ADX: HTTP 408/504 and timeout error codes raise `QueryTimeoutError` too (a `QueryError`, not
  retried), so `min_interval` also splits windows the cluster timed out. ADX still has no total
  request deadline: the Kusto client only sets a per-read socket timeout, so the deadline above
  is Sentinel only.
- Sentinel: HTTP 504, 408 and `GatewayTimeout` responses, a spent azure-core retry budget and a
  read timeout raise an internal `QueryTimeoutError` (a `QueryError`, not exported, not
  retried), so `except QueryError` still catches them. A timeout error code never overrides a
  429, 502 or 503, which stay throttling or transient errors, and a connect timeout is still a
  connection error.

## 5.0.0 - 2026-10-23

### Breaking

- Argument validation is stricter and happens before anything is sent (all `ConfigurationError`,
  except `format_dataframe`, which raises `ValueError`): `timeout` must be a positive `int` (a
  float, string or bool is rejected); `cache` and `debug` must be bool; `kql` must be a non-blank
  string; `exec_query`'s `timespan` must be a positive `timedelta` or a `(start, end)` /
  `(start, timedelta)` tuple of datetimes with a positive length; `exec_batch_query`'s `start`
  must be a datetime or timedelta, `end` a datetime or `None` and `interval` a `timedelta`;
  `format_dataframe`'s `df` must be a DataFrame. These used to fail deep in pandas or the SDK
  (reported as an unexpected `QueryError`) or were silently accepted.

## 4.0.0 - 2026-10-23

### Breaking

- `format_dataframe` no longer takes `column_styles`; passing it raises `TypeError`. Its one
  style, `"readable_numbers"`, is now always on: every numeric (`int`, `long`, `real`,
  `decimal`) column, recorded or inferred type alike, has its integer digits grouped with spaces
  (`1 000 000 000.00000`). The fraction is not grouped, and a `real` in exponent form (`1e+20`)
  is left as it is.

### Added

- `debug=False` keyword-only argument on `exec_query`, `exec_batch_query`, `format_dataframe` and
  `pivot_dataframe`, and `--debug` on `%%kql`. With it, the package's log records at DEBUG and
  above are also printed to that notebook cell's output while the call runs, unredacted (debug output is
  not written to the file; be careful when sharing a notebook saved with it), for the call and everything it calls (nested public calls and `exec_batch_query`'s
  worker threads); other calls, including concurrent ones, print nothing. DEBUG records are
  never written to `notebooks.log`. Off by default; the public API is otherwise unchanged.

### Changed

- The `security_notebook_tools` logger is now at DEBUG (the file handler stays at INFO), so a
  handler or `caplog` you attach to it sees DEBUG records too.

- Logging now covers every module with the same levels: DEBUG internal detail (never written),
  INFO an operation starting or completing, WARNING recoverable or refused, ERROR a failed
  operation. New child loggers: `config`, `format`, `pivot`, `magic`.
- Public functions (`exec_query`, `exec_batch_query`, `format_dataframe`, `pivot_dataframe`,
  `%%kql`) log their entry, a result summary (rows, columns, duration), and a failure exactly
  once: WARNING when the call was rejected (`ConfigurationError`, `UsageError`), ERROR when it
  failed. The ERROR lines that `_sentinel`, `_adx` and `_tablepolicy` wrote before every raise
  are gone, replaced by a WARNING for the failed dependency call. An unexpected error is still
  logged once, with its traceback.
- Every dependency call (Azure credential and clients, Log Analytics, Kusto, Azure Resource
  Manager, pandas, IPython) is logged with its duration; result cache hit, miss, bypass and
  uncached partial results, batch retries, exhausted retries and fail-fast cancellation, the cost
  guard passing (with the tables read) and `clear_cache` are logged at INFO or WARNING.
- WARNING and above from the `azure` SDK loggers are written to `notebooks.log` too. They now
  appear only there, not in the cell's stderr.
- `notebooks.log` is created with mode 0600, opened without following symbolic links, and
  written only if it is a regular file you own with a single link. The project root search no
  longer goes above your home directory and is cached per working directory.

### Fixed

- `timeout` above 300 seconds now takes effect on Sentinel queries. azure-core's HTTP read timeout
  (300 seconds by default) used to end the request before the server-side timeout; it is now set
  to `timeout` plus 30 seconds. ADX was not affected.

### Security

- `notebooks.log` never contains KQL text: queries are logged as `kql=hmac:<12 hex> len=<n>`
  (HMAC-SHA256 under a random per-process key). Result values, environment variable values,
  headers, tokens, URL query strings, `timespan` values (only durations and dates), the full ARM
  resource ID and the workspace, cluster host and database names (masked) are not logged either.
  Log fields are written only as plain numbers, dates and short identifier-like strings.
- Every line is redacted by the file formatter (tokens, `Authorization` values, URL query
  strings, key-like parameters, emails, IP addresses, GUIDs, home directory user names).
  Cookie and API key headers, camelCase and prefixed secret keys, and Azure resource path
  segments are masked too. Redaction input is capped at 4 KB per text, and line breaks in a
  message are escaped so a record stays on one line. SDK error messages are best effort:
  shortened, with quoted text (including `b'..'`, backticks and unbalanced quotes), known secret
  shapes and identifiers removed. Tracebacks no longer include source lines and their messages
  get the same treatment.

## 3.0.0 - 2026-10-23

### Breaking

- Logging is now always on and goes to a file. Every record at INFO and above from the
  `security_notebook_tools` logger is appended to `notebooks.log` in the project root (the nearest
  directory above the working directory with `.git` or `pyproject.toml`, else the working
  directory), one line each: `2026-10-23T14:03:12.345Z INFO security_notebook_tools.query: ...`.
  Nothing is printed to the notebook cell any more. `enable_logging`, `disable_logging`, the
  `verbose` parameter of every function and client method, and the `%%kql -v` flag are removed.
  Add `notebooks.log` to your `.gitignore`.
- `SENTINEL_WORKSPACE_RESOURCE_ID` is removed, with no fallback. Set three plain values instead,
  all required for `target="sentinel"`: `SENTINEL_SUBSCRIPTION_ID` (GUID),
  `SENTINEL_RESOURCE_GROUP` and `SENTINEL_WORKSPACE_NAME`. The package assembles the ARM
  resource ID itself. To migrate, split your old value
  `/subscriptions/<subscription-id>/resourceGroups/<group>/providers/Microsoft.OperationalInsights/workspaces/<name>`
  into those three parts. They must still name the same workspace as `SENTINEL_WORKSPACE_ID`.
  Errors now name the specific variable that is missing or invalid.

### Added

- Network and HTTP failures become package errors that explain the cause, instead of raw SDK
  tracebacks. A dropped connection (for example "[Errno 104] Connection reset by peer") raises
  `QueryConnectionError`, and the message says what it usually means and what to try. HTTP error
  messages gain a hint for 400, 401, 403, 404, 408, 413, 429, 5xx. ADX authentication and client
  errors are now `QueryError` too. The new classes derive from `QueryError`; they are not
  exported.
- Every SDK boundary (client setup, the query call, result conversion, the table-plan check) now
  maps its known errors to an explaining `QueryError`: service error codes (Log Analytics
  `SyntaxError`, `PathNotFoundError`, `InsufficientAccessError`, ...; Kusto
  `BadRequest_SyntaxError`, `BadRequest_EntityNotFound`, ...), a missing Azure CLI or login, and
  Sentinel partial results get hints. Any other exception is logged at ERROR with its traceback
  (to the `security_notebook_tools` logger), raised as a `QueryError` that chains it, and not
  retried by `exec_batch_query`. `ConfigurationError`, `KeyboardInterrupt` and `SystemExit` pass
  through unchanged.
- `exec_batch_query` retries any transient failure (connection errors, HTTP 429/502/503), not
  only throttling, with the same backoff and limit. The warning names the reason, and a window
  that still fails says it was retried.
- `pivot_dataframe(df, index, columns, values=None, *, agg_func="sum", fill_value=None,
  totals=False, max_columns=100)` pivots a result into one row per `index` key and one column per
  `columns` key, counting rows or aggregating `values`. The flat result keeps `kql_types` and goes
  straight into `format_dataframe`.
- `format_dataframe` shows the `Total` row and columns of a `pivot_dataframe(..., totals=True)`
  result in bold, set off by a rule. They are recorded in `df.attrs["pivot_totals"]`, so a row or
  column that merely contains or is named `Total` is not styled as a total.
- `format_dataframe` gains a keyword `column_styles: Mapping[str, str] | None = None` mapping
  column names to a display style. The one style, `"readable_numbers"`, groups the integer digits
  of a numeric (`int`, `long`, `real`, `decimal`) column with spaces: `1 000 000 000.00000`.
  Unknown styles or columns raise `ValueError`; a style on a column of a type it does not fit
  (such as a `string`) raises `TypeError`.
- Query result cache, on by default: `exec_query` and `exec_batch_query` gain a keyword
  `cache: bool = True` (before `verbose`), and `%%kql` gains `--no-cache`. Results are kept in
  memory for up to 32 distinct queries (least recently used dropped), keyed by target,
  connection settings, exact KQL, resolved time range and timeout. A hit sends no request. A
  relative time range (a `timedelta`, including the default last 1 day) is not re-evaluated, so a
  hit returns the data from when the query first ran. Failures and partial Sentinel results are
  not cached, and each call gets a copy. `exec_batch_query` caches each window separately, so a
  re-run with the same absolute `start`/`end` after a failure reuses the windows that succeeded.
  Pass `cache=False` for one fresh call.
- `clear_cache()` forgets cached results and also the cached clients, credentials and table
  plans, so the next query starts fresh.
- `exec_batch_query(kql, start, end=None, *, interval=timedelta(days=1), target, timeout,
  max_workers=1, merge_on=None, agg_column=None, agg_func="sum", verbose)` runs the same KQL once
  per consecutive time window and merges the results into one DataFrame, for queries too big for one
  run or needing a longer period. Each window defines `BatchStart` and `BatchEnd` in the query and,
  on Sentinel, is also sent as the API time range. The KQL must filter with `>= BatchStart` and
  `< BatchEnd` (half-open, so a boundary row is counted once); this is checked before any query, on
  both targets, and other comparisons of the two names are rejected. Aggregations
  run per window; the optional `merge_on`, `agg_column` and `agg_func` (default `"sum"`) keywords
  then group the merged rows and re-aggregate them (for example sum per-day counts by user),
  validated up front and against the first window's columns. `max_workers` (1 to 5, default 1) runs
  windows in parallel after the first one has run alone; 5 is the Log Analytics per-user concurrency
  limit, and ADX's limit is shared with other users. The first failure cancels the windows not yet
  started. A throttled window (HTTP 429) is retried up to 4 times with exponential backoff and
  jitter; other errors are not retried.
- `%%kql` IPython cell magic (`%load_ext security_notebook_tools`) for quick queries: write raw
  KQL in a cell and see the result rendered with `format_dataframe`. The DataFrame is not kept;
  use `exec_query` when you need it. Supports every `exec_query` option (`--timespan`,
  `--target`, `--timeout`, `--verbose`); `--timespan` accepts `1d`/`12h`/`30m`/`90s`/`1d12h` or
  a Python expression. IPython is only needed when the extension is loaded.
- `format_dataframe(df, *, max_rows=1000)` returns a pandas `Styler` that shows a query result
  the way Kusto returns it: values by KQL type, nulls blank, text left-aligned and numbers
  right-aligned. It shows at most 1000 rows with a caption; `max_rows=None` shows all of them.
- `exec_query` records each column's lowercase KQL type in `df.attrs["kql_types"]`, which
  `format_dataframe` uses.
- New runtime dependency `jinja2>=3.1`, which pandas' `Styler` needs.

### Fixed

- ADX queries that the service throttled (HTTP 429) escaped as a raw `KustoThrottlingError`
  instead of `QueryError`. They now raise a `QueryError` (the private subclass
  `QueryThrottledError`); Sentinel 429 responses raise it too.

### Docs

- `docs/notebook-setup.md` has a "Find the values with the Azure CLI" section with a command per
  environment variable and a snippet that prints ready-to-paste `.env` lines.

## 2.0.0 - 2026-10-22

### Breaking

- `SENTINEL_WORKSPACE_RESOURCE_ID` is now required for `target="sentinel"`: the workspace's ARM
  resource ID (`/subscriptions/<GUID>/resourceGroups/<group>/providers/
  Microsoft.OperationalInsights/workspaces/<name>`, validated strictly and case-insensitively).
  Add it to your `.env` or notebook configuration; `.env.example` shows the form. It must name
  the same workspace as `SENTINEL_WORKSPACE_ID` (checked against the workspace's `customerId`).
- Sentinel queries are restricted to tables on the Log Analytics Analytics plan (see Security),
  so queries that read Basic, Auxiliary or data lake tables, call any function that is neither
  a built-in KQL function nor defined with `let` (saved functions, ASIM parsers, `_Im_*`,
  `_ASim_*`, `_GetWatchlist()`), or use `search`, `find`, `union` with wildcards or
  cross-workspace functions are now rejected. The identity needs `tables/read` and
  `savedSearches/read` on the workspace (for example Log Analytics Reader).
- `ADX_CLUSTER_URI` must now be on a Kusto cluster domain (`*.kusto.windows.net`,
  `*.kusto.fabric.microsoft.com`, `*.kusto.azuresynapse.net` and the sovereign-cloud Kusto
  domains from `azure-kusto-data`'s trusted endpoints). The Sentinel data lake and the Log
  Analytics / Application Insights / Azure Monitor proxy hosts are rejected. ADX queries and
  commands using `cluster()`, `external_table()`, `externaldata`, escaped-name calls or
  data-reading `evaluate` plugins (including `python`, `r`, `ai_*`) are rejected.

### Security

- Cost guard for Sentinel: `exec_query` can only read Analytics-plan tables, so queries cause no
  per-GB-scanned charges from Basic, Auxiliary or Sentinel data lake data. Table plans and saved
  functions are read from Azure Resource Manager (cached for 5 minutes) and the KQL is checked
  client-side before it is sent. It fails closed: if the plans cannot be verified, nothing is
  sent. It is a conservative text analysis, so a guard rather than a guarantee; the README
  recommends table-level RBAC and budget alerts for a server-enforced limit.
- Cost guard details: only a list of known tabular operators may follow a pipe (anything else,
  such as `graph-merge`, is rejected), the tabular operands of every operator that has one are
  checked, table names must match the workspace's case exactly, and built-in functions are
  allowed by exact name.
- Azure Resource Graph stays usable: `arg("").<table>` (for example `arg("").Resources`) is
  accepted as a table source for `target="sentinel"` because Azure Resource Graph is free and
  read-only. Only an empty plain string and the documented ARG tables are allowed (matched
  case-insensitively); any other `arg(...)` is rejected. Azure Monitor documents this as a
  Preview feature with a 1,000-row cap; joins with Log Analytics tables need
  `hint.remote=left|right`.
- A shared KQL tokenizer now reads strings and comments for the guard and the time-range
  heuristic: verbatim strings (`@"C:\"`), multi-line strings and escaped names (`['name']`) are
  handled, and text it cannot read with certainty is refused.
- New `security_notebook_tools.tablepolicy` logger.
- ADX is strictly read-only. Only `.show` management commands are allowed (case-insensitive);
  any other command (`.drop`, `.set-or-replace`, `.ingest`, ...) now raises `ConfigurationError`
  before any request is made. This is enforced in `exec_query` and in the ADX client.
- Every ADX request, query or command, is sent with `request_readonly=True`; caller-supplied
  request properties cannot turn it off.
- Connection settings are validated on every call, raising `ConfigurationError` that names the
  variable: workspace ID must be a GUID; tenant ID a GUID or domain name; cluster URI an
  `https://<host>` URI with no user info, non-443 port, path, query or fragment; database name
  non-blank without control characters.
- README gains a Security section; install docs recommend pinning to a full commit SHA.

## 1.0.0 - 2026-10-22

### Breaking

- The pandas formatting helpers and their `verbose` option: `drop_empty_columns`,
  `parse_json_columns`, `expand_column`, `truncate_strings`, `format_timestamps`,
  `reorder_columns`, `summarize_df`, `display_df`. The `security_notebook_tools.formatting`
  logger no longer exists. The public API is now `exec_query`, `enable_logging` and
  `disable_logging`.

### Changed

- The `notebook` extra now installs only `ipykernel` (for registering a Jupyter kernel).
- Licensed under MIT; added `LICENSE` and project URLs to the package metadata.
- Time range messages now log under `security_notebook_tools.timerange` instead of
  `security_notebook_tools.sentinel`.
- README install instructions point at the `security-notebook-tools` GitHub repo.

### Added

- `CLAUDE.md` guide for AI agents.
- `docs/api.md` (API reference) and `docs/notebook-setup.md` (Jupyter and VS Code setup).
- Workspace config in `.vscode/` and an `.env.example` listing the connection variables.

## 0.1.0 - 2026-10-20

Initial release.

- `exec_query` runs KQL against Microsoft Sentinel (default) or Azure Data Explorer and returns
  the first result table as a pandas DataFrame. ADX management commands (KQL starting with `.`)
  are supported.
- Portal-style time range for Sentinel: a time filter in the KQL means no API time range is
  sent; otherwise `timespan` is used, defaulting to the last 1 day.
- Server-side `timeout` (default 300 seconds) for both targets.
- Azure CLI authentication, configured through `AZURE_TENANT_ID`, `SENTINEL_WORKSPACE_ID`,
  `ADX_CLUSTER_URI` and `ADX_DATABASE`.
- Formatting helpers: `drop_empty_columns`, `parse_json_columns`, `expand_column`,
  `truncate_strings`, `format_timestamps`, `reorder_columns`, `summarize_df`, `display_df`.
- Logging: `enable_logging`, `disable_logging` and `verbose=True` for notebook-friendly output.
