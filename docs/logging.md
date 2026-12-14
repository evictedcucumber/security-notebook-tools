# Logging and debug output

## Logging

Every log record at INFO and above is appended to `notebooks.log` in your project root (found by
walking up to the nearest `.git` or `pyproject.toml`; with neither, the working directory). The
file is created readable by you only (0600). Only the current UTC day is kept, and the file starts
over if it passes 10 MiB. Nothing
is printed to the notebook cell unless you ask for it with `debug=True` (see
[Debug output](#debug-output-in-the-cell)). Add `notebooks.log` to your `.gitignore`.

Each line is an RFC 3339 UTC timestamp, the level, the logger name, the notebook in brackets and
the message; tracebacks follow on the next lines:

```
2026-10-23T14:03:12.345Z INFO security_notebook_tools.sentinel [hunt.ipynb]: Running Sentinel query ...
```

The notebook name tells lines from several notebooks sharing the file apart. If the file cannot
be written (or the working directory no longer exists), the records are dropped and a
`RuntimeWarning` says so once; logging never breaks a query. Warnings and errors from the Azure SDK
(`azure.*`) go to the file too. The `azure` loggers still propagate to the root logger, so a root
handler you configure receives the SDK's records unredacted (its DEBUG output can include HTTP
headers).

| Level | Meaning |
| --- | --- |
| DEBUG | Internal detail. Never written to the file. |
| INFO | An operation starting or completing, with a result summary. |
| WARNING | Recoverable or refused: a failed dependency call, partial results, a rejected query. |
| ERROR | The operation failed and an exception reaches you. |

**Never logged:** KQL text (only a fingerprint, `kql=hmac:<12 hex> len=<n>`), result values,
environment variable values, HTTP headers, tokens and credentials. Workspace, cluster and
database names are masked. Quoted text in SDK error messages is stripped, not just redacted
(`'…'`). Every line is also redacted (tokens, query strings, email and IP
addresses, GUIDs, Azure resource path segments) and control characters are written as visible
escapes. SDK error messages are best effort: unquoted fragments may remain.

The `security_notebook_tools` logger does not propagate to the root logger, so a
`logging.basicConfig` handler does not receive its records. To capture them yourself, attach a
handler to that logger: it sees every record, DEBUG included, unredacted.

`logging.config.dictConfig` disables existing loggers by default (`disable_existing_loggers`).
Every public call switches the package loggers and the `azure` logger back on and reattaches the
file handler, so a `dictConfig` call cannot silence the log file.

## Debug output in the cell

Every function that runs or shows a query takes a keyword-only `debug=False`. With
`debug=True`, the package's log records at DEBUG and above are also printed to that cell's
output while the call runs, in the file's format but unredacted: KQL text, workspace IDs and
cluster URIs are shown in full.

```python
df = exec_query("SigninLogs | take 100", debug=True)
```

- It covers the call and everything it calls, including `exec_batch_query` worker threads. Other
  calls print nothing.
- DEBUG records are never written to `notebooks.log`; what the file gets is the same with or
  without `debug`.
- Be careful when sharing a notebook saved with debug output.

## Notebook outputs

An `.ipynb` stores query results, rendered tables, `debug=True` output and error tracebacks, and
errors can include raw service messages (UPNs, resource IDs, query fragments). Strip outputs (for
example with `nbstripout` or "Clear All Outputs") before committing or sharing a notebook, and
avoid `%xmode Verbose` with these calls.
