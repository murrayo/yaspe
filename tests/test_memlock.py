import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sp_check


def _results(tmp_path, memlock, operating_system="Linux", hugepages=None):
    """Run the real check; return (memlock warnings, memlock passes, sp_dict)."""
    path = tmp_path / "sample.html"
    path.write_text(
        "\n".join(["<html>", "Customer: TestSite", "Version String: IRIS for UNIX 2024.1",
                   "Profile run 2026-06-15", "up >TESTIRIS on machine testhost", "[ConfigFile]", "DaysBeforePurge=3", "gmheap=307200",
                   "globals=0,0,1024,0,0,0", "routines=256", "CurrentDirectory=/pri/", "AlternateDirectory=/alt/",
                   "[config]", f"memlock={memlock}", "<!-- beg_mgstat -->", "</html>"]) + "\n",
        encoding="ISO-8859-1",
    )
    sp_dict = sp_check.system_check(str(path))
    sp_dict["operating system"] = operating_system
    sp_dict["memory MB"] = 65536
    if hugepages is not None:
        sp_dict["vm.nr_hugepages"] = hugepages
    sp_check.build_log(sp_dict)

    def pick(kind):
        return [v for k, v in sp_dict.items()
                if k.startswith(kind) and not k.endswith("explanation") and str(v).startswith("memlock=")]

    return pick("warning "), pick("pass "), sp_dict


@pytest.mark.parametrize("value, expected", [
    (0, "memlock=0 (default, no flags set)"),
    (1, "memlock=1 (LockSharedMemory)"),
    (8, "memlock=8 (LockTextSegment)"),
    (32, "memlock=32 (LargePagesDisabled)"),
    (192, "memlock=192 (LargePagesRequired + BackoffDisabled)"),
    (4, "memlock=4 (undocumented bits 4)"),
    (68, "memlock=68 (LargePagesRequired + undocumented bits 4)"),
])
def test_describe_memlock(value, expected):
    assert sp_check.describe_memlock(value) == expected


@pytest.mark.parametrize("value", [0, 1, 8, 128])
def test_warns_when_large_pages_not_required(tmp_path, value):
    warnings, passes, _ = _results(tmp_path, value)
    assert warnings == [f"{sp_check.describe_memlock(value)} does not enforce Huge/Large pages"]
    assert passes == []


@pytest.mark.parametrize("value", [32, 96])
def test_warns_when_large_pages_disabled(tmp_path, value):
    warnings, passes, _ = _results(tmp_path, value)
    assert warnings == [f"{sp_check.describe_memlock(value)} disables Huge/Large pages"]
    assert passes == []


@pytest.mark.parametrize("value", [64, 192])
def test_passes_when_large_pages_required(tmp_path, value):
    warnings, passes, _ = _results(tmp_path, value)
    assert warnings == []
    assert passes == [f"{sp_check.describe_memlock(value)} enforces Huge/Large pages"]


def test_checked_on_windows(tmp_path):
    warnings, _, _ = _results(tmp_path, 0, operating_system="Windows")
    assert len(warnings) == 1


def test_explanation_describes_cpf_parameter_not_ulimit(tmp_path):
    _, _, sp_dict = _results(tmp_path, 0)
    key = next(k for k, v in sp_dict.items() if k.startswith("warning ") and str(v).startswith("memlock="))
    explanation = sp_dict[f"{key} explanation"]
    assert "LargePagesRequired" in explanation
    assert "how much memory a process may lock" not in explanation


def test_non_numeric_value_does_not_crash(tmp_path):
    warnings, passes, _ = _results(tmp_path, "abc")
    assert warnings == passes == []


def _memlock_recommendations(sp_dict):
    return [(v, sp_dict[f"{k} explanation"]) for k, v in sp_dict.items()
            if k.startswith("recommend ") and not k.endswith("explanation") and "memlock=192" in str(v)]


@pytest.mark.parametrize("value", [0, 1, 32, 64, 128, 224])
def test_recommends_192_when_huge_pages_configured(tmp_path, value):
    _, _, sp_dict = _results(tmp_path, value, hugepages="102400")
    [(text, explanation)] = _memlock_recommendations(sp_dict)
    assert f"currently {value}" in text
    assert "LargePagesRequired" in explanation
    assert "BackoffDisabled" in explanation
    assert "will not start" in explanation


@pytest.mark.parametrize("value", [192, 193, 200])
def test_no_192_recommendation_when_both_flags_already_set(tmp_path, value):
    _, _, sp_dict = _results(tmp_path, value, hugepages="102400")
    assert _memlock_recommendations(sp_dict) == []


@pytest.mark.parametrize("hugepages", [None, "0"])
def test_no_192_recommendation_without_huge_pages(tmp_path, hugepages):
    _, _, sp_dict = _results(tmp_path, 1, hugepages=hugepages)
    assert _memlock_recommendations(sp_dict) == []
