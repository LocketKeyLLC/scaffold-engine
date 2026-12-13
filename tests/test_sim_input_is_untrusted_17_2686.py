"""§17.2686 — model-written netlists and HDL never reach a simulation sidecar with a construct that runs a program or
touches files outside the run (defence in depth behind the internal `simnet` network)."""
from __future__ import annotations

import pytest

from app.sim import ngspice, symbiyosys, verilator
from app.sim._untrusted import refuse_hdl, refuse_netlist

RC = "* RC low-pass\nV1 in 0 AC 1\nR1 in out 1k\nC1 out 0 1u\n.ac dec 10 1 1e6\n.control\nrun\nprint v(out)\n.endc\n.end\n"
TB = "module tb; initial begin $dumpfile(\"wave.vcd\"); $display(\"KPI x=%0d\", 1); $finish; end endmodule\n"


def test_netlists_with_a_program_or_file_command_are_refused_and_a_plain_one_is_not():
    assert refuse_netlist(RC) is None
    bad = {
        "shell": RC.replace("run\n", "run\nshell python3 -c 'import socket'\n"),
        "source": RC.replace("run\n", "source /etc/passwd\nrun\n"),
        "codemodel": RC.replace("run\n", "codemodel /tmp/x.cm\nrun\n"),
        "load": RC.replace("run\n", "  LOAD /tmp/raw\nrun\n"),
    }
    for word, netlist in bad.items():
        reason = refuse_netlist(netlist)
        assert reason and f"`{word}`" in reason, word
    assert refuse_netlist(RC.replace("R1 in out 1k", "Rshell in out 1k")) is None   # a name is not a command


def test_hdl_with_system_dpi_or_an_outside_path_is_refused_and_a_plain_testbench_is_not():
    assert refuse_hdl(TB) is None
    assert "$system" in refuse_hdl(TB.replace("$finish", "$system(\"curl x\"); $finish"))
    assert "DPI" in refuse_hdl('import "DPI-C" function int system(string c);\n' + TB)
    assert "outside" in refuse_hdl(TB.replace('"wave.vcd"', '"/etc/cron.d/x"'))
    assert "outside" in refuse_hdl(TB.replace('$dumpfile("wave.vcd")', '$fopen("../../x", "w")'))
    assert refuse_hdl(TB.replace('"wave.vcd"', '"out/wave.vcd"')) is None


class _NeverCalled:
    async def post(self, *a, **k):
        raise AssertionError("a refused input reached the sidecar")


@pytest.mark.asyncio
async def test_each_sidecar_client_refuses_before_the_sidecar_is_called():
    shell = RC.replace("run\n", "shell id\nrun\n")
    body = await ngspice._call_sidecar(_NeverCalled(), shell, 5.0, None)
    assert body["ok"] is False and body["stderr"].startswith("refused by the engine")
    sv = TB.replace("$finish", "$system(\"id\"); $finish")
    body = await verilator._call_sidecar(_NeverCalled(), sv, "tb", 5.0, 5.0, None)
    assert body["ok"] is False and body["build_failed"] is True
    body = await symbiyosys._call_sidecar(_NeverCalled(), sv, "tb", "bmc", 20, "smtbmc", 5.0, None)
    assert body["verdict"] == "ERROR" and "refused" in body["stderr"]
