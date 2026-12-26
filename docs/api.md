# API reference

The public API is the names below, importable from `security_notebook_tools`; submodules are
private. This page has the details of each function and of what spans several. `help(name)` in a
notebook gives a short summary.

## Functions

Arguments are validated before anything runs; an invalid one raises `ConfigurationError` (see
[Errors](#errors)). Every function takes `debug=False`: if true, the call's DEBUG log records are
also shown in the cell output, unredacted and never written to the log file (see
[logging.md](logging.md)).

### `exec_query`

Run KQL on Sentinel (default) or Azure Data Explorer (ADX) and get a DataFrame.

```python
exec_query(kql, timespan=None, *, append=None, target="sentinel", timeout=300,
           cache=True, raise_on_partial=False, debug=False, profile=False,
           parse_dynamic=False) -> DataFrame
```

Sign in with `az login` first; connection details come from
[environment variables](#environment-variables).

| Argument | Meaning |
| --- | --- |
| `kql` | The query, a non-blank string. With `target="adx"`, text starting with `.` runs as a management command, but only `.show` commands are allowed. ADX requests are read-only. |
| `timespan` | Sentinel only: the time range. See [Time ranges](#time-ranges). `target="adx"` rejects it. |
| `append` | KQL added on a new line after `kql` for this call, such as `"\| sample 10"`. The combined text is what is checked, cached and run. Default none; otherwise a non-blank string. |
| `target` | `"sentinel"` (default) or `"adx"`. |
| `timeout` | Server-side timeout in seconds, both targets. A positive `int` (default 300). |
| `cache` | If true (default), identical queries are answered from memory. False always runs the query and neither reads nor stores a cached result. See [Caching](#caching). |
| `raise_on_partial` | If true, a partial result raises `PartialResultError` instead of returning with a warning. Default false. See [Errors](#errors). |
| `profile` | If true, also show the query's performance statistics (CPU, memory, cache, data scanned, execution time ...) as a table in the cell output. The query always runs fresh, as with `cache=False`, and on Sentinel bypasses the Log Analytics response cache. The returned DataFrame is unchanged. Default false. |
| `parse_dynamic` | If true, `dynamic` cells that hold JSON text (as Sentinel returns them) are replaced with the parsed value (`dict`, `list`, number ...) using `json.loads`; text that is not JSON is kept. Default false. |

**Cost guard.** On Sentinel, and on ADX with a workspace URL, a query may only read Analytics-plan
tables, because other plans bill per GB scanned. A query that fails the check, or whose table
plans cannot be read, is never sent. It is best effort, not a guarantee; see
[cost-guard.md](cost-guard.md).

**Returns** the first result table, or an empty DataFrame if the query returned none. Sentinel
datetime columns are UTC-aware and nested `dynamic` values are copies. Attributes:

- `df.attrs["kql_types"]`: each column's KQL type (`"long"`, `"dynamic"` ...).
- `df.attrs["visualization"]`: the render spec (the lower-case chart type plus the render
  properties), only if the query ends in `| render ...`. Draw it with
  [`render_dataframe`](#render_dataframe).
- `df.attrs["partial"]`: True if only partial data was returned (with a warning), else False.

A Sentinel `UserWarning` is emitted when the time range starts before a table's Analytics
retention (see [Time ranges](#time-ranges)).

**Raises** `ConfigurationError`, `QueryError` and, with `raise_on_partial=True`,
`PartialResultError`. See [Errors](#errors).

```python
from datetime import timedelta
from security_notebook_tools import exec_query

df = exec_query("SigninLogs | take 100")  # last 1 day by default
df = exec_query("SigninLogs | where TimeGenerated > ago(7d)")  # set in query
df = exec_query("SigninLogs | take 100", timedelta(days=7))  # explicit range
df = exec_query("SigninLogs", append="| sample 10")  # 10 sample rows
df = exec_query("Events | take 100", target="adx", timeout=600)
tables = exec_query(".show tables", target="adx")  # management command
# With ADX_CLUSTER_URI set to a workspace URL:
df = exec_query(
    "SigninLogs | where TimeGenerated > ago(7d)"
    " | make-series n=count() on TimeGenerated step 1h"
    " | extend (a, s, b) = series_decompose_anomalies(n)"
    " | render anomalychart with (anomalycolumns=a)",
    target="adx",
)
```

### `exec_query_file`

Run the KQL in a `.kql` file with `exec_query`.

```python
exec_query_file(path, timespan=None, *, append=None, target="sentinel", timeout=300,
                cache=True, raise_on_partial=False, debug=False, profile=False,
                parse_dynamic=False) -> DataFrame
```

`path` is a `str` or `os.PathLike` ending in `.kql` (any case); a relative path is resolved
against the current working directory, which in Jupyter is the notebook's folder. The file is read
as UTF-8 on every call (a leading byte order mark is dropped, line endings become LF), at most
4 MiB. Its text goes to `exec_query` with the other arguments, which behave as there, and the file
is not changed. The cache is keyed by the query text, so an edited file runs as a new query.

Returns what `exec_query` returns. Raises `ConfigurationError` if `path` is not a path, does not
end in `.kql`, cannot be read (missing, not a regular file, a null byte in the path, no
permission), is over 4 MiB or is not valid UTF-8, plus everything `exec_query` raises.

```python
df = exec_query_file("queries/failed_signins.kql")
df = exec_query_file("queries/failed_signins.kql", append="| sample 10")
```

### `exec_query_replace`

Run a query once per set of text replacements and get one DataFrame per run.

```python
exec_query_replace(kql, replace, values, timespan=None, *, append=None, target="sentinel",
                   timeout=300, cache=True, raise_on_partial=False, ignore_empty=False,
                   debug=False, parse_dynamic=False) -> list[DataFrame]
```

Each string in `replace` is a placeholder in the KQL, and the matching entry of `values` lists what
goes in its place, one value per run: run `n` replaces every placeholder with its `n`-th value.
Replacement happens in one pass, longest placeholder first (so `"TEST"` does not match inside
`"TEST1"`), and a value is never replaced again. The text is inserted as is, with no quoting. The
runs go one after another, each as an `exec_query` call with the replaced text. `append` is added
before the replacements are made. There is no `profile` argument.

| Argument | Meaning |
| --- | --- |
| `replace` | A placeholder, or a list of distinct placeholders: non-empty strings. Each must appear in the KQL. |
| `values` | For one placeholder, a string (one run) or a list of strings (one run each). For a list of placeholders, a list with one entry per placeholder, each a string or a list of strings; every entry must have the same number of strings, the number of runs. |
| `ignore_empty` | If true, empty `values` lists (no runs) are accepted: nothing is run and an empty list is returned. Default false: they raise. |

The other arguments are those of [`exec_query`](#exec_query); `timeout` applies per run.

Returns a list of DataFrames, one per run in the order of the values, each as `exec_query` returns
it. If a run fails, its error is raised and no list is returned. Raises `ConfigurationError` if
`replace` or `values` has the wrong shape or a placeholder is not in the KQL, plus everything
`exec_query` raises. Show the list with [`display_dataframes`](#display_dataframes) or
[`render_dataframes`](#render_dataframes).

```python
frames = exec_query_replace(
    "SigninLogs | where UserPrincipalName == 'USER' and AppDisplayName == 'APP'",
    ["USER", "APP"],
    [["alice@contoso.com", "bob@contoso.com"], ["Teams", "Outlook"]],
)  # two runs: alice and Teams, then bob and Outlook
```

### `exec_query_file_replace`

Run the KQL in a `.kql` file with `exec_query_replace`.

```python
exec_query_file_replace(path, replace, values, timespan=None, *, append=None, target="sentinel",
                        timeout=300, cache=True, raise_on_partial=False, ignore_empty=False,
                        debug=False, parse_dynamic=False) -> list[DataFrame]
```

The file is read once per call as for [`exec_query_file`](#exec_query_file), and its text must
contain every placeholder. Everything else, including the return value and errors, is as for
[`exec_query_replace`](#exec_query_replace).

```python
frames = exec_query_file_replace(
    "queries/signins_by_user.kql",  # contains 'USER'
    "USER",
    ["alice@contoso.com", "bob@contoso.com"],
)  # two runs: alice, then bob
```

### `exec_query_runs`

Run one query several times, profiled, to time it.

```python
exec_query_runs(kql, runs, timespan=None, *, append=None, target="sentinel", timeout=300,
                warmup=2, raise_on_partial=True, debug=False) -> list[DataFrame]
```

Runs go one after another and, as with `exec_query(..., profile=True)`, bypass every cache and
show no profile table. Pass the result to [`compare_performance`](#compare_performance).

| Argument | Meaning |
| --- | --- |
| `runs` | How many times to run the query, an `int` from 1 to 100. |
| `warmup` | Unmeasured runs done first and discarded, an `int` from 0 to 100 (default 2). They count against the service's query limits like any run. |
| `timeout` | Per run, in seconds (default 300). |
| `raise_on_partial` | Default **true** here: a partial run would skew the timings, and Log Analytics counts it as a failure, so repeating it can get the query blocked for several minutes. |

The other arguments are those of [`exec_query`](#exec_query). There are no `cache`,
`profile` or `parse_dynamic` arguments.

Returns `runs` independent DataFrames in run order. Each has the attributes of
`exec_query(..., profile=True)` plus `df.attrs["run"]`, the 1-based run number. If any run,
warm-up included, fails, its error is raised and no list is returned. Raises `ConfigurationError`
if `runs` or `warmup` is out of range, plus everything `exec_query` raises.

```python
a = exec_query_runs("SigninLogs | take 100", 5)
b = exec_query_runs("SigninLogs | where ResultType == 0 | take 100", 5)
compare_performance(a, b, labels=["all", "success"])
```

### `exec_batch_query`

Run one query once per consecutive time window over a long period and merge the results. Use it
when a query is too big for one run.

```python
exec_batch_query(kql, start, end=None, *, append=None, interval=timedelta(days=1),
                 min_interval=None, target="sentinel", timeout=300, max_workers=1,
                 merge_on=None, agg_column=None, agg_func="sum", cache=True,
                 raise_on_partial=False, debug=False, profile=False,
                 parse_dynamic=False) -> DataFrame
```

**Writing the query.** `BatchStart` and `BatchEnd` are `datetime` values defined in front of your
KQL; do not define them yourself. The window is half-open, so filter with
`TimeGenerated >= BatchStart and TimeGenerated < BatchEnd`. Both comparisons must appear, and any
other comparison of the two is rejected before any query is sent. The check is a text heuristic: it
cannot tell whether every table the query reads is filtered, so filter every `union` or `join`
side. On ADX the KQL must not start with `.` (management commands cannot be windowed).

Aggregations (`summarize`, `count`, `top` ...) run per window and are **not** combined by default.
Use `merge_on`, `agg_column` and `agg_func` to combine them, with functions that can be
re-combined: `"sum"` of counts or sums, `"min"`, `"max"`. A mean of means or a sum of `dcount` is
wrong. Only the first result table of each window is kept.

**Running.** Each window goes through the same checks as `exec_query`, including the Sentinel cost
guard. The first window runs alone, so a bad query fails once; the rest run in parallel when
`max_workers` is above 1 and there are more than 2 windows. The first failure stops the batch: no
further window starts, running ones give up before their next query or retry (a query already sent
runs to its end), and the earliest failure is raised. Transient errors are retried a few times,
waiting at most `timeout` seconds in total per window. Each window is cached separately (see
[Caching](#caching)).

| Argument | Meaning |
| --- | --- |
| `start` | A `datetime` (the start of the period), or a `timedelta` meaning that long before `end`. A naive datetime is UTC. A `timedelta` without `end` puts window boundaries on multiples of `interval` since the Unix epoch (UTC): the first window is shorter, and the others are the same on every run, so a re-run reuses them from the cache. |
| `end` | The end of the period, exclusive. Default now (UTC). A naive datetime is UTC. |
| `interval` | Length of each window (default 1 day). Positive, giving at most 10,000 windows. |
| `min_interval` | Split a window that times out into halves, down to this length, instead of failing the batch. Default none (no splitting). Positive and not longer than `interval`. |
| `max_workers` | Windows run at once, an `int` from 1 to 5 (default 1), the Log Analytics limit of concurrent queries per user. On ADX a high value can throttle other users of the cluster. |
| `merge_on` | Column name or names to group the merged rows by. Give it with `agg_column`. Non-empty, sharing no column with `agg_column`. |
| `agg_column` | Column name or names to aggregate. Give it with `merge_on`. |
| `agg_func` | How to aggregate every `agg_column` (default `"sum"`): a pandas `GroupBy.agg` function name (`"sum"`, `"min"`, `"max"`, `"mean"`, `"count"`, `"first"`, `"last"` ...) or a callable. An error without `agg_column`. |
| `cache` | If true (default), each window may be served from and kept in the result cache. False runs every window and keeps none. |
| `profile` | If true, every window runs fresh (as with `cache=False`) and statistics are collected as for `exec_query`: `df.attrs["profile"]` is a list with one dict per window, sorted by start, and a total table is shown in the cell output. Default false. |
| `parse_dynamic` | As for `exec_query`; done on the merged (and re-aggregated) result. Default false. |
| `raise_on_partial` | If true, a partial window (on ADX, a truncated one) fails the batch with `PartialResultError`. Default false: the partial data is kept and marked. |

`kql`, `append`, `target` and `timeout` are as for [`exec_query`](#exec_query). `append` applies
per window, so `"| sample 10"` gives up to 10 rows per window, and `timeout` applies to each
window.

**Returns** the window results concatenated in window order with a fresh index. Windows with no
rows are skipped; if every window is empty, the first window's empty result is returned.

- `df.attrs["kql_types"]` comes from the windows' results, adding columns that only later windows
  have.
- `df.attrs["visualization"]` is set when every window that returned a table has the same spec,
  and absent otherwise. It is dropped when `merge_on` and `agg_column` re-aggregate the rows.
- `df.attrs["partial"]` is always a bool: True if any window returned only a partial result, so
  the rows (and any totals) may be incomplete. `df.attrs["partial_windows"]` lists the
  `(start, end)` datetime tuples (UTC, in time order) of those windows, empty if none; a window
  split after a timeout is listed by its halves. Both are also set on an aggregated frame. After
  the batch one notice says how many windows were partial and which (the first five are named): in
  IPython as plain text in the cell's stderr, elsewhere as a `UserWarning`.
- With `merge_on` and `agg_column`: one row per distinct key sorted by the keys, the `merge_on`
  columns then the `agg_column` columns, and a fresh index. `kql_types` keeps the key types; an
  aggregated column keeps its type for `sum`, `min`, `max`, `first` and `last`, becomes `long` for
  `count`, `nunique` and `size`, `real` for `mean`, `median`, `std` and `var`, and has no entry
  otherwise. [`merge_dataframe`](#merge_dataframe) does the same step on data you already have.

**Raises**

- `ConfigurationError`: an invalid argument (type, range, more than 10,000 windows); KQL that does
  not filter on `>= BatchStart` and `< BatchEnd` or that defines or otherwise compares them; an ADX
  management command; inconsistent `merge_on`/`agg_column` or one naming a column missing from the
  result; or anything `exec_query` raises of that kind. If aggregating fails after the windows ran,
  the error's `partial_data` attribute holds the merged, not aggregated DataFrame.
- `QueryError`: a window failed. The message names the window and chains the original error, and
  says so if the window was retried. A window that timed out fails with the subclass
  `QueryTimeoutError` (see `min_interval`).
- `PartialResultError`: only with `raise_on_partial=True`. The message names the window;
  `partial_error` and `partial_data` are those of the window's error. Not retried.

```python
from datetime import datetime, timedelta
from security_notebook_tools import exec_batch_query

df = exec_batch_query(
    "SigninLogs"
    " | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    " | summarize n = count() by UserPrincipalName",
    timedelta(days=30),  # the last 30 days, one query per day
    merge_on="UserPrincipalName",
    agg_column="n",  # sum of the per-day counts: one row per user
)
df = exec_batch_query(
    "T | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd",
    datetime(2026, 1, 1),
    datetime(2026, 2, 1),
    interval=timedelta(hours=6),
    max_workers=3,
)
df = exec_batch_query(  # windows that time out are halved, down to 1 hour
    "T | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd",
    timedelta(days=90),
    interval=timedelta(days=5),
    min_interval=timedelta(hours=1),
)
```

### `compare_performance`

Compare the query-performance statistics of two or more queries side by side.

```python
compare_performance(*queries, labels=None, ignore_empty=False, debug=False) -> Styler
```

Run each query with `profile=True` first, or use [`exec_query_runs`](#exec_query_runs) for several
runs.

| Argument | Meaning |
| --- | --- |
| `*queries` | Two or more queries. Each is a DataFrame (one run) or a non-empty list or tuple of DataFrames (several runs) from `exec_query`, `exec_query_file`, `exec_query_runs` or `exec_batch_query` called with `profile=True`. |
| `labels` | One non-empty, distinct string per query in argument order, naming its column. Default `"Query 1"` ... `"Query N"`. |
| `ignore_empty` | If true, an argument that is an empty list or tuple is dropped with its label (`labels` still has one per argument); if fewer than two queries remain, an empty Styler is returned instead of raising. Default false: they raise. |

The table has one row per metric and a "Value" column per query (the median over its runs). "vs
best" is the change from the best query in that row, red only when the run ranges do not overlap.
In a notebook a short analysis below the table names the best query per category and overall.

Returns a pandas `Styler`; its `.data` is the numeric DataFrame with a (Section, Metric) row index
and (Label, Value / Spread / vs best) columns. Raises `ConfigurationError` for fewer than two
queries, an argument that is neither a DataFrame nor a non-empty list of them, a frame without a
profile (the message names the argument and run), or `labels` that are not distinct non-empty
strings matching the number of queries.

```python
a = exec_query_runs("SigninLogs | take 100", 5)
b = exec_query_runs("SigninLogs | where ResultType == 0 | take 100", 5)
compare_performance(a, b, labels=["all", "success"])
```

### `display_dataframe`

Show a result as a table formatted by KQL type, in the cell's output.

```python
display_dataframe(df, *, title=None, max_rows=1000, debug=False) -> None
```

The table is shown wherever the call is in the cell, so there is no need to wrap it in `display`;
call it several times or in a loop to show several tables. The `display_*` functions and
`render_dataframes` need an IPython kernel such as a Jupyter notebook and raise
`ConfigurationError` without one.

Values are shown the way Kusto returns them, by each column's KQL type: `long` and `int` as
integers (also when nulls made pandas store them as floats), `real` as the shortest float that
round-trips, `bool` as `true`/`false`, `datetime` as ISO 8601 with `Z` for UTC, `timespan` as
`[d.]hh:mm:ss[.fffffff]` and `dynamic` as single-line JSON. Nulls are empty cells. Integer parts
are grouped in threes with spaces (`1 000 000.5`). Text is left-aligned, numbers right-aligned,
and wide tables scroll horizontally. The types come from `df.attrs["kql_types"]`; columns without a
recorded type (for example ones you added) are typed from their dtype and values. A caption above
the table gives the row count.

The total row and columns of a [`pivot_dataframe`](#pivot_dataframe) result with `totals=True` are
shown bold and set off by a rule (the row also shaded). They are found from
`df.attrs["pivot_totals"]`, not by name, so an ordinary row or column called `"Total"` is
formatted like any other. The marking survives filtering and sorting; the row loses it once its
index label changes (for example after `reset_index`) or `max_rows` cuts it off.

| Argument | Meaning |
| --- | --- |
| `df` | The DataFrame to show, usually from `exec_query`. Not modified. |
| `title` | A heading above the table (HTML-escaped). Default none; `""` also shows none. |
| `max_rows` | Show at most this many rows (default 1000), the caption giving the total. `None` shows every row, which can make a notebook slow: pandas' cap of 262,144 cells is lifted for the table. |

Raises `ConfigurationError` if `df` is not a DataFrame, `title` is not a string, `max_rows` is not a
positive integer or `None`, or no IPython kernel is running.

```python
display_dataframe(df)
display_dataframe(df, title="Recent sign-ins")
display_dataframe(df, max_rows=None)  # every row
```

### `display_dataframe_by`

Show one headed, formatted table per distinct value of a column, in one cell output.

```python
display_dataframe_by(df, key, *, columns=None, sort_by=None, ascending=True, head=None,
                     tail=None, max_rows=1000, debug=False) -> None
```

Each heading is the value, rendered like a cell of its KQL type (HTML-escaped). Each table holds
that value's rows without the `key` column, formatted as by
[`display_dataframe`](#display_dataframe). Values appear in order of first appearance, so a query's
`order by` decides their order; row order is kept unless `sort_by` is given. Rows with a null `key`
are grouped under `(null)` and empty strings under `(empty)`, so no row is dropped; a value that is
literally the text `(null)` or `(empty)` is a group of its own with the same heading. A `df` with
no rows shows `No rows.`. At most the first 100 values are shown, with a warning.

| Argument | Meaning |
| --- | --- |
| `key` | The column to split on. |
| `columns` | Column name(s) to show in each table, in this order; may include `key`. Default every column but `key`. `[]` shows only each table's row count. |
| `sort_by` | Column name(s) to sort each table's rows by; they need not be shown. Ties keep their order and nulls go last. Default keeps the row order. |
| `ascending` | A bool (default true), or one bool per `sort_by` column. |
| `head` | Show only the first this many rows of each table, after sorting, with a caption giving its total. Default none (up to `max_rows`). |
| `tail` | As `head`, but the last rows. Not together with `head`. |
| `max_rows` | At most this many rows per table (default 1000), with a caption giving its total. `None` shows every row. |

Raises `ConfigurationError` if `df` is not a DataFrame, `key` or a name in `columns` or `sort_by`
does not name exactly one column or is repeated, the `sort_by` values cannot be compared,
`ascending` is not a bool or one bool per `sort_by` column, `head`, `tail` or `max_rows` is not a
positive integer or `None`, both `head` and `tail` are given, or no IPython kernel is running.

```python
df = exec_query("SigninLogs | summarize n = count() by ResultType, UserPrincipalName")
display_dataframe_by(df, "ResultType")
display_dataframe_by(df, "ResultType", columns=["UserPrincipalName"])
display_dataframe_by(df, "ResultType", sort_by="n", ascending=False, head=10)
```

### `display_dataframes`

Show each DataFrame of a list with `display_dataframe`, in order.

```python
display_dataframes(dfs, *, titles=None, max_rows=1000, ignore_empty=False, debug=False) -> None
```

Use it on the list `exec_query_replace` or `exec_query_runs` returns. The arguments are checked
before any table is shown.

| Argument | Meaning |
| --- | --- |
| `dfs` | A list or tuple of DataFrames. An empty one shows nothing. |
| `titles` | One heading per frame, in order, each a string or None (no heading). Default none. |
| `max_rows` | As for `display_dataframe`, applied to every frame. |
| `ignore_empty` | If true, an empty `titles` list is accepted and treated as None. Default false: it raises. |

Raises `ConfigurationError` if `dfs` is not a list or tuple, `titles` is not a list or tuple with one
entry per frame, `ignore_empty` is not a bool, `display_dataframe` raises for a frame, or no IPython
kernel is running.

```python
users = ["alice@contoso.com", "bob@contoso.com"]
frames = exec_query_replace("SigninLogs | where UserPrincipalName == 'U'", "U", users)
display_dataframes(frames, titles=users)
```

### `render_dataframe`

Draw the chart a query asked for with `| render <charttype>`. Needs the optional `charts` extra; see
[Install](../README.md#install).

```python
render_dataframe(df, *, title=None, hidden=None, debug=False) -> plotly.graph_objects.Figure
```

`exec_query` and `exec_batch_query` store the render operator's chart type and properties in
`df.attrs["visualization"]`; this draws them with Plotly. Jupyter renders the returned figure when
it is the last expression in a cell; call `.show()` elsewhere.

| Argument | Meaning |
| --- | --- |
| `df` | A result with `attrs["visualization"]`. Not modified. |
| `title` | The chart's title, replacing any `title` in the render properties (escaped like them). Default none keeps the render's title; `""` draws none. |
| `hidden` | A legend entry, or a list of them, to start switched off (a click draws them): a y column, a series value, `series: column` when there are several y columns, or a `piechart` slice. A name the legend lacks warns. The legend is shown whenever an entry is hidden. Default none. |

Supported chart types. Where the render names no columns, x is `xcolumn` or the first column (for
`timechart`, the first datetime column), y is `ycolumns` or every numeric column that is not x, and
`series` or the remaining non-numeric columns split the data into one line or bar group per value:

| Chart type | Drawn as |
| --- | --- |
| `timechart`, `linechart` | Lines. |
| `areachart` | Filled lines; `kind=stacked` or `stacked100` stacks them. |
| `stackedareachart` | Stacked areas (`kind=stacked100` for percentages). |
| `columnchart`, `barchart` | Vertical and horizontal bars. `kind` `default` or `unstacked` groups them, `stacked` stacks them, `stacked100` stacks to 100%. |
| `piechart` | The x column labels the slices, the first y column sizes them. |
| `scatterchart` | Markers. |
| `anomalychart` | Lines, with a marker on the first y column wherever an `anomalycolumns` column of the same row (or array element, for `make-series`) is not zero. |
| `card` | The first column of the first row as a single value. |
| `table` | A Plotly table of the whole frame. |

A `make-series` result (one row per series, with the x axis and every aggregate as an array) is
expanded first: each row's arrays are exploded together and scalar columns such as the `by` key
become the series. A chart is limited to 100 traces (series values times y columns). A chart or
table draws at most the first 10,000 rows, with a warning.

Honoured render properties: `title`, `xtitle`, `ytitle`, `legend=hidden`, `ymin` and `ymax` (both
needed), `xmin` and `xmax` (numeric x, both needed), `xaxis` and `yaxis` (`log` or `linear`; in a
`barchart`, `xaxis` is the category axis), and `accumulate`. `ysplit` is ignored. Any other chart
type (`pivotchart`, `ladderchart`, `timepivot`, `3Dchart`, `treemap`, `sankey`, `plotly` ...) is
refused, and figure JSON in the data is never interpreted.

Charts use a dark theme with the Dracula colours (a changed `plotly.io.templates.default` is used
instead) and the legend sits below the chart; both can be changed on the figure.

Raises `ConfigurationError` if `df` is not a DataFrame, `title` or `hidden` has the wrong type,
`df` has no `attrs["visualization"]`, its chart type is not supported, a column the render names is
not in `df`, no column can be plotted, Plotly is not installed (the message gives the install
command), a `make-series` row has arrays of unequal lengths, there are more than 100 traces, or a
`card` is drawn from an empty frame.

```python
df = exec_query("SigninLogs | summarize n = count() by bin(TimeGenerated, 1h) | render timechart")
render_dataframe(df)
render_dataframe(df, title="Sign-ins per hour")
render_dataframe(df, hidden="n")  # starts switched off; click "n" in the legend
```

### `render_dataframes`

Draw the chart of each DataFrame of a list with `render_dataframe`, in order.

```python
render_dataframes(dfs, *, titles=None, hidden=None, ignore_empty=False, debug=False) -> None
```

Use it on the list `exec_query_replace` or `exec_query_runs` returns. Every chart is built before
any is shown, so an error shows none, and each is then shown in the cell's output (a list of
figures returned from a cell would not be drawn).

| Argument | Meaning |
| --- | --- |
| `dfs` | A list or tuple of DataFrames, each with `attrs["visualization"]`. An empty one shows nothing. |
| `titles` | One chart title per frame, in order, each as `title` of `render_dataframe` (None keeps the render's title). Default none. |
| `hidden` | As for `render_dataframe`, applied to every chart. |
| `ignore_empty` | If true, an empty `titles` list is accepted and treated as None. Default false: it raises. |

Raises `ConfigurationError` if `dfs` is not a list or tuple, `titles` is not a list or tuple with one
entry per frame, `ignore_empty` is not a bool, `hidden` has the wrong type, `render_dataframe` raises
for a frame, or no IPython kernel is running.

```python
apps = ["Teams", "Outlook"]
frames = exec_query_replace(
    "SigninLogs | where AppDisplayName == 'APP'"
    " | summarize n = count() by bin(TimeGenerated, 1h) | render timechart",
    "APP",
    apps,
)
render_dataframes(frames, titles=apps)
```

### `pivot_dataframe`

One row per key, one column per value of another key.

```python
pivot_dataframe(df, index, columns, values=None, *, agg_func="sum", fill_value=None,
                totals=False, max_columns=100, debug=False) -> DataFrame
```

Without `values` the cells count the rows of each combination (missing combinations are 0, typed
`long`). With `values` the cells aggregate those columns with `agg_func`; missing combinations are
null unless `fill_value` is given. Null keys are kept as their own group, and rows and columns are
sorted by key. `df` is not modified.

| Argument | Meaning |
| --- | --- |
| `index` | Column name(s) whose distinct values become the rows. |
| `columns` | Column name(s) whose distinct values become the new columns. |
| `values` | Column name(s) to aggregate into the cells. None counts rows. |
| `agg_func` | A pandas aggregation name (`"sum"` default, `"mean"`, `"max"`, `"nunique"` ...) or a callable, applied to `values`. Not allowed without `values`. |
| `fill_value` | Cell value for combinations with no rows. Not allowed without `values` (which fills with 0). |
| `totals` | Add a `"Total"` column (per row) and a `"Total"` row (per column, shown in the first `index` column), aggregated with the same function over the underlying rows. With several `values` the total columns are `"<value>_Total"`. [`display_dataframe`](#display_dataframe) marks them. |
| `max_columns` | Raise instead of building more than this many value columns (totals not counted), guarding against a high-cardinality `columns` key. Default 100; `None` disables. |

Returns a flat DataFrame with a new `RangeIndex`: the `index` columns, then one string-named column
per distinct `columns` key (`"(null)"` for a null key, several `columns` joined with `"_"`,
prefixed `"<value>_"` when several `values` are given). Integer cells stay integers (`Int64`, null
where a combination is missing). `kql_types` keeps the `index` types and types the cells by
`agg_func` as [`merge_dataframe`](#merge_dataframe) does (unknown for a callable). If `df` has no
rows, only the `index` columns (and `"Total"` if requested). `attrs["partial"]` and
`attrs["partial_windows"]` are copied from `df` when present.

Raises `ConfigurationError` if a name is empty, repeated, used in more than one of `index`,
`columns` and `values`, missing from `df` or repeated in it; `agg_func` or `fill_value` is given
without `values`; `max_columns` is not a positive integer or `None`; `totals` is not a bool; there
are more columns than `max_columns`; a generated header equals an `index` column or another header;
or pandas cannot aggregate.

```python
df = exec_query("SigninLogs | project UserPrincipalName, ResultType, Duration")
display_dataframe(pivot_dataframe(df, "UserPrincipalName", "ResultType"))
by_user = pivot_dataframe(
    df, "UserPrincipalName", "ResultType", "Duration", agg_func="mean", totals=True
)
display_dataframe(by_user)
```

### `merge_dataframe`

Group DataFrames by key columns and aggregate, without running a query.

```python
merge_dataframe(df, merge_on, agg_column, agg_func="sum", *, ignore_empty=False,
                debug=False) -> DataFrame
```

This is the `merge_on`/`agg_column`/`agg_func` step of [`exec_batch_query`](#exec_batch_query) on
data you already have, such as several `exec_query` results over different periods or workspaces. A
list of DataFrames is concatenated first. Null keys are kept as their own group, as in KQL. Other
columns are dropped. `df` is not modified.

Rows that are already aggregates can only be re-combined with functions that compose (`"sum"` of
counts or sums, `"min"` of mins, `"max"` of maxes). A mean of means, a sum of `dcount` or a
`nunique` of per-period values is wrong; for an average, aggregate the sum and the count with
`"sum"` and divide in pandas.

| Argument | Meaning |
| --- | --- |
| `df` | A DataFrame, or a list (any sequence) of DataFrames. |
| `merge_on` | Column name(s) to group by. Non-empty, sharing no column with `agg_column`. |
| `agg_column` | Column name(s) to aggregate. |
| `agg_func` | As for `exec_batch_query`: a pandas `GroupBy.agg` name (default `"sum"`) or a callable. |
| `ignore_empty` | If true, an empty list or tuple for `df` gives an empty DataFrame with the `merge_on` then `agg_column` columns. Default false: it raises. |

Returns a new DataFrame with one row per distinct key sorted by the keys, the `merge_on` columns
then the `agg_column` columns, and a fresh index. `attrs["kql_types"]` is typed as for
`exec_batch_query`. `attrs["partial"]` is True if any input had it True.

Raises `ConfigurationError` if `df` is not a DataFrame or a non-empty sequence of them, `merge_on`
or `agg_column` is empty, not column names, repeated or overlapping, `agg_func` is not a name or
callable, a named column is not in the DataFrame, or pandas cannot aggregate.

```python
from datetime import datetime

kql = "SigninLogs | summarize n = count() by UserPrincipalName"
jan = exec_query(kql, timespan=(datetime(2026, 1, 1), datetime(2026, 2, 1)))
mar = exec_query(kql, timespan=(datetime(2026, 3, 1), datetime(2026, 4, 1)))
both = merge_dataframe([jan, mar], "UserPrincipalName", "n")  # one row per user
raw = exec_query("SigninLogs | project UserPrincipalName, AppDisplayName")
apps = merge_dataframe(raw, "UserPrincipalName", "AppDisplayName", "nunique")
```

### `transpose_dataframe`

Swap rows and columns without aggregating.

```python
transpose_dataframe(df, *, debug=False) -> DataFrame
```

Every column becomes a row and every row becomes a column. The first column, `"Column"`, holds the
old column names; each further column is one old row, named by its index label. To name the new
columns by a column's values, make it the index first with `df.set_index(name)`. `df` is not
modified.

Returns a new DataFrame. If `df` has no rows, only the `"Column"` column. Only the first 1000 rows
are used, with a warning. `attrs["partial"]` is copied from `df` when present. Raises
`ConfigurationError` if `df` is not a DataFrame, or two index labels give the same column name or
one gives `"Column"`.

```python
df = exec_query("SigninLogs | take 2")
display_dataframe(transpose_dataframe(df))  # one row per field
counts = exec_query("SigninLogs | summarize n = count() by UserPrincipalName")
transpose_dataframe(counts.set_index("UserPrincipalName"))  # one column per user
```

### `clear_cache`

Forget cached query results, clients, credentials and table plans.

```python
clear_cache() -> None
```

The next query fetches fresh data, creates new clients and credentials, and re-reads the Sentinel
table plans. It also forgets which batch windows timed out (see `min_interval` of
[`exec_batch_query`](#exec_batch_query)), so they are tried whole again. The old clients are
closed: a request already sent still finishes, but a query of another thread that has not sent yet
fails with a `QueryError`, so do not call it while a batch is running. Every step runs; if some
fail, the first error is raised after the rest. See [Caching](#caching) for when to call it.

## Environment variables

Read on every call, so changing `os.environ` takes effect immediately. An empty variable counts
as unset; an invalid value raises `ConfigurationError` naming it.
[notebook-setup.md](notebook-setup.md) shows Azure CLI commands that print every value.

| Variable | Used for | Required |
| --- | --- | --- |
| `SENTINEL_WORKSPACE_ID` | Sentinel workspace ID (a GUID) | `target="sentinel"` |
| `SENTINEL_SUBSCRIPTION_ID` | Subscription ID (a GUID) of the workspace (used by the cost guard) | `target="sentinel"` |
| `SENTINEL_RESOURCE_GROUP` | Resource group name of the workspace (used by the cost guard) | `target="sentinel"` |
| `SENTINEL_WORKSPACE_NAME` | Log Analytics workspace name, not the ID; must be the workspace of `SENTINEL_WORKSPACE_ID` | `target="sentinel"` |
| `ADX_CLUSTER_URI` | ADX cluster URI (`https://<host>`), or the URL of one workspace (below) | `target="adx"` |
| `ADX_DATABASE` | ADX database; not needed on a workspace URL | `target="adx"` on a cluster |
| `AZURE_TENANT_ID` | Tenant for the Azure CLI credential (GUID or domain name) | No (the CLI's current tenant) |

The cluster URI must be a Kusto cluster (`*.kusto.windows.net` and the other Kusto domains) or
the workspace URL below; see [cost-guard.md](cost-guard.md#security) for why other hosts are
rejected.

**Workspace URL.** Set `ADX_CLUSTER_URI` to
`https://adx.monitor.azure.com/subscriptions/<GUID>/resourcegroups/<group>/providers/microsoft.operationalinsights/workspaces/<name>`
(or the same path on `https://ade.loganalytics.io`) to run ADX-only KQL such as
`render anomalychart` on Sentinel data with `target="adx"`. `ADX_DATABASE` and the `SENTINEL_*`
variables are then not used, and every query passes the [cost guard](cost-guard.md#cost-guard).

## Time ranges

For `target="sentinel"`, `exec_query` takes `timespan`: a `timedelta` (the period ending now), a
`(start, end)` tuple of datetimes, or a `(start, timedelta)` tuple (a naive datetime is UTC).
`target="adx"` rejects it; filter on time in the KQL.

| KQL has a time filter | `timespan` given | Result |
| --- | --- | --- |
| Yes | No | No API time range is sent |
| No | No | Last 1 day |
| No | Yes | `timespan` is used |
| Yes | Yes | Both apply (the narrower wins) and a warning is logged |

A time filter is a `where` or `filter` clause on `TimeGenerated`, `Timestamp` or a time function
such as `ago()`. One anywhere in the query counts for the whole query, so filter every table the
query reads or pass `timespan`. A filter the check cannot see, such as one inside a stored function
or saved query, is missed: pass `timespan` then.

Rows older than a table's Analytics retention are in long-term retention, which these queries
cannot read; a warning says so when the range reaches back further.

## Caching

Query results are cached in memory (on by default) for `exec_query` and for each window of
`exec_batch_query`.

- Results are cached per signed-in Azure CLI account, so `az login` or `az account set` needs no
  `clear_cache()`. After a permission change, call `clear_cache()`.
- A relative range (a `timedelta`, including the default last 1 day) is fixed when the query first
  runs, so a repeat returns the data from then. Use absolute datetimes, `cache=False` for one
  call, or `clear_cache()` for current data.
- Failures, partial results and very large results are not cached. A hit sends no query.
- Each batch window is cached separately, so re-running `exec_batch_query` after a failure
  runs only the windows that are missing. Partial windows and windows ending less than 30 minutes
  before now are not cached.

```python
df = exec_query("SigninLogs | take 100")  # runs the query
df = exec_query("SigninLogs | take 100")  # served from the cache
df = exec_query("SigninLogs | take 100", cache=False)  # runs again
```

## Row count

Once the package is imported in a notebook, `display(df)` (or `df` as the last expression of a
cell) shows the row count, such as `1,234 rows`, above the table. This applies to every
`pandas.DataFrame` in the kernel, because the package replaces IPython's HTML formatter for them;
outside IPython nothing changes. `display_dataframe` and `display_dataframe_by` show the count as
a caption of their own.

## Errors

The exception classes are not exported: catch `ValueError` for configuration problems and
`Exception` for service failures. The message explains the cause and a hint.

- `ConfigurationError` (also a `ValueError`): an invalid argument, environment variable or KQL,
  an unreadable `.kql` file, or a query the cost guard rejects. Raised before the query is sent,
  except when merging the windows of `exec_batch_query` fails.
- `QueryError`: the service rejected or failed the query, or the table plans could not be verified
  (the query is then not sent). The subclasses `QueryThrottledError`, `QueryConnectionError` and
  `QueryTransientError` mark failures worth retrying, and `QueryTimeoutError` a window of
  `exec_batch_query` that timed out.
- `PartialResultError` (a `QueryError`): only with `raise_on_partial=True`, when the service
  returned some data and an error, or ADX truncated the result at its row or size limit.
  `partial_error` holds the service error and `partial_data` the list of DataFrames received so
  far, each with `attrs["partial"]` True.

Without `raise_on_partial`, a partial result is returned with a warning and
`df.attrs["partial"]` set to True.

## `__version__`

```python
import security_notebook_tools

security_notebook_tools.__version__  # "17.1.2"
```
