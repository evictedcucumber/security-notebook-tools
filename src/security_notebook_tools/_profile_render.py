"""Readable display of query profiles: a summary table with bars, and a batch window table."""

from __future__ import annotations

import logging
import math
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Any, NamedTuple

import pandas as pd
from pandas.io.formats.style import Styler

from ._log import describe_exception
from ._util import _in_ipython, _parse_timespan

logger = logging.getLogger("security_notebook_tools.profile_render")

CAPTION = "Query profile"
MAX_WINDOW_ROWS = 200
BAR_COLOR = "#7fb3e6"
_NO_STATISTICS = "the service returned no statistics"
_FOOTER = "All values: df.attrs['profile']"


def _normalise(key: str) -> str:
    """Lowercase ``key`` without ``_``, spaces and a leading ``query.``."""
    text = key.lower().replace("_", "").replace(" ", "")
    return text.removeprefix("query.")


def fmt_count(value: float) -> str:
    """A number with digits grouped by spaces: ``1 234 567``."""
    return f"{round(value):,}".replace(",", " ")


def fmt_bytes(value: float) -> str:
    """Bytes scaled to B, KiB, MiB, GiB or TiB with one decimal."""
    if abs(round(value)) < 1024:
        return f"{round(value)} B"
    for unit in ("KiB", "MiB", "GiB"):
        value /= 1024
        if abs(round(value, 1)) < 1024:
            return f"{value:.1f} {unit}"
    return f"{value / 1024:.1f} TiB"


def fmt_seconds(value: float) -> str:
    """A duration: ms below 1 s, 3 significant digits below 100 s, whole seconds above."""
    if value * 1000 < 999.5:
        return f"{value * 1000:.3g} ms"
    return f"{value:.3g} s" if value < 100 else f"{fmt_count(value)} s"


class Stats:
    """A flat profile looked up by normalised key, remembering which keys were read."""

    def __init__(self, profile: dict[str, Any], shape: tuple[int, int] | None = None) -> None:
        self.shape = shape
        self.used: set[str] = set()
        self._items: dict[str, tuple[str, Any]] = {}
        for key, value in profile.items():
            self._items.setdefault(_normalise(key), (key, value))

    def get(self, name: str) -> Any:
        if name not in self._items:
            return None
        key, value = self._items[name]
        self.used.add(key)
        return value

    def number(self, name: str) -> float | None:
        """A finite number (bools excluded), or None."""
        value = self.get(name)
        if not isinstance(value, int | float) or isinstance(value, bool):
            return None
        return float(value) if math.isfinite(value) else None

    def seconds(self, name: str) -> float | None:
        value = self.get(name)
        if (span := _parse_timespan(value)) is not None:
            return span.total_seconds()
        return self.number(name)

    def indexes(self, prefix: str) -> list[int]:
        found = [
            k.removeprefix(prefix + "[").split("]", 1)[0]
            for k in self._items
            if k.startswith(prefix + "[")
        ]
        return sorted({int(i) for i in found if i.isdigit()})


class Row(NamedTuple):
    section: str
    metric: str
    value: str
    share: float | None = None


Getter = Callable[[Stats], float | None]
Builder = Callable[[Stats], "tuple[str, float | None] | None"]
LOWER, HIGHER, NEUTRAL = -1, 1, 0
FORMATS: dict[str, Callable[[float], str]] = {
    "seconds": fmt_seconds,
    "bytes": fmt_bytes,
    "count": fmt_count,
    "percent": "{:.1f}%".format,
}


class Metric(NamedTuple):
    """One row of the profile summary and of the performance comparison."""

    section: str
    name: str
    unit: str
    direction: int
    get: Getter | None  # None: not a number, so left out of the comparison
    build: Builder | None = None  # the summary's cell, when it is not just the formatted number
    summary_name: str | None = None  # the summary's row name, when it differs

    def cell(self, stats: Stats) -> tuple[str, float | None] | None:
        """The value and share the summary shows, or None without data."""
        if self.build is not None:
            return self.build(stats)
        value = self.get(stats) if self.get is not None else None
        return None if value is None else (FORMATS[self.unit](value), None)


def _number(key: str) -> Getter:
    return lambda s: s.number(key)


def _seconds(key: str) -> Getter:
    return lambda s: s.seconds(key)


def _shape(index: int) -> Getter:
    return lambda s: None if s.shape is None else float(s.shape[index])


def _share(hit: str, total: str) -> Getter:
    def get(stats: Stats) -> float | None:
        a, b = stats.number(hit), stats.number(total)
        return None if a is None or not b else a / b * 100

    return get


def _hit_ratio(hit: str, miss: str) -> Getter:
    return lambda s: ratio(s.number(hit), s.number(miss))


def _of_total(part: str, total: str, fmt: Callable[[float], str] = fmt_count) -> Builder:
    def build(stats: Stats) -> tuple[str, float | None] | None:
        a, b = stats.number(part), stats.number(total)
        if a is None or not b:
            return None
        return f"{fmt(a)} of {fmt(b)}", a / b * 100

    return build


def _hit_miss(hit: str, miss: str) -> Builder:
    def build(stats: Stats) -> tuple[str, float | None] | None:
        a, b = stats.number(hit), stats.number(miss)
        if a is None or b is None:
            return None
        return f"{fmt_bytes(a)} hit · {fmt_bytes(b)} miss", ratio(a, b)

    return build


def _time_range(stats: Stats) -> tuple[str, None] | None:
    low, high = (
        stats.get("inputdatasetstatistics.extents.scannedmindatetime"),
        stats.get("inputdatasetstatistics.extents.scannedmaxdatetime"),
    )
    return None if low is None or high is None else (f"{low} → {high}", None)


USAGE = "resourceusage."
INPUT = "inputdatasetstatistics."
SHARDS = USAGE + "cache.shards."
_ROWS = (INPUT + "rows.scanned", INPUT + "rows.total")
_EXTENTS = (INPUT + "extents.scanned", INPUT + "extents.total")
_MEMORY = (USAGE + "cache.memory.hits", USAGE + "cache.memory.total")
_DISK = (USAGE + "cache.disk.hits", USAGE + "cache.disk.total")
_HOT = (SHARDS + "hot.hitbytes", SHARDS + "hot.missbytes")
_COLD = (SHARDS + "cold.hitbytes", SHARDS + "cold.missbytes")
METRICS = [
    Metric("Time", "Wall time (client)", "seconds", LOWER, _number("clientelapsedseconds")),
    Metric("Time", "Execution time (service)", "seconds", LOWER, _seconds("executiontime")),
    Metric("CPU", "Total", "seconds", LOWER, _seconds(USAGE + "cpu.totalcpu")),
    Metric("CPU", "User", "seconds", LOWER, _seconds(USAGE + "cpu.user")),
    Metric("CPU", "Kernel", "seconds", LOWER, _seconds(USAGE + "cpu.kernel")),
    Metric("Memory", "Peak per node", "bytes", LOWER, _number(USAGE + "memory.peakpernode")),
    Metric("Data scanned", "Rows scanned", "count", LOWER, _number(_ROWS[0]), _of_total(*_ROWS)),
    Metric(
        "Data scanned",
        "Extents scanned",
        "count",
        LOWER,
        _number(_EXTENTS[0]),
        _of_total(*_EXTENTS),
        "Extents",
    ),
    Metric("Data scanned", "Scanned time range", "", NEUTRAL, None, _time_range),
    Metric(
        "Data scanned", "Rowstore rows", "count", LOWER, _number(INPUT + "rowstores.scannedrows")
    ),
    Metric(
        "Data scanned",
        "Rowstore size",
        "bytes",
        LOWER,
        _number(INPUT + "rowstores.scannedvaluessize"),
    ),
    Metric(
        "Cache",
        "Memory cache hit",
        "percent",
        HIGHER,
        _share(*_MEMORY),
        _of_total(*_MEMORY),
        "Memory cache hits",
    ),
    Metric(
        "Cache",
        "Disk cache hit",
        "percent",
        HIGHER,
        _share(*_DISK),
        _of_total(*_DISK),
        "Disk cache hits",
    ),
    Metric(
        "Cache",
        "Hot shard hit",
        "percent",
        HIGHER,
        _hit_ratio(*_HOT),
        _hit_miss(*_HOT),
        "Hot shard hit/miss",
    ),
    Metric(
        "Cache",
        "Cold shard hit",
        "percent",
        HIGHER,
        _hit_ratio(*_COLD),
        _hit_miss(*_COLD),
        "Cold shard hit/miss",
    ),
    Metric("Cache", "Bypass", "bytes", LOWER, _number(SHARDS + "bypassbytes")),
    Metric(
        "Network",
        "Inter-cluster",
        "bytes",
        LOWER,
        _number(USAGE + "network.interclustertotalbytes"),
    ),
    Metric(
        "Network",
        "Cross-cluster",
        "bytes",
        LOWER,
        _number(USAGE + "network.crossclustertotalbytes"),
    ),
    Metric("Result", "Rows returned", "count", NEUTRAL, _shape(0)),
    Metric("Result", "Columns returned", "count", NEUTRAL, _shape(1)),
]


def _table_rows(stats: Stats) -> list[Row]:
    rows = []
    for i in stats.indexes("datasetstatistics"):
        count = stats.number(f"datasetstatistics[{i}].tablerowcount")
        size = stats.number(f"datasetstatistics[{i}].tablesize")
        if count is not None and size is not None:
            rows.append(
                Row("Tables", f"Table {i + 1}", f"{fmt_count(count)} rows · {fmt_bytes(size)}")
            )
    return rows


def summary_rows(stats: Stats) -> list[Row]:
    """The summary rows with data, in section order; a note if the service sent no statistics."""
    rows = []
    for metric in METRICS:
        if (cell := metric.cell(stats)) is not None:
            rows.append(Row(metric.section, metric.summary_name or metric.name, *cell))
    rows += _table_rows(stats)
    if not {r.section for r in rows} - {"Time", "Result"}:
        rows.append(Row("Note", "Statistics", _NO_STATISTICS))
    return rows


def _summary_styler(rows: list[Row], caption: str) -> Styler:
    index = pd.MultiIndex.from_tuples([(r.section, r.metric) for r in rows])
    frame = pd.DataFrame(
        {"Value": [r.value for r in rows], "Share": [r.share for r in rows]}, index=index
    ).astype({"Share": "float"})
    return (
        frame.style.hide(names=True, axis="index")
        .format({"Share": "{:.1f}%"}, na_rep="")
        .format(escape="html", subset=["Value"])
        .format_index(escape="html", axis=0)
        .bar(subset=["Share"], vmin=0, vmax=100, color=BAR_COLOR)
        .set_caption(caption)
    )


def _text_table(header: list[str], body: list[list[str]]) -> str:
    widths = [max(len(row[i]) for row in [header, *body]) for i in range(len(header))]
    return "\n".join(
        "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip()
        for row in [header, *body]
    )


def _summary_text(rows: list[Row], caption: str) -> str:
    body, previous = [], None
    for r in rows:
        share = "" if r.share is None else f"{r.share:.1f}%"
        body.append([r.section if r.section != previous else "", r.metric, r.value, share])
        previous = r.section
    return f"{caption}\n" + _text_table(["Section", "Metric", "Value", "Share"], body)


def _unused_html(profile: dict[str, Any], stats: Stats) -> str | None:
    """A collapsed table of the keys no summary row used, or None if there are none."""
    unused = [(k, str(v)) for k, v in profile.items() if k not in stats.used]
    if not unused:
        return None
    table = pd.DataFrame(unused, columns=["Metric", "Value"]).to_html(index=False)
    return f"<details><summary>All statistics ({len(unused)})</summary>{table}</details>"


def _span_label(start: datetime, end: datetime) -> str:
    midnight = all(d.hour == d.minute == d.second == 0 for d in (start, end))
    fmt = "%Y-%m-%d" if midnight else "%Y-%m-%d %H:%M"
    return f"{start:{fmt}} → {end:{fmt}}"


# Window table column: how to read it from a window's statistics, and how to format it.
_WINDOW_COLUMNS: dict[str, tuple[Callable[[Stats], float | None], Callable[[float], str]]] = {
    "Execution time": (lambda s: s.seconds("executiontime"), fmt_seconds),
    "CPU total": (lambda s: s.seconds(USAGE + "cpu.totalcpu"), fmt_seconds),
    "Peak memory": (lambda s: s.number(USAGE + "memory.peakpernode"), fmt_bytes),
    "Rows scanned": (lambda s: s.number(INPUT + "rows.scanned"), fmt_count),
    "Hot cache hit": (
        lambda s: ratio(s.number(SHARDS + "hot.hitbytes"), s.number(SHARDS + "hot.missbytes")),
        "{:.1f}%".format,
    ),
}


def ratio(hit: float | None, miss: float | None) -> float | None:
    """The hit share in percent, or None if either is missing (None, NaN) or both are zero."""
    if hit is None or miss is None or math.isnan(hit + miss) or hit + miss == 0:
        return None
    return hit / (hit + miss) * 100


def window_table(windows: list[dict[str, Any]]) -> tuple[pd.DataFrame, str]:
    """A table with a row per window (the slowest ``MAX_WINDOW_ROWS`` at most) and its caption."""
    rows = []
    for w in windows:
        stats = Stats(w)
        rows.append(
            {"Window": _span_label(w["window_start"], w["window_end"])}
            | {name: get(stats) for name, (get, _) in _WINDOW_COLUMNS.items()}
        )
    frame = pd.DataFrame(rows, columns=["Window", *_WINDOW_COLUMNS]).astype(
        dict.fromkeys(_WINDOW_COLUMNS, "float")
    )
    caption = "Windows"
    if len(frame) > MAX_WINDOW_ROWS:
        frame = frame.sort_values(
            "Execution time", ascending=False, na_position="last", kind="stable"
        )
        caption = f"Windows ({MAX_WINDOW_ROWS} slowest of {len(frame)}, by execution time)"
        frame = frame.head(MAX_WINDOW_ROWS)
    return frame.reset_index(drop=True), caption


def _windows_styler(frame: pd.DataFrame, caption: str) -> Styler:
    return (
        frame.style.hide(axis="index")
        .format({c: fmt for c, (_, fmt) in _WINDOW_COLUMNS.items()}, na_rep="")
        .bar(subset=[c for c in _WINDOW_COLUMNS if frame[c].max() > 0], vmin=0, color=BAR_COLOR)
        .set_caption(caption)
    )


def _windows_text(frame: pd.DataFrame, caption: str) -> str:
    body = [
        [row["Window"]]
        + ["" if pd.isna(row[c]) else _WINDOW_COLUMNS[c][1](row[c]) for c in _WINDOW_COLUMNS]
        for _, row in frame.iterrows()
    ]
    return f"{caption}\n" + _text_table(["Window", *_WINDOW_COLUMNS], body)


def window_chart(windows: list[dict[str, Any]]) -> Any:
    """A timechart of execution and CPU time per window, or ``None`` (< 2 windows, no Plotly)."""
    from ._render import PlotlyMissingError, build_figure

    columns = ["Execution time", "CPU total"]
    stats = [Stats(w) for w in windows]
    frame = pd.DataFrame(
        {"Window start": [w["window_start"] for w in windows]}
        | {c: pd.Series([_WINDOW_COLUMNS[c][0](s) for s in stats], dtype="float") for c in columns}
    )
    frame = frame.dropna(subset=["Execution time"]).dropna(axis=1, how="all")
    if len(frame) < 2:
        return None
    spec = {
        "visualization": "timechart",
        "title": "Execution and CPU time per window",
        "ytitle": "seconds",
    }
    try:
        return build_figure(frame, spec)
    except PlotlyMissingError:
        logger.debug("Plotly is not installed; skipping the window chart")
        return None


def _emit(items: list[Any], text: list[str]) -> None:
    if _in_ipython():
        from IPython.display import display

        for item in items:
            display(item)
    else:
        sys.stderr.write("\n\n".join([*text, _FOOTER]) + "\n")


def show_profile(profile: dict[str, Any], shape: tuple[int, int] | None = None) -> None:
    """Show the profile of one query; never raises."""
    try:
        stats = Stats(profile, shape)
        rows = summary_rows(stats)
        items: list[Any] = [_summary_styler(rows, CAPTION)] if _in_ipython() else []
        if items and (details := _unused_html(profile, stats)):
            from IPython.display import HTML

            items.append(HTML(details))
        _emit(items, [_summary_text(rows, CAPTION)])
    except Exception as exc:
        logger.warning("Could not show the query profile: %s", describe_exception(exc))
        logger.debug("Details of the failure to show the query profile", exc_info=True)


def show_batch_profile(
    windows: list[dict[str, Any]], total: dict[str, Any], shape: tuple[int, int] | None = None
) -> None:
    """Show the totals of a batch and a table of its windows; never raises."""
    try:
        caption = f"{CAPTION} ({total['windows']} windows)"
        rows = summary_rows(Stats(total, shape))
        frame, windows_caption = window_table(windows)
        items = []
        if _in_ipython():
            items = [_summary_styler(rows, caption), _windows_styler(frame, windows_caption)]
            if (chart := window_chart(windows)) is not None:
                items.append(chart)
        _emit(items, [_summary_text(rows, caption), _windows_text(frame, windows_caption)])
    except Exception as exc:
        logger.warning("Could not show the query profile: %s", describe_exception(exc))
        logger.debug("Details of the failure to show the query profile", exc_info=True)
