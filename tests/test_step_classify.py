"""§17.1183 — a step is hands-on because of what it DOES, not its tool tag.

Fixtures are the live home-lab plan's inserted steps (2026-09-27), verbatim:
LLM-tagged, no fenced commands, the verification command inline — invisible
to the §17.624 tag count, which saw 37% Shell on a plan that is nearly all
host work."""
import inspect

import pytest

from app.modules.step_classify import command_writes, step_commands, step_is_hands_on

ADD82 = {"tool": "LLM", "node_type": "task", "title": "Install and enable QEMU Guest Agent in VM 106",
         "prompt_template": "Install qemu-guest-agent inside the palworld-server guest and enable the agent on the VM "
                            "(agent=1 on the VM config), then confirm the agent responds. Done when `qm agent 106 ping` "
                            "returns a successful reply from the guest."}
ADD50 = {"tool": "LLM", "title": "Start container 111 (control-panel)",
         "prompt_template": "Bring LXC container 111 (control-panel) back up so its backend can be launched. Done when "
                            "`pct status 111` reports 'status: running'."}
ADD17 = {"tool": "LLM", "title": "Install the NVIDIA driver 580.173.02 on the Proxmox host",
         "prompt_template": "Install the NVIDIA driver (version 580.173.02) on the Proxmox host (root@pve) so that the "
                            "nvidia-smi utility becomes available there. Done when running `nvidia-smi` on root@pve returns "
                            "the driver version 580.173.02 and reports the Tesla P40."}
ADD88 = {"tool": "LLM", "title": "Install Caddy and write the Caddyfile inside LXC 120",
         "prompt_template": "Install Caddy inside container 120 (caddy-proxy) and create /etc/caddy/Caddyfile with the "
                            "17-line content, writing it block-by-block via `tee -a`. Done when "
                            "`caddy validate --config /etc/caddy/Caddyfile` prints 'Valid configuration'."}
ADD92 = {"tool": "LLM", "title": "Attach veth105i0 to vmbr0",
         "prompt_template": "Set the master of the veth105i0 interface to vmbr0 so it is bridged onto the flat network. "
                            "Done when 'ip -brief link show veth105i0' reports master vmbr0 (no longer fwbr105i0)."}
ADD68 = {"tool": "LLM", "title": "Set static IP on control-panel container 111",
         "prompt_template": "Add ip=192.168.50.25/24,gw=192.168.50.1 to net0 of container 111 (control-panel) via pct set, "
                            "then reboot the container and confirm it holds 192.168.50.25/24 with gateway 192.168.50.1."}
ADD90 = {"tool": "LLM", "title": "Re-verify the host firewall rule counters for port 8790",
         "prompt_template": "Re-run the host firewall rule check (iptables -L PVEFW-HOST-IN -n -v | grep 8790) on root@pve "
                            "to capture the current packet/byte counters and record them in the transcript."}
T38 = {"tool": "LLM", "title": "Document architecture and setup",
       "prompt_template": "Starts from T37. Write comprehensive documentation covering network topology, VLANs, firewall "
                          "rules, service deployment, GPU passthrough, VPN access, and maintenance procedures."}
RESEARCH = {"tool": "LLM", "title": "Summarise the options for GPU passthrough",
            "prompt_template": "Compare VFIO passthrough with vGPU for a Tesla P40 and recommend one, with trade-offs."}
CODE = {"tool": "CodeGen", "title": "Build control panel backend",
        "prompt_template": "Write the Express backend. Done when `npm test` passes and `curl localhost:3001/health` returns 200."}


def test_a_codegen_node_in_a_deploy_job_is_hands_on_so_it_develops():
    # §17.1539 — a CodeGen node normally runs in the sandbox (verifies code, never deploys). In a
    # job that deploys to a measured service, its build steps must go through the develop flow, so
    # a CodeGen node is hands-on when develops_codegen is set (the job brief names a deploy target).
    node = {"title": "Create CSS variables", "tool": "CodeGen",
            "description": "Define CSS variables for the dark theme in the existing stylesheet."}
    # self-contained artifact (no deploy target): unchanged — runs in the sandbox, not hands-on
    on, why = step_is_hands_on(node, shell_backend=False, mcp_enabled=True, develops_codegen=False)
    assert on is False
    # deploy job: hands-on → routed to develop (and §17.1537 deploys it)
    on, why = step_is_hands_on(node, shell_backend=False, mcp_enabled=True, develops_codegen=True)
    assert on is True and why == "develop:codegen"


def test_a_step_that_writes_to_a_machine_is_hands_on():
    on, why = step_is_hands_on(ADD88, shell_backend=False, mcp_enabled=True)
    assert on and why.startswith("writes:tee -a")


def test_a_step_whose_completion_is_observed_by_a_command_is_hands_on():
    for node, cmd in ((ADD82, "qm agent 106 ping"), (ADD50, "pct status 111"), (ADD92, "ip -brief link show veth105i0")):
        on, why = step_is_hands_on(node, shell_backend=False, mcp_enabled=True)
        assert on and why == f"observed:{cmd}", (node["title"], why)


def test_a_user_at_host_target_with_a_command_is_hands_on():
    on, why = step_is_hands_on(ADD17, shell_backend=False, mcp_enabled=True)
    assert on and (why.startswith("observed:nvidia-smi") or why == "target:root@pve")


def test_an_unquoted_command_still_counts_when_its_head_is_known():
    on, why = step_is_hands_on(ADD68, shell_backend=False, mcp_enabled=True)
    assert on and why == "writes:pct set"
    on, why = step_is_hands_on(ADD90, shell_backend=False, mcp_enabled=True)
    assert on and why.startswith("writes:iptables -L"), why   # `| grep` — a pipe the AST sees; the head table calls bare iptables a write


def test_prose_that_happens_to_start_with_a_command_word_is_prose():
    for text in ("Make sure the ip address is static.", "kill the process that holds the port.",
                 "The service (control-panel) should git a new repo.", "docker images are large."):
        node = {"tool": "LLM", "title": "t", "prompt_template": text}
        assert step_is_hands_on(node, shell_backend=False, mcp_enabled=True) == (False, ""), text


def test_writing_and_thinking_steps_stay_executable():
    for node in (T38, RESEARCH):
        assert step_is_hands_on(node, shell_backend=False, mcp_enabled=True) == (False, "")


def test_tools_with_their_own_executor_keep_their_classification():
    assert step_is_hands_on(CODE, shell_backend=False, mcp_enabled=True) == (False, "")   # the sandbox runs it
    assert step_is_hands_on({"tool": "Shell", "title": "x"}, shell_backend=False, mcp_enabled=True) == (True, "tool:shell")
    assert step_is_hands_on({"tool": "Shell", "title": "x"}, shell_backend=True, mcp_enabled=True) == (False, "")
    assert step_is_hands_on({"tool": "human"}, shell_backend=True, mcp_enabled=True) == (True, "tool:human")
    assert step_is_hands_on({}, shell_backend=False, mcp_enabled=True) == (False, "")


def test_unparsable_is_not_evidence():
    """§17.1165 — a detector that decides 'is this hands-on?' fails OPEN."""
    assert command_writes("if [ then ((( ") is None
    assert command_writes("") is None
    assert command_writes("tee -a /etc/x") is True
    assert command_writes("sudo apt install -y qemu-guest-agent") is True
    assert command_writes("qm status 106") is False
    assert command_writes("cat /etc/hosts > /tmp/copy") is True
    node = {"tool": "LLM", "title": "Explain", "prompt_template": "Done when `((( broken` shows."}
    assert step_is_hands_on(node, shell_backend=False, mcp_enabled=True) == (False, "")


def test_step_commands_finds_inline_and_fenced_but_not_paths_or_values():
    cmds = [c for c, _ in step_commands("Create `/etc/caddy/Caddyfile` (`agent=1`) via `tee -a`.\n```bash\nqm start 106\n```")]
    assert cmds == ["qm start 106", "tee -a"]


def test_the_four_consumers_are_wired():
    from app.modules import execution_agent, execution_compile
    gate = inspect.getsource(execution_agent._classify_dag_executability)
    assert "step_is_hands_on(dict(r))" in gate and '== "checkpoint"' in gate and "hands_on_by_text" in gate
    run = inspect.getsource(execution_agent.execute_next_node)
    assert "hands_on_step_as_runbook" in run and 'tool, tool_lower = "Shell", "shell"' in run
    comp = inspect.getsource(execution_compile)
    assert comp.count("step_is_hands_on(dict(") >= 2, "the banner count and the deliverable kind both read what a step does"


def test_a_verify_step_in_a_deploy_job_is_hands_on_shell():
    # §17.1545 — a verify step in a DEPLOY job checks deployed machine state; as an LLM task it writes
    # the pct-exec commands as prose and is failed "INSTRUCTIONS, not work" (live ae721781 T17-T18v2).
    # With deploy_job it is hands-on → Shell (the runbook executor runs the check).
    for title in ("Verify media-request", "Verify existing frontend components are still imported",
                  "Check the health dashboard renders", "Prove the Byparr cards show"):
        node = {"tool": "LLM", "title": title}
        on, why = step_is_hands_on(node, shell_backend=False, mcp_enabled=True, deploy_job=True)
        assert on and why.endswith("deploy-verify"), (title, on, why)
    # OFF in a non-deploy job: a reasoning verify stays an LLM task
    node = {"tool": "LLM", "title": "Verify the summary is coherent"}
    assert step_is_hands_on(node, shell_backend=False, mcp_enabled=True, deploy_job=False) == (False, "")
    # a non-observe title in a deploy job is NOT swept in by this branch
    node = {"tool": "LLM", "title": "Summarize the findings"}
    assert step_is_hands_on(node, shell_backend=False, mcp_enabled=True, deploy_job=True) == (False, "")


def test_the_llm_flip_site_passes_deploy_job():
    # §17.1545 — the execution flip site reads refined_brief and passes deploy_job to the classifier.
    import pathlib
    ea = pathlib.Path("app/modules/execution_agent.py").read_text()
    assert "deploy_job=bool(deploy_target_guest(str(_rb_llm or" in ea, "LLM flip must pass deploy_job"


def test_verify_addendum_is_wired_at_every_runbook_dispatch():
    # §17.1547 — a verification Shell step gets the verify addendum at all three runbook dispatch sites
    # (non-stream, stream, verifier regen), so it checks existing state instead of asking a design question.
    import pathlib
    ea = pathlib.Path("app/modules/execution_agent.py").read_text()
    assert ea.count("_system_for_tool(tool) + _verify_add") == 3, "all three dispatch sites must append _verify_add"
    assert 'if _LEADING_OBSERVE_RE.match(_vtitle) or _vtype in ("verify"' in ea
    assert "EXECUTION_SYSTEM_VERIFY_ADDENDUM" in ea
    from app.modules.prompt_assembly import EXECUTION_SYSTEM_VERIFY_ADDENDUM as A
    low = A.lower()
    assert "verification" in low and "read-only check" in low
    assert "design" in low and "option" in low  # it forbids design/implementation options
