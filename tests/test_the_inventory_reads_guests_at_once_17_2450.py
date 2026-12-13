"""§17.2450 — the measured inventory reads its guests concurrently (bounded, in list order) and skips a dead agent.

Before: up to 16 guests x ~8 reads ran one after another on the drafting path, each with the runner's 20 s timeout;
a VM whose guest agent hangs cost a timeout on every one of its reads. The runner boundary (`service_truth._probe`)
is the only stub; it answers in the runner's shapes and records what it was asked. Addresses are made up.
"""
import asyncio
import time

import pytest

from app.modules import inventory_report as ir
from app.modules import service_truth as st

PCT = "VMID       Status     Lock         Name\n" + "".join(f"{100 + i}        running                 ct{i}\n" for i in range(6))
QM = ("      VMID NAME                 STATUS     MEM(MB)    BOOTDISK(GB) PID\n"
      "       120 alive-vm             running    2048              32.00 1111\n"
      "       121 dead-agent-vm        running    2048              32.00 2222\n")


@pytest.mark.asyncio
async def test_guests_are_read_concurrently_bounded_in_order_and_a_dead_agent_is_skipped(monkeypatch):
    asked: list[str] = []
    live = {"now": 0, "max": 0}

    async def probe(spec, cmd):
        asked.append(cmd)
        if cmd == "pct list":
            return True, PCT
        if cmd == "qm list":
            return True, QM
        if cmd.startswith("qm config"):
            return True, "agent: 1\nname: vm\nipconfig0: ip=10.66.0.9/24\n"
        if cmd.startswith("pct config"):
            return True, "hostname: ct\nnet0: name=eth0,ip=dhcp,firewall=1\n"
        if "qm agent 121 ping" in cmd:
            return None, "QEMU guest agent is not running"
        if cmd.startswith(("pct exec", "qm guest exec")):
            live["now"] += 1
            live["max"] = max(live["max"], live["now"])
            await asyncio.sleep(0.05)
            live["now"] -= 1
            return True, "10.66.0.5\n" if "hostname -I" in cmd else ""
        return True, ""
    monkeypatch.setattr(st, "_probe", probe)
    t0 = time.monotonic()
    out = await ir.measured_inventory(None)
    took = time.monotonic() - t0
    assert [r["id"] for r in out[1:]] == [str(100 + i) for i in range(6)] + ["120", "121"]        # list order
    assert 1 < live["max"] <= ir.GUEST_READS_AT_ONCE                                              # concurrent, bounded
    assert took < 8 * 5 * 0.05                                                                    # not one after another
    assert not any(c.startswith("qm guest exec 121") for c in asked)                             # dead agent: no reads
    dead = out[-1]
    assert dead["agent"] == "not answering" and dead["address"] == "10.66.0.9 (configured)"
    assert any(c.startswith("qm guest exec 120") for c in asked) and out[-2]["address"] == "10.66.0.5"


def test_the_agent_ping_is_a_read_the_channel_accepts():
    from app.modules.assist_state_check import read_only_command
    cmd = f"timeout {ir.AGENT_PING_S} qm agent 121 ping"
    assert read_only_command(cmd) and read_only_command(cmd, runner_side=True)
