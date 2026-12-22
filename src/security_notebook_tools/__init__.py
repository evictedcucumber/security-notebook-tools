"""Query Microsoft Sentinel and Azure Data Explorer from notebooks and get pandas DataFrames.

    >>> from security_notebook_tools import exec_query
    >>> df = exec_query("SigninLogs | take 100")

See ``docs/api.md`` for the function reference and ``docs/notebook-setup.md`` for setup.
Importing the package makes every displayed DataFrame show its row count. Submodules are private.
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
    exec_query_file_replace,
    exec_query_replace,
    exec_query_runs,
)
from ._render import render_dataframe, render_dataframes
from ._transpose import transpose_dataframe

__version__ = "17.1.0"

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
    "exec_query_file_replace",
    "exec_query_replace",
    "exec_query_runs",
    "merge_dataframe",
    "pivot_dataframe",
    "render_dataframe",
    "render_dataframes",
    "transpose_dataframe",
]


def __dir__() -> list[str]:
    # Hide private submodules from dir() and tab completion.
    return [*__all__, "__version__"]
