# Logging and debug output

## Logging

Every log record at INFO and above is appended to `notebooks.log` in your project root (the
nearest parent with a `.git` or `pyproject.toml`; otherwise the working directory). The file is
readable by you only, keeps the current UTC day, and starts over past 10 MiB. Add it to your
`.gitignore`. Nothing is printed to the notebook unless you pass `debug=True`.

Each line has a UTC timestamp, the level, the logger, the notebook name and the message:

```
2026-10-23T14:03:12.345Z INFO security_notebook_tools.sentinel [hunt.ipynb]: Running Sentinel query ...
```

If the file cannot be written, records are dropped and a `RuntimeWarning` says so once; logging
never breaks a query.

**Never logged:** KQL text (only a fingerprint, `kql=hmac:<12 hex> len=<n>`), result values,
environment variable values, HTTP headers, tokens and credentials. Workspace, cluster and
database names are masked, and every line is redacted. SDK error messages are best effort:
unquoted fragments may remain.

Only the file is redacted. A handler you attach to the `security_notebook_tools` logger, or to the
root logger for the Azure SDK's `azure.*` records, receives them unredacted.

## Debug output

Every function that runs or shows a query takes a keyword-only `debug=False`. With `debug=True`,
the DEBUG and above records of that call are printed in its cell, **unredacted**: KQL text,
workspace IDs and cluster URIs appear in full. They are never written to `notebooks.log`.

```python
df = exec_query("SigninLogs | take 100", debug=True)
```

## Notebook outputs

An `.ipynb` stores query results, rendered tables, `debug=True` output and error tracebacks, and
errors can include raw service messages (UPNs, resource IDs, query fragments). Strip outputs (for
example with `nbstripout` or "Clear All Outputs") before committing or sharing a notebook, and
avoid `%xmode Verbose` with these calls.
