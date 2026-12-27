"""Runs inside the sandbox, never on the host.

  python -m studio_kernel ingest csv|tsv|xlsx   # part files -> data.pkl, prints a profile
  python -m studio_kernel run first|next        # runs the code on stdin; next keeps earlier variables

Charts and tables leave through stdout, one per line after MARK, so a step costs one container.
"""

import ast
import csv
import glob
import io
import json
import os
import pickle
import re
import sys
import traceback
import types

import numpy as np
import pandas as pd

MARK = "\x1eSTUDIO "
DATA = "/workspace/data.pkl"
STATE = "/workspace/state.pkl"
MAX_STATE_BYTES = 300 * 2**20
shown = []  # the figures this step displayed
COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
BLUES = ["#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]
MAX_CHART_CHARS = 2_000_000
MAX_TABLE_ROWS = 500


def emit(block):
    sys.stdout.flush()
    sys.stdout.write("\n" + MARK + json.dumps(block, allow_nan=False) + "\n")
    sys.stdout.flush()


def plain(value):
    """A JSON value for one cell."""
    if value is None or value is pd.NaT:
        return None
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        return float(value) if np.isfinite(value) else None
    if isinstance(value, pd.Timestamp):
        return value.isoformat(sep=" ").removesuffix(" 00:00:00")
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return str(value)[:500]


def rows_of(frame):
    return [[plain(v) for v in row] for row in frame.itertuples(index=False, name=None)]


def show_table(data, title="Table"):
    """Show a DataFrame or Series to the user as a sortable table."""
    frame = data.to_frame() if isinstance(data, pd.Series) else pd.DataFrame(data)
    if not isinstance(frame.index, pd.RangeIndex):
        names = [n if n is not None else f"index{i or ''}" for i, n in enumerate(frame.index.names)]
        frame = frame.copy()
        frame.index = frame.index.set_names(names)
        frame = frame.reset_index(allow_duplicates=True)
    columns = [" / ".join(map(str, c)) if isinstance(c, tuple) else str(c) for c in frame.columns]
    emit({"kind": "table", "title": str(title), "columns": columns,
          "rows": rows_of(frame.head(MAX_TABLE_ROWS)), "total_rows": len(frame)})


def show_chart(fig, title=None):
    """Show a Plotly figure to the user as an interactive chart."""
    from plotly.utils import PlotlyJSONEncoder

    if not hasattr(fig, "to_plotly_json"):
        raise TypeError("show_chart takes a Plotly figure (px.* or go.Figure)")
    text = title or fig.layout.title.text or "Chart"
    fig.update_layout(title=None)  # the page shows the title above the chart
    figure = json.loads(json.dumps(unpacked(fig.to_plotly_json()), cls=PlotlyJSONEncoder))
    figure["layout"].pop("template", None)
    size = len(json.dumps(figure))
    if size > MAX_CHART_CHARS:
        raise ValueError(f"the chart holds too much data ({size:,} characters): aggregate or sample it first")
    emit({"kind": "chart", "title": str(text), "figure": figure})
    shown.append(id(fig))


def unpacked(value):
    """Plotly's base64 arrays as lists, so the page can show and export a chart's data."""
    if isinstance(value, dict):
        if "bdata" in value and "dtype" in value:
            import base64

            array = np.frombuffer(base64.b64decode(value["bdata"]), dtype=np.dtype(value["dtype"]))
            shape = value.get("shape")
            if shape is not None:
                array = array.reshape([int(n) for n in str(shape).split(",")])
            return array.tolist()
        return {k: unpacked(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [unpacked(v) for v in value]
    if isinstance(value, np.ndarray) and value.dtype == object:
        return [unpacked(v) for v in value.tolist()]
    if isinstance(value, (pd.Period, pd.Interval)):
        return str(value)
    return value


# --- running the agent's code ----------------------------------------------------------------------

class NotTheirData(Exception):
    """The code would present data that did not come from the user's table."""


def refuse_invented_data(tree, real):
    """A model that cannot open the table may invent one and present it as the user's. So `df` is never
    replaced by something not made from real data, and nothing is shown by code that reads none.
    `real` names what holds real data before the code runs. A check on how code is written, not a proof."""
    real, shows, reads = set(real), False, False
    readers = {"read_csv", "read_table", "read_excel"}

    def uses(node):
        return any((isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id in real)
                   or (isinstance(n, ast.Attribute) and n.attr in readers) for n in ast.walk(node))

    for node in tree.body:
        used = uses(node)
        reads = reads or used
        for part in ast.walk(node):
            if isinstance(part, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "df" for t in part.targets) \
                    and not isinstance(node, (ast.FunctionDef, ast.For)) and not used:
                raise NotTheirData("`df` already holds the user's real table. Never replace it with data you typed or "
                                   "generated. Remove that assignment and use df as it is.")
            if isinstance(part, ast.Call):
                name = getattr(part.func, "id", getattr(part.func, "attr", ""))
                shows = shows or name in ("show_chart", "show_table", "show")
    if shows and not reads:
        raise NotTheirData("this shows figures that were typed in or generated, not computed from the user's table. "
                           "Compute them from df, or from a variable an earlier step made from df.")
    return reads


def save_state(scope, given):
    kept, size = {}, 0
    for name, value in scope.items():
        if name.startswith("_") or isinstance(value, types.ModuleType) or (name in given and name != "df"):
            continue
        try:
            data = pickle.dumps(value)
        except Exception:  # noqa: BLE001 - what cannot be kept is made again by the next step
            continue
        size += len(data)
        if size <= MAX_STATE_BYTES:
            kept[name] = data
    with open(STATE, "wb") as target:
        pickle.dump(kept, target)


def run(first):
    import plotly.express as px
    import plotly.graph_objects as go
    import plotly.io as pio

    pio.templates["studio"] = go.layout.Template(layout={
        "colorway": COLORS, "colorscale": {"sequential": BLUES}, "bargap": 0.25})
    pio.templates.default = "studio"
    pio.renderers.default = "json"
    go.Figure.show = lambda self, *a, **k: show_chart(self)  # fig.show() has no browser here
    pd.set_option("display.width", 160, "display.max_columns", 30, "display.max_rows", 60)

    code = sys.stdin.buffer.read().decode("utf-8")
    table = pd.read_pickle(DATA)

    def reader(original):
        # The upload is already read; a model that opens it by name again gets the same table.
        def read(source=None, *args, **kwargs):
            if isinstance(source, (str, os.PathLike)) and not os.path.exists(source):
                return table.copy()
            return original(source, *args, **kwargs)
        return read

    pd.read_csv, pd.read_excel, pd.read_table = map(reader, (pd.read_csv, pd.read_excel, pd.read_table))
    scope = {"__name__": "__main__", "df": table.copy(), "pd": pd, "np": np, "px": px, "go": go,
             "show_chart": show_chart, "show_table": show_table}
    given, earlier = set(scope), {}
    if first:
        if os.path.exists(STATE):
            os.remove(STATE)
    elif os.path.exists(STATE):
        with open(STATE, "rb") as source:
            for name, data in pickle.load(source).items():
                try:
                    earlier[name] = pickle.loads(data)
                except Exception:  # noqa: BLE001
                    continue
        scope.update(earlier)
    try:
        tree = ast.parse(code, "analysis.py")
        real = refuse_invented_data(tree, {"df", *earlier})
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        exec(compile(tree, "analysis.py", "exec"), scope)
        if last is not None:  # as a notebook does: the last expression's value is printed
            value = eval(compile(ast.Expression(last.value), "analysis.py", "eval"), scope)
            if isinstance(value, go.Figure):
                scope["_figure"] = value
            elif value is not None:
                print(value)
        if real and not shown:  # a figure that was made and never displayed was meant to be
            made = {id(v): v for k, v in scope.items() if isinstance(v, go.Figure) and v is not earlier.get(k)}
            for figure in made.values():
                show_chart(figure)
        save_state(scope, given)
    except BaseException as exc:  # noqa: BLE001 - reported to the model, which fixes its code
        if isinstance(exc, SystemExit) and not exc.code:
            return 0
        frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == "analysis.py"]
        where = f" (line {frames[-1].lineno})" if frames else ""
        sys.stdout.flush()
        print(f"{type(exc).__name__}{where}: {str(exc)[:2000]}", file=sys.stderr)
        return 1
    return 0


# --- reading an upload -----------------------------------------------------------------------------

def read_text_table(data, kind):
    for encoding in ("utf-8-sig", "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8", "cp1252", "latin-1"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeError:
            continue
    separator = "\t" if kind == "tsv" else ","
    if kind == "csv":
        try:
            separator = csv.Sniffer().sniff("\n".join(text[:20000].splitlines()[:50]), delimiters=",;\t|").delimiter
        except csv.Error:
            pass
    # Codes such as 00123 stay text: read as numbers they would lose their zeros.
    sample = pd.read_csv(io.StringIO(text), sep=separator, dtype=str, nrows=5000)
    codes = {c: str for c in sample if sample[c].dropna().str.fullmatch(r"0\d+").any()}
    return pd.read_csv(io.StringIO(text), sep=separator, dtype=codes, low_memory=False)


def tidy(frame):
    names, seen = [], set()
    for i, column in enumerate(frame.columns):
        base = str(column).strip() or f"column_{i + 1}"
        name, n = base, 2
        while name in seen:
            name, n = f"{base}_{n}", n + 1
        seen.add(name)
        names.append(name)
    frame.columns = names
    for column in frame.select_dtypes("object"):
        values = frame[column].dropna()
        # Only year-first dates are converted; 03/04/2025 is ambiguous, so it is left as text.
        if len(values) and values.astype(str).str.match(r"\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}|$)").all():
            parsed = pd.to_datetime(frame[column], errors="coerce", format="ISO8601", utc=False)
            if parsed.notna().sum() == len(values) and pd.api.types.is_datetime64_any_dtype(parsed):
                frame[column] = parsed
    return frame


def kind_of(series):
    if pd.api.types.is_bool_dtype(series):
        return "boolean"
    if pd.api.types.is_numeric_dtype(series):
        return "number"
    if pd.api.types.is_datetime64_any_dtype(series):
        return "date"
    return "text"


def is_id(name, series):
    return bool(re.search(r"(^|[_\s])(id|key|code|zip|index)$", name, re.I)) or (
        pd.api.types.is_integer_dtype(series) and len(series) > 50 and series.nunique() == len(series))


def profile(frame):
    columns = []
    for name in frame.columns:
        series = frame[name]
        kind = kind_of(series)
        info = {"name": name, "kind": kind, "missing": int(series.isna().sum()),
                "unique": int(series.astype(str).nunique() if kind == "text" else series.nunique())}
        if kind == "number" and series.notna().any():
            info.update(min=plain(series.min()), max=plain(series.max()), mean=plain(series.mean()),
                        median=plain(series.median()))
        elif kind == "date" and series.notna().any():
            info.update(min=plain(series.min()), max=plain(series.max()))
        else:
            info["top"] = [[plain(k), int(v)] for k, v in series.astype(str)[series.notna()].value_counts().head(5).items()]
        columns.append(info)
    return {"rows": len(frame), "columns": columns, "duplicates": int(frame.astype(str).duplicated().sum()),
            "missing": int(frame.isna().sum().sum()), "preview": rows_of(frame.head(100)),
            **suggestions(frame, columns)}


def suggestions(frame, columns):
    """Questions and first charts made from the columns alone, with no model."""
    numbers = [c["name"] for c in columns if c["kind"] == "number" and c["unique"] > 2
               and not is_id(c["name"], frame[c["name"]])]
    groups = [c["name"] for c in columns if c["kind"] in ("text", "boolean") and 2 <= c["unique"] <= 20]
    dates = [c["name"] for c in columns if c["kind"] == "date"]
    questions, charts = ["Summarize this dataset and its most important patterns"], []

    def chart(title, trace, x, y):
        charts.append({"kind": "chart", "title": title, "figure": {"data": [trace], "layout": {
            "xaxis": {"title": {"text": x}}, "yaxis": {"title": {"text": y}}, "bargap": 0.25}}})

    if dates and numbers:
        date, number = dates[0], numbers[0]
        questions.append(f"How does {number} change over time?")
        when = frame[date].dt.tz_localize(None) if frame[date].dt.tz is not None else frame[date]
        span = (when.max() - when.min()).days
        unit, word = ("D", "day") if span <= 62 else ("M", "month") if span <= 366 * 6 else ("Y", "year")
        means = frame[number].groupby(when.dt.to_period(unit)).mean().dropna()
        chart(f"Average {number} by {word}", {"type": "scatter", "mode": "lines+markers", "name": number,
              "line": {"color": COLORS[0], "width": 2}, "x": [str(p) for p in means.index],
              "y": [plain(v) for v in means]}, date, f"average {number}")
    if groups:
        counts = frame[groups[0]].astype(str)[frame[groups[0]].notna()].value_counts()
        chart(f"Rows by {groups[0]}", {"type": "bar", "name": "rows", "marker": {"color": COLORS[0]},
              "x": counts.index.tolist(), "y": [int(v) for v in counts]}, groups[0], "rows")
    if groups and numbers:
        questions.append(f"Compare {numbers[0]} across {groups[0]} with a chart")
    if numbers:
        questions.append(f"Are there outliers in {numbers[-1]}?")
        values = frame[numbers[0]].replace([np.inf, -np.inf], np.nan).dropna().astype(float)
        heights, edges = np.histogram(values, bins=min(30, max(1, values.nunique())))
        chart(f"Distribution of {numbers[0]}", {"type": "bar", "name": "rows", "marker": {"color": COLORS[0]},
              "x": [plain((a + b) / 2) for a, b in zip(edges, edges[1:])], "y": [int(v) for v in heights]},
              numbers[0], "rows")
    if len(numbers) >= 2:
        questions.append("Which numeric columns are most strongly correlated?")
    return {"questions": questions[:5], "charts": charts}


def ingest(kind):
    parts = sorted(glob.glob("/workspace/upload.part*"))
    data = b"".join(open(p, "rb").read() for p in parts)
    try:
        frame = pd.read_excel(io.BytesIO(data)) if kind == "xlsx" else read_text_table(data, kind)
        if not len(frame.columns) or not len(frame):
            raise ValueError("the file has no rows of data")
        frame = tidy(frame)
    except Exception as exc:  # noqa: BLE001 - shown to the person who uploaded the file
        print(f"This file could not be read as {kind.upper()}: {str(exc)[:300]}", file=sys.stderr)
        return 1
    frame.to_pickle(DATA)
    for part in parts:
        os.remove(part)
    emit({"kind": "profile", **profile(frame)})
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(ingest(sys.argv[2]) if sys.argv[1] == "ingest" else run(sys.argv[2:] != ["next"]))
