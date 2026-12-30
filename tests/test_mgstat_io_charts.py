import os
import sqlite3
import sys
from unittest.mock import patch

import matplotlib
import pandas as pd
import pytest

matplotlib.use("Agg")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaspe

IO = "_PhyRds_PhyWrs_WIJwri"
NAMES = [IO, f"{IO}_and_Glorefs", f"{IO}_and_Gloupds"]


def _connection(drop=()):
    n = 120
    times = pd.date_range("2026-12-30 09:00", periods=n, freq="1min")
    df = pd.DataFrame({
        "RunDate": times.strftime("%m/%d/%Y"),
        "RunTime": times.strftime("%H:%M:%S"),
        "Glorefs": [1_000_000 + i for i in range(n)],
        "Gloupds": [50_000 + i for i in range(n)],
        "PhyRds": [3000 + i for i in range(n)],
        "PhyWrs": [2000 + i for i in range(n)],
        "WIJwri": [100 + i for i in range(n)],
    }).drop(columns=list(drop))
    connection = sqlite3.connect(":memory:")
    df.to_sql("mgstat", connection, index=True, index_label="id_key")
    return connection


def _run(tmp_path, png_out=False, png_html_out=False, drop=()):
    # mgstat_file=True: standalone .mgst input, so no overview table is needed
    yaspe.chart_mgstat(_connection(drop), f"{tmp_path}/", "yaspe", png_out, png_html_out, True, peak_chart=False)
    return {str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()}


def _axes_by_file(tmp_path):
    """Map saved file name -> list of (y label, [metric names]) for each y-axis."""
    captured = {}

    def fake_savefig(path, *a, **k):
        import matplotlib.pyplot as plt
        captured[os.path.basename(path)] = [
            (ax.get_ylabel(), [ln.get_label().split()[0] for ln in ax.get_lines()], ax.get_ylim()[0])
            for ax in plt.gcf().axes]

    with patch("matplotlib.pyplot.savefig", side_effect=fake_savefig):
        _run(tmp_path, png_out=True)
    return captured


def test_html_charts_created(tmp_path):
    files = _run(tmp_path)
    assert {f"yaspe{n}.html" for n in NAMES} <= files


def test_png_charts_created(tmp_path):
    files = _run(tmp_path, png_out=True)
    assert {f"yaspe{n}.png" for n in NAMES} <= files
    assert not any(f.endswith(".html") for f in files)


def test_png_html_charts_created_in_subfolders(tmp_path):
    files = _run(tmp_path, png_html_out=True)
    assert {f"png/yaspe{n}.png" for n in NAMES} | {f"html/yaspe{n}.html" for n in NAMES} <= files


def test_io_chart_uses_one_axis(tmp_path):
    axes = _axes_by_file(tmp_path)[f"yaspe{IO}.png"]
    assert [a[1] for a in axes] == [["PhyRds", "PhyWrs", "WIJwri"]]


@pytest.mark.parametrize("right", ["Glorefs", "Gloupds"])
def test_extra_metric_has_its_own_axis_from_zero(tmp_path, right):
    left_axis, right_axis = _axes_by_file(tmp_path)[f"yaspe{IO}_and_{right}.png"]
    assert left_axis[1] == ["PhyRds", "PhyWrs", "WIJwri"]
    assert right_axis[1] == [right]
    assert right in right_axis[0]
    assert left_axis[2] == right_axis[2] == 0


def test_html_puts_extra_metric_on_secondary_axis(tmp_path):
    figures = {}

    def fake_write_html(self, path, *a, **k):
        figures[os.path.basename(path)] = self

    with patch("plotly.graph_objects.Figure.write_html", fake_write_html):
        _run(tmp_path)
    fig = figures[f"yaspe{IO}_and_Gloupds.html"]
    axis = {t.name: t.yaxis for t in fig.data if t.showlegend is not False}
    assert axis == {"PhyRds": "y", "PhyWrs": "y", "WIJwri": "y", "Gloupds": "y2"}


def test_missing_io_column_skips_all_three(tmp_path):
    files = _run(tmp_path, drop=["WIJwri"])
    assert not any("PhyRds_PhyWrs" in f for f in files)
    assert any("PhyRds" in f for f in files)


def test_missing_right_column_skips_only_that_chart(tmp_path):
    files = _run(tmp_path, drop=["Gloupds"])
    assert f"yaspe{NAMES[0]}.html" in files and f"yaspe{NAMES[1]}.html" in files
    assert f"yaspe{NAMES[2]}.html" not in files


def test_png_legend_does_not_cover_plot_ticks_or_footnote(tmp_path):
    overlaps = {}

    def fake_savefig(path, *a, **k):
        import matplotlib.pyplot as plt
        fig = plt.gcf()
        renderer = fig.canvas.get_renderer()
        ax = fig.axes[0]
        legend = ax.get_legend().get_window_extent(renderer)
        others = [ax, *fig.texts, *ax.get_xticklabels()]
        overlaps[os.path.basename(path)] = any(legend.overlaps(o.get_window_extent(renderer)) for o in others)

    with patch("matplotlib.pyplot.savefig", side_effect=fake_savefig):
        _run(tmp_path, png_out=True)
    assert [overlaps[f"yaspe{n}.png"] for n in NAMES] == [False, False, False]
