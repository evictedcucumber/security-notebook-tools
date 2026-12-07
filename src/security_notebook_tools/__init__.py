"""Query Microsoft Sentinel and Azure Data Explorer into pandas DataFrames.

Run ``az login`` first, set the connection environment variables (``SENTINEL_WORKSPACE_ID``,
``SENTINEL_SUBSCRIPTION_ID``, ``SENTINEL_RESOURCE_GROUP`` and ``SENTINEL_WORKSPACE_NAME``, or
``ADX_CLUSTER_URI`` and ``ADX_DATABASE``; optionally ``AZURE_TENANT_ID``), then:

    >>> from security_notebook_tools import exec_query
    >>> df = exec_query("SigninLogs | take 100")

Cost guard: Sentinel queries may only read Analytics-plan tables, checked client-side before the
query is sent. It is a best-effort check, not a guarantee (see ``docs/cost-guard.md``).

Logging: records at INFO and above go, redacted, to ``notebooks.log`` in the project root;
``debug=True`` on a call also prints its DEBUG records, unredacted, to the cell (see
``docs/logging.md``).

In a notebook, importing the package makes every displayed DataFrame show its row count above
the table.

See ``docs/`` and ``help(function)`` for details. Submodules are private and may change.
"""

from ._batch import exec_batch_query
from ._compare import compare_performance
from ._format import display_dataframe, display_dataframe_by, display_dataframes, show_row_counts
from ._merge import merge_dataframe
from ._pivot import pivot_dataframe
from ._query import (
    clear_cache,
    exec_query,
    exec_query_file,
    exec_query_replace,
    exec_query_runs,
)
from ._render import render_dataframe, render_dataframes
from ._transpose import transpose_dataframe

__version__ = "15.2.1"

show_row_counts()
del show_row_counts

__all__ = [
    "clear_cache",
    "compare_performance",
    "display_dataframe",
    "display_dataframe_by",
    "display_dataframes",
    "exec_batch_query",
    "exec_query",
    "exec_query_file",
    "exec_query_replace",
    "exec_query_runs",
    "merge_dataframe",
    "pivot_dataframe",
    "render_dataframe",
    "render_dataframes",
    "transpose_dataframe",
]


def __dir__() -> list[str]:
    # Keep tab completion / dir() limited to the public API (hides private submodules).
    return [*__all__, "__version__"]
