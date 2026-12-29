"""system_charts() with captures inside and outside the configured business hours."""
import os
import sys

import matplotlib

matplotlib.use("Agg")

import pandas as pd
import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import system_review

CHARTS = "report charts"
IOSTAT_COLUMNS = ["r/s", "w/s", "r_await", "w_await", "rkB/s", "wkB/s"]


def write_capture(folder, start):
    """Write a 30 minute capture (one sample a minute) plus site_survey_input.yml."""
    times = pd.date_range(start, periods=30, freq="min")
    stamp = {
        "RunDate": times.strftime("%Y/%m/%d"),
        "RunTime": times.strftime("%H:%M:%S"),
        "datetime": times.strftime("%Y/%m/%d %H:%M:%S"),
    }
    ramp = range(1, 31)
    pd.DataFrame({**stamp, "r": ramp, "id": 50}).to_csv(folder / "yaspe_vmstat.csv", index=False)
    pd.DataFrame({**stamp, "Glorefs": ramp}).to_csv(folder / "yaspe_mgstat.csv", index=False)
    pd.DataFrame({**stamp, "Device": "sdb", **{c: ramp for c in IOSTAT_COLUMNS}}).to_csv(
        folder / "yaspe_iostat.csv", index=False
    )

    config = {
        "Site Name": "Test",
        "Disk List": {"Database": "sdb"},
        "Business Hours": {"use business hours": True, "start of day": "0800", "end of day": "1800"},
        "Peak minutes": 60,
        "Episodes": {"average episodes per day": 100, "episodes per year": 36500},
        "Chart": {
            "chart sub folder": CHARTS,
            "chart style": "seaborn-v0_8-whitegrid",
            "dpi": 40,
            "format": "png",
            "height": 3,
            "width": 6,
            "line style": "none",
            "marker": ".",
        },
        "System": {
            f"{metric} {key}": value
            for metric in ("iostat", "vmstat", "mgstat")
            for key, value in (("filename", f"yaspe_{metric}.csv"), ("date format", "yyyy/mm/dd"))
        },
        "vmstat columns": ["r"],
        "mgstat columns": ["Glorefs"],
        "iostat columns": list(IOSTAT_COLUMNS),
    }
    (folder / "site_survey_input.yml").write_text(yaml.safe_dump(config))


def chart_names(folder, metric):
    return [p.name for p in (folder / CHARTS / metric).rglob("*.png")]


def test_capture_outside_business_hours_falls_back_to_no_business_hours(tmp_path, capsys):
    write_capture(tmp_path, "2026-12-29 01:09:00")

    system_review.system_charts(str(tmp_path))

    for metric in ("vmstat", "mgstat", "iostat"):
        names = chart_names(tmp_path, metric)
        assert names, f"no {metric} charts written"
        assert not [n for n in names if "Business Hours" in n]
    assert any("Peak CPU" in n for n in chart_names(tmp_path, "vmstat"))
    assert "No vmstat samples between 08:00:00 and 18:00:00" in capsys.readouterr().out


@pytest.mark.parametrize("metric", ["vmstat", "mgstat", "iostat"])
def test_capture_inside_business_hours_still_gets_business_hours_charts(tmp_path, metric):
    write_capture(tmp_path, "2026-12-29 09:09:00")

    system_review.system_charts(str(tmp_path))

    assert any("Business Hours" in n for n in chart_names(tmp_path, metric))
