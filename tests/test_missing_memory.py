import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sp_check


def _report(tmp_path, memory_lines=()):
    """Report for a file with vm.nr_hugepages=0 and, by default, no total memory figure."""
    path = tmp_path / "sample.html"
    path.write_text("\n".join([
        "<html>", "Customer: TestSite", "Version String: IRIS for UNIX 2024.1", "Profile run 2026-06-15",
        "up >TESTIRIS on machine testhost", "[ConfigFile]", "DaysBeforePurge=3", "gmheap=307200",
        "globals=0,0,1024,0,0,0", "routines=256", "CurrentDirectory=/pri/", "AlternateDirectory=/alt/",
        "<!-- beg_mgstat -->", "vm.nr_hugepages = 0", *memory_lines, "</html>",
    ]) + "\n", encoding="ISO-8859-1")
    sp_dict = sp_check.system_check(str(path))
    if memory_lines == ():
        assert sp_dict["memory MB"] == 0
    log, _ = sp_check.build_log(sp_dict)
    return " ".join(log.split())


def test_no_total_memory_and_no_hugepages_does_not_crash(tmp_path):
    log = _report(tmp_path)
    assert "Total memory was not found in the file" in log
    assert "Total memory is 0 MB" not in log
    # The advice that does not depend on total memory is still given
    assert "Shared memory (globals+routines+gmheap+other) is 1,580 MB." in log
    assert "Number of HugePages for 2048 KB page size" in log
    assert "% of total memory" not in log


def test_known_total_memory_still_reports_percentage(tmp_path, monkeypatch):
    original = sp_check.system_check

    def with_memory(path):
        sp_dict = original(path)
        sp_dict["memory MB"] = 15800
        return sp_dict

    monkeypatch.setattr(sp_check, "system_check", with_memory)
    log = _report(tmp_path, memory_lines=("",))
    assert "Total memory is 15,800 MB, 75% of total memory is 11,850 MB." in log
    assert "is 1,580 MB. (10% of total memory)." in log
