import pytest

import sp_check


def _buffer_report(tmp_path, header, globals_cpf="0,0,,,,", routines_cpf="0"):
    path = tmp_path / "sample.html"
    path.write_text(
        f"""Customer: TestSite
Version String: IRIS for Linux (x86-64) 2024.1
Profile run 2026-06-15
up >TESTIRIS on machine testhost
[ConfigFile]
DaysBeforePurge=3
CurrentDirectory=/pri/
AlternateDirectory=/alt/
gmheap=307200
globals={globals_cpf}
routines={routines_cpf}
<!-- beg_mgstat -->
{header}
""",
        encoding="ISO-8859-1",
    )
    data = sp_check.system_check(str(path))
    log, _ = sp_check.build_log(data)
    return data, " ".join(log.split())


@pytest.mark.parametrize(
    "header, globals_mb, routines_mb",
    [
        ("", 0, 0),
        ("numberofcpus=8,globalbuffers,routinebuffers", 0, 0),
        ("numberofcpus=8,globalbuffers=0MB,routinebuffers=unknown", 0, 0),
        ("numberofcpus=8,globalbuffers=3984MB:0^0^3984^0^0^0", 3984, 0),
        ("numberofcpus=8,routinebuffers=299MB:0^37^0^112^0^150", 0, 299),
        ("numberofcpus=8,globalbuffers=3984MB,routinebuffers=299MB", 3984, 299),
    ],
)
def test_automatic_buffers_warn_even_without_mgstat_sizes(tmp_path, header, globals_mb, routines_mb):
    data, log = _buffer_report(tmp_path, header)
    assert "globals is set to zero in the CPF file" in log
    assert "routines is set to zero in the CPF file" in log
    assert ("excludes global buffers" in log) == (globals_mb == 0)
    assert ("excludes routine buffers" in log) == (routines_mb == 0)
    assert data["shared memory MB"] == globals_mb + routines_mb + 300


def test_explicit_buffer_sizes_take_precedence_over_mgstat(tmp_path):
    header = "numberofcpus=8,globalbuffers=3984MB,routinebuffers=299MB"
    data, log = _buffer_report(tmp_path, header, "0,0,8192,0,0,0", "128,128")
    assert "globals is set to zero" not in log
    assert "routines is set to zero" not in log
    assert data["globals total MB"] == 8192
    assert data["routines total MB"] == 256
