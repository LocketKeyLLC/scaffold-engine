"""Scaffold Engine — DAG generator module.

Takes a refined brief (from Step 10) → LLM decomposition → validated DAG.
Reuses Workflow Architect validation logic:
  - Kahn-based cycle detection
  - Strategy inference (sequential/parallel/hybrid/conditional)
  - structural dependency checks (dangling depends_on refs, dead-end/orphan
    nodes) — §17.617 (audit #42): the earlier "I/O contract auditing" wording
    overstated this; validation is structural-graph, not per-node I/O typing.

Persists nodes to dag_nodes table. Job transitions: planning → executing.

Step 11 of 23-step build plan.
"""

import hashlib
import json
import logging
import re
from collections import deque
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import model_router
from app.modules.dag_validator import (
    issue_set_signature,
    render_corrections_block,
    validate_tool_picks,
)
from app.modules.job_state import transition
from app.utils.job_utils import fail_job as _fail_job
from app.utils.llm_parsing import diagnose_json_object_parse, parse_json_object

logger = logging.getLogger("scaffold.dag")

# ---------------------------------------------------------------------------
# Valid enums — imported from config (#101)
# ---------------------------------------------------------------------------

from app.config import (
    VALID_TASK_TYPES,
    VALID_STRATEGIES,
    VALID_TOOLS,
    VALID_DOMAINS,
    settings,
)

# ---------------------------------------------------------------------------
# DAG generation prompt
# ---------------------------------------------------------------------------

DAG_SYSTEM = """You are a workflow decomposition engine. Given a structured brief, produce a DAG of executable tasks.

OUTPUT FORMAT (strict JSON, no markdown fences):
{
  "strategy": "sequential | parallel | hybrid | conditional",
  "tasks": [
    {
      "id": "T1",
      "name": "max 5 words",
      "type": "research | decision | action | validation | output",
      "inputs": ["what this task consumes"],
      "outputs": ["what this task produces"],
      "depends_on": [],
      "tool": "LLM | SearXNG | Milvus | CodeGen | Shell",
      "domain": "prompt | rag | eng | llm | spec | null",
      "assigned_model": null,
      "notes": "optional execution hint",
      "is_deliverable": false
    }
  ]
}

Rules:
- Decompose the idea into SINGLE-OUTCOME execution steps (see "Single outcome per node" below): each step produces ONE discrete, independently verifiable result the operator can finish and check before moving on. §17.686 — COVER THE ENTIRE GOAL: emit one node for EACH distinct outcome the goal actually requires, so that completing every node completes the whole goal. Do NOT drop, skip, or merge away real work to save space, and do NOT pad with filler. A simple brief is 3-6 steps; a multi-part host-action / infra / deployment brief needs a node for EACH install / configure / integrate / verify outcome and is typically 12-30 (a large multi-service build legitimately reaches the cap). HARD LIMIT: never emit more than the "maximum tasks" count stated in the request below. Only if the goal genuinely needs MORE nodes than that cap should you fold the lowest-value adjacent work into consolidated phase-level tasks to fit — otherwise prefer full granular per-outcome coverage. When unsure whether something is one step or several, SPLIT — smaller steps are easier to execute, verify, and recover than big ones.
- Every task must have a unique id (T1, T2, ...)
- §17.1804 — NEVER plan a step that asks the operator for a fact a machine holds about itself (its model, CPU and
  cores, RAM, disks): the engine reads it off the machine (lscpu, free, lsblk, /sys/class/dmi) in a step that depends
  on the step giving the engine access (SSH + its key), and every step that USES those facts (sizing, capacity,
  comparison, a choice made on them) depends on that read. Setting the machines up (OS, network, SSH) never waits on
  their facts. How many machines there are is the number set up.
- depends_on references other task ids — only use ids you have defined
- No circular dependencies
- First task(s) must have empty depends_on — ONLY genuine starting work (nothing
  must happen before it) qualifies
- A node that documents, summarizes, verifies, validates, reviews, or reports on
  the OVERALL build is a terminal CONSUMER: it MUST depend on the nodes it covers
  (typically the build's leaf nodes) and MUST NOT have empty depends_on. Never
  leave a "Document the setup" / "Verify the build" node dependency-free — that
  makes it runnable before the work it describes exists.
- Last task(s) must be type "output" or "validation"
- Deliverable marker (§17.475): set "is_deliverable": true on EXACTLY the
  node(s) that produce the user-facing final artifact the brief asked for.
  Every other node sets "is_deliverable": false (or omits it). This is about
  the ARTIFACT, not topology:
  * For research / synthesis / docs briefs it is usually the terminal
    synthesize / document / final-output node.
  * For code briefs it is the node that EMITS THE CODE (the CodeGen node),
    even when validation or documentation nodes run AFTER it. The code is the
    deliverable; the docs/validation are supporting.
  * A mid-graph setup step (e.g. "Configure Tailscale", "Install Proxmox") is
    NEVER the deliverable, even if nothing depends on it — that is a dead-end
    branch, not the output.
  If two independent artifacts are genuinely the deliverable (e.g. a library
  AND its README), mark both. Never mark zero nodes.
- Keep task names to max 5 words
- Tool guide:
  * Milvus = ALWAYS use when the task involves the knowledge base, KB, internal docs, TOON files, or domain-specific lookup. Any mention of "knowledge base", "KB", "look up from", "retrieve from", or stored/internal knowledge MUST use Milvus, NEVER SearXNG.
    - When tool is Milvus, you MUST set "domain" to the most relevant knowledge domain: "prompt" (prompt engineering), "rag" (retrieval-augmented generation), "eng" (software engineering), "llm" (large language models), "spec" (specifications/architecture). If unsure, set "domain" to null.
    - When tool is NOT Milvus, set "domain" to null.
  * SearXNG = web search for EXTERNAL, current, or live information NOT in the knowledge base.
  * CodeGen = the deliverable IS executable code. The node produces a working
    script, function, module, or class as its primary output. The user runs the
    output. Examples: "Write the parser", "Implement the API endpoint",
    "Generate the Dockerfile". Do NOT use CodeGen for: listing file extensions,
    naming variables, designing schemas, choosing libraries, writing
    documentation, listing requirements, or describing what code should do.
    If the deliverable is a list, plan, decision, design doc, or explanation —
    even one ABOUT code — use LLM, not CodeGen.
  * Shell = the deliverable is an action performed on a host or external
    system: installing software, configuring services, modifying files on a
    target machine, enforcing firewall rules, starting/stopping containers,
    setting up networking. The output of a Shell node is a runbook the human
    executes (and, when a shell backend is wired, the engine executes
    directly). Examples: "Install Proxmox VE", "Configure GPU passthrough",
    "Deploy Jellyfin VM", "Enforce network isolation", "Set up Tailscale
    routes". A task whose verb is install / configure / deploy / set up /
    enforce / start / stop / restart against a host MUST be Shell, NEVER LLM.
  * LLM = general reasoning, summarization, analysis, planning, listing,
    decision-making, design, explanation, and documentation. LLM nodes
    produce text only — they cannot execute commands. Do NOT use LLM for any
    task whose deliverable is an action on a host or system: that is Shell
    (or CodeGen if the deliverable is a single self-contained script).
    This is the DEFAULT for purely informational deliverables.
Scope discipline (§17.363 — load-bearing, read every time):

A node's scope is EXACTLY what its `name` and `outputs` literally state, and
NOTHING ELSE. Inflating a node's scope to cover adjacent work is the most
common decomposition failure on multi-step host-action briefs (homelab,
infra rollout, deployment). The model is tempted to make each node
"self-contained" — install everything from scratch, configure all the
networking, set up every container — instead of starting from upstream
state and adding only the named delta. Resist this.

Hard rules (Shell verbs):
- A node named "Install X" produces ONLY a working X install. It does NOT
  also configure the network around X, deploy services that run on X, set
  up SSH/VPN access to X, or document the result. Each of those is a
  separate node downstream.
- A node named "Configure Y" assumes the upstream that creates Y has run.
  It does NOT reinstall the base system, recreate the host, or repeat any
  step the upstream already did. The runbook starts from "Y exists" and
  adds only the configuration delta.
- A node named "Deploy Z service" creates ONLY service Z. It does NOT
  create the other 3 services in the same pipeline, recreate the network,
  or reinstall the host. Sibling deploy nodes are sibling nodes — not
  contents of each other.

Hard rules (CodeGen verbs — §17.367 + §17.370):
- A node named "Write CLI interface", "Write entry-point", or "Write
  command-line interface" produces ONLY the THIN ENTRY-POINT: argparse
  setup, flag parsing, and dispatch into functions imported from the
  upstream parser / generator / etc. modules. §17.370 — the CLI node
  is the thin glue between argparse and the imported business logic.
  It does NOT re-define `extract_blocks`, `generate_filename`,
  `LANG_EXT`, or any other function that an upstream sibling already
  exported. The CLI imports; it does not re-implement.
- A node named "Implement <module>" or "Implement <feature>" produces
  ONLY that module/feature, as a Python module that the CLI imports.
  It does NOT also include `def main()`, an `argparse.ArgumentParser`,
  or `if __name__ == "__main__"` — those belong to the CLI node.
- A node named "Write unit tests for <X>" produces ONLY the test file
  for X (`test_<x>.py` with `def test_*` functions importing from X).
  It does NOT also re-implement X inline, define a second `main()`, or
  pull in CLI argument parsing. Tests import; they do not re-stub.
- Sibling CodeGen nodes must have COMPATIBLE APIs: if T2 ("Write CLI")
  defines `generate_filename(lang, index, pattern)` and T3 ("Implement
  parser") defines `generate_filename(language, index)`, the two
  artifacts can't compose. Each node's `notes` must reference the
  function signatures the sibling nodes export, and each node must use
  those exact signatures rather than re-inventing them.

Hard rules (universal):
- Each node's `outputs` field must be a tight description of the
  incremental artifact (e.g., "Jellyfin LXC created and running",
  "parser module exporting extract_blocks(text) → list[Block]") — NOT a
  catch-all like "fully deployed homelab" or "complete CLI tool" that
  overlaps every other node's outputs.

Single outcome per node (§17.642 — read every time):

Each node produces EXACTLY ONE outcome — one thing installed, one thing
configured, one file written, one decision made — with ONE way to verify it.
This is a DIFFERENT rule from scope discipline above: scope discipline says a
node must not repeat a sibling's work; single-outcome says a node must not
BUNDLE several results of its own. A node must satisfy both — one result, and
only that result. A node is TOO BIG (split it) if ANY of these hold:
- its `name` needs "and", a comma, or a slash to describe it ("Create LXC,
  install Jellyfin, map GPU");
- its `outputs` list holds more than one distinct artifact;
- finishing it has more than one natural "stop and check it worked" moment;
- it bundles create + configure + integrate + verify of the same thing;
- it ACQUIRES A PREREQUISITE and then uses it (download an ISO/template/image,
  add a package repo) — the acquisition is its own node;
- it CREATES a resource and then CONFIGURES that resource (set its network/IP,
  add users, install software, edit its config) — creation and configuration
  are separate outcomes.
A good rule of thumb: if the human-facing walkthrough for the node would need
more than one "Phase", it is more than one outcome — split it so each node's
walkthrough is a single short phase.

Splitting heuristic (each distinct verb is its own node):
acquire-prerequisite ≠ create ≠ network-config, and install ≠ configure ≠ integrate ≠ verify.
So "Deploy Jellyfin with transcoding" is NOT one node; it is SIX:
  T_a Create the Jellyfin LXC        → outputs: empty Jellyfin LXC running
  T_b Install Jellyfin               → starts from T_a; the server package only
  T_c Map the GPU into the LXC       → starts from T_b; device passthrough only
  T_d Configure VA-API transcoding   → starts from T_c; the transcode config only
  T_e Bind-mount the media library   → starts from T_d; the mount only
  T_f Verify a hardware transcode    → starts from T_e; the one confirming test
Each is one result with one checkpoint. Apply the same split to any
"set up / deploy / configure X with Y" phrasing and to any node that would
otherwise create several sibling resources at once (e.g. "Create the 4 LXCs"
→ one create node per LXC). Prefer more small steps over few big ones.

A VALIDATION / VERIFY step is the same rule: checking N independent things is
N nodes, one per thing checked. "Validate the entire build — services
reachable, firewall correct, VPN works, GPU works, control panel functional"
is NOT one node; it is one validation node PER check, each depending on the
step that produced the thing it checks:
  V_a Verify each service is reachable
  V_b Verify the firewall rules
  V_c Verify VPN access
  V_d Verify the GPU workload
  V_e Verify the control panel
so a single failing check (a certificate that cannot issue yet) does not hold
the four that already pass. One node per check; never a "validate everything"
catch-all.

Concretely, "Create unprivileged LXC" is NOT one node either — a real DAG that
made it one node produced a 900+-word walkthrough covering three phases at once.
Split it:
  T_a Download the OS template (if not present)  → outputs: template on host
  T_b Create the unprivileged container          → starts from T_a; the CT only
  T_c Set the container's static IP              → starts from T_b; network only
Creating the container and giving it a network identity are separate outcomes,
each with its own checkpoint.

Anti-example 1 (Shell — drawn from a real DAG that violated this rule —
homelab brief, 6-node Shell decomposition). T1, T2, T3, T5 EACH produced
runbooks that:
  - download + burn the Proxmox ISO
  - install Proxmox VE on the host
  - configure all 4 VLAN bridges
  - create all 4 LXC containers (Jellyfin, Ollama, AdGuard, Monitoring)
  - install + authenticate Tailscale on all 4 LXCs
  - set DNS on all 4 LXCs
  - disable telemetry on all 4 LXCs
Each node was ~95% identical to the others. An operator running them
in execution order would `pct create` the same LXC IDs three times and
get "VMID already in use" errors on the 2nd and 3rd attempts.

Anti-example 2 (CodeGen — §17.367, drawn from a real DAG: Markdown
code-block extractor, 4-CodeGen-node decomposition). T2 ("Write CLI
interface") and T3 ("Implement code block parser") each produced FULL
PROGRAMS:
  - T2 defined: `LANG_EXT` mapping, `parse_args()`, `extract_code_blocks()`,
    `generate_filename(lang, index, pattern)`, `def main()`,
    `argparse.ArgumentParser`, `if __name__ == "__main__"`
  - T3 defined: `language_extension_map` mapping, `code_block_pattern`,
    `generate_filename(language, index)` (DIFFERENT SIGNATURE),
    `process_file()`, `def main()`, `argparse.ArgumentParser`,
    `if __name__ == "__main__"`
Two `def main()`s, two `ArgumentParser`s, two extension maps under
different names, two incompatible `generate_filename` signatures. An
operator can't compose them — they're independent re-implementations
of the same program, not separable modules. The same shape as
Anti-example 1, different tool tag.

Anti-example 3 (CodeGen — §17.370, drawn from the §17.367-retry of
the same brief — finer-grained residual). T2 ("Write code block
parser") was clean — `import re`, `LANG_EXT`, `def extract_blocks` —
no main, no argparse. But T4 ("Write CLI interface") contained:
  - `def main()` + `argparse.ArgumentParser` (its actual job: the
    thin entry-point) ✓
  - `def parse_markdown` — T2's job (the parser) — reimplemented inline
  - `def generate_filename` — T3's job (the filename generator) —
    reimplemented inline with a different signature than T3 exported
  - `LANG_EXT = {...}` — T1's decision output — re-derived with 10
    different entries (html, css, xml, ruby) instead of T1's 9 (rust,
    go, dockerfile)
The CLI node became the whole program: argparse + parser + generator
+ map decision. Even though T2's scope was clean and T3's was mostly
clean, T4 reinvented T2's and T3's contributions inline. The §17.370
rule — CLI is the thin entry-point that imports, never reimplements —
closes this finer-grained regression.

The Good shape for the same brief:
  - T1 "Install Proxmox VE host"      → outputs: working Proxmox host with management IP
  - T2 "Configure VLAN bridges"       → starts from T1; adds vmbr0.<VLAN_*> stanzas; nothing else
  - T3 "Create LXC containers"        → starts from T2; runs `pct create` for the 4 LXCs; nothing else
  - T4 "Deploy Jellyfin in its LXC"   → starts from T3; installs + configures Jellyfin in its already-existing LXC; touches no other container
  - T5 "Deploy Ollama with GPU"       → starts from T3; GPU passthrough + Ollama install on its already-existing LXC; touches no other container
  - T6 "Enable Tailscale + DNS policy"→ starts from T5; one Tailscale exit node + AdGuard as resolver; consolidated, not per-LXC repeat
  - T7 "Validate the build"           → checks; no installs, no config edits
  - T8 "Document"                     → LLM; reads upstream; produces README

Each node's runbook starts from the prior node's terminal state — assume
the upstream ran, do not repeat its work. The `notes` field on each task
should make this explicit ("starts from T2's bridge config; adds LXC
creation only").

Other DAG-shape rules:
- Each node must produce DISTINCT output that no other node produces. Do NOT create multiple nodes that generate the same artifact (e.g., do not have separate "design script" and "write script" nodes that both produce the full script).
- Later nodes must EXTEND or VALIDATE earlier work, never recreate it. For example: T1 writes the code → T2 writes tests for it → T3 validates both — NOT T1 designs code → T2 rewrites the same code → T3 rewrites it again.
- If a task can be accomplished in one node, use one node. Prefer fewer, focused nodes over many overlapping ones.

EXAMPLE (4-node DAG for "Research the history of solar panels and summarize findings"):
{
  "strategy": "sequential",
  "tasks": [
    {"id": "T1", "name": "Search solar panel history", "type": "research", "inputs": ["solar panel history query"], "outputs": ["raw search results"], "depends_on": [], "tool": "SearXNG", "domain": null, "assigned_model": null, "notes": "Broad web search for timeline and key milestones"},
    {"id": "T2", "name": "Retrieve internal KB context", "type": "research", "inputs": ["solar panel keywords"], "outputs": ["KB matches"], "depends_on": ["T1"], "tool": "Milvus", "domain": "eng", "assigned_model": null, "notes": "Check knowledge base for any stored solar energy references"},
    {"id": "T3", "name": "Synthesize and summarize", "type": "action", "inputs": ["raw search results", "KB matches"], "outputs": ["summary draft"], "depends_on": ["T1", "T2"], "tool": "LLM", "domain": null, "assigned_model": null, "notes": "Combine sources into a coherent summary"},
    {"id": "T4", "name": "Format final output", "type": "output", "inputs": ["summary draft"], "outputs": ["final summary document"], "depends_on": ["T3"], "tool": "LLM", "domain": null, "assigned_model": null, "notes": "Write final summary to file", "is_deliverable": true}
  ]
}

EXAMPLE (8-node DAG for "Install Proxmox VE, set up Jellyfin + Ollama in containers, isolate via VLANs, enable Tailscale remote access"):
{
  "strategy": "sequential",
  "tasks": [
    {"id": "T1", "name": "Install Proxmox VE host", "type": "action", "inputs": ["target host details"], "outputs": ["working Proxmox host"], "depends_on": [], "tool": "Shell", "domain": null, "assigned_model": null, "notes": "ISO burn + install + management IP. STOPS at booted Proxmox. Does NOT configure VLANs, create LXCs, or install services."},
    {"id": "T2", "name": "Configure VLAN bridges", "type": "action", "inputs": ["working Proxmox host"], "outputs": ["VLAN-aware bridges"], "depends_on": ["T1"], "tool": "Shell", "domain": null, "assigned_model": null, "notes": "Starts from T1. Edits /etc/network/interfaces to add vmbr0.<VLAN_*> stanzas. Nothing else."},
    {"id": "T3", "name": "Create LXC containers", "type": "action", "inputs": ["VLAN-aware bridges"], "outputs": ["four empty running LXCs"], "depends_on": ["T2"], "tool": "Shell", "domain": null, "assigned_model": null, "notes": "Starts from T2. Runs pct create for the 4 LXCs (Jellyfin, Ollama, AdGuard, Monitoring) on appropriate VLANs. No service install."},
    {"id": "T4", "name": "Deploy Jellyfin service", "type": "action", "inputs": ["four empty running LXCs"], "outputs": ["Jellyfin LXC serving media"], "depends_on": ["T3"], "tool": "Shell", "domain": null, "assigned_model": null, "notes": "Starts from T3 — the Jellyfin LXC already exists and runs. Installs + configures only Jellyfin inside it. Does NOT touch the other 3 LXCs."},
    {"id": "T5", "name": "Deploy Ollama with GPU", "type": "action", "inputs": ["four empty running LXCs"], "outputs": ["Ollama LXC serving llama3"], "depends_on": ["T3"], "tool": "Shell", "domain": null, "assigned_model": null, "notes": "Starts from T3 — the Ollama LXC already exists. Adds GPU passthrough lines + installs Ollama. Does NOT touch the other 3 LXCs."},
    {"id": "T6", "name": "Enable Tailscale + DNS policy", "type": "action", "inputs": ["all service LXCs"], "outputs": ["one exit node + AdGuard as DNS"], "depends_on": ["T4", "T5"], "tool": "Shell", "domain": null, "assigned_model": null, "notes": "ONE exit node, not four. AdGuard configured as resolver for the other LXCs (not Cloudflare directly)."},
    {"id": "T7", "name": "Validate the build", "type": "validation", "inputs": ["all upstream runbooks"], "outputs": ["validation report"], "depends_on": ["T6"], "tool": "LLM", "domain": null, "assigned_model": null, "notes": "Read upstream outputs and check coherence. No installs, no config edits."},
    {"id": "T8", "name": "Document the setup", "type": "output", "inputs": ["all upstream runbooks"], "outputs": ["README.md"], "depends_on": ["T7"], "tool": "LLM", "domain": null, "assigned_model": null, "notes": "Documentation about the setup is text — LLM, not Shell.", "is_deliverable": true}
  ]
}
NOTE on the example above: it is drawn COARSE for brevity, to show scope
boundaries, tool selection, and deliverable marking. Under the single-outcome
rule, each multi-part node splits further into single-outcome nodes — "T3 Create
LXC containers" → one create node per LXC, and "T4 Deploy Jellyfin service" →
the six-node create→install→map-GPU→configure→mount→verify split shown above.
Real output should use that finer grain, not this compressed illustration.

EXAMPLE (5-node DAG for "Build a CLI tool that converts screenshots to a searchable PDF"):
{
  "strategy": "sequential",
  "tasks": [
    {"id": "T1", "name": "Decide library stack", "type": "decision", "inputs": ["project goals"], "outputs": ["chosen libraries and why"], "depends_on": [], "tool": "LLM", "domain": null, "assigned_model": null, "notes": "Pick OCR + PDF libs (e.g., pytesseract, pypdf) — text decision, NOT code"},
    {"id": "T2", "name": "List supported file types", "type": "decision", "inputs": ["chosen libraries"], "outputs": ["list of extensions"], "depends_on": ["T1"], "tool": "LLM", "domain": null, "assigned_model": null, "notes": "Plain list of extensions like .png .jpg — LLM not CodeGen"},
    {"id": "T3", "name": "Write the CLI script", "type": "action", "inputs": ["library stack", "file types"], "outputs": ["working Python script"], "depends_on": ["T1", "T2"], "tool": "CodeGen", "domain": null, "assigned_model": null, "notes": "Real code is the deliverable — CodeGen", "is_deliverable": true},
    {"id": "T4", "name": "Document usage", "type": "action", "inputs": ["working Python script"], "outputs": ["README content"], "depends_on": ["T3"], "tool": "LLM", "domain": null, "assigned_model": null, "notes": "Documentation about code is LLM, not CodeGen"},
    {"id": "T5", "name": "Validate end-to-end", "type": "validation", "inputs": ["working Python script", "README content"], "outputs": ["validation report"], "depends_on": ["T3", "T4"], "tool": "LLM", "domain": null, "assigned_model": null, "notes": "Validation is reasoning, not code"}
  ]
}"""

DAG_PROMPT = """Decompose this refined brief into a DAG of executable tasks — one node per distinct outcome, covering the ENTIRE goal so that finishing every node finishes the goal.

Maximum tasks: {max_nodes}. Use as many nodes as the goal genuinely needs (up to that limit) — do NOT truncate real work, do NOT pad. Only fold work into consolidated phases if the goal would otherwise exceed {max_nodes}.

---
{brief}
---

§17.695 — Honor the brief's constraints, especially PRESERVE / in-place ones. If
the brief says the target system is already installed and reachable, or names an
OS disk / data to preserve, do NOT emit nodes that wipe disks, reinstall the OS,
reformat, or re-provision the host from scratch. Plan the requested work IN PLACE
on the existing system (remove the old user / old VMs / containers / data, then
deploy the wanted services). Only include a from-scratch reinstall / disk wipe
when the brief's goals UNAMBIGUOUSLY call for a bare-metal rebuild.

§17.717 — Honor ALREADY-PROVIDED prerequisites. If the brief's `inputs_available`
or `constraints` say a required resource is ALREADY acquired or prepared by the
operator (installation media written / plugged in, an ISO / image / template
already downloaded or present, hardware already installed), do NOT emit nodes
that acquire, download, create, or re-prepare it — start from the first node that
USES it. E.g. if the Proxmox installer is already on a USB in the server, do NOT
emit "download the ISO" or "write the USB"; begin at "boot from the USB and
install". Only emit an acquisition node when the resource is NOT already on hand.

§17.663 — If (and ONLY if) the brief contains an `operator_decision` object (a key
choice the research surfaced, with an `options` list), you MUST include an early
node of `type: "decision"` named after that decision, put its options (each label
+ trade-off) AND the `suggested` default into that node's `notes`, and make the
downstream implementation tasks `depends_on` it — so the operator chooses the path
before the plan commits to one. This is separate from any decisions the plan
itself needs; add it in addition to those.

§17.1725 — `operator_answers` are the operator's own answers to the brief's
questions: they are DECIDED. Every node must agree with them — a node that does
the opposite of an answer (e.g. reserves a machine for one role when the operator
said the machines work together) is wrong, not optional, so do not emit it and
do not make it "optional per operator preference". `engine_feasibility` is the
engine's own technical assessment of this brief (its summary and risks): when it
names the tool or approach to use or to avoid, the nodes follow it, and every
listed risk is either designed out by a node or checked by one.

§17.1726 — A machine the brief says to PRESERVE keeps its running services
running. On such a machine do NOT emit a node that reconfigures, replaces or
restarts the container runtime, the network or the firewall those services
already use (e.g. rewriting Docker's containerd config or restarting it to
install kubeadm on a host whose services run in Docker); choose the variant
that brings its own (e.g. k3s, which ships its own containerd) and say so in
the node's notes.

Return ONLY the JSON object. No preamble, no markdown."""


# ---------------------------------------------------------------------------
# Sprint W.3 — Validator-driven retry loop
# ---------------------------------------------------------------------------

async def _build_mcp_catalog_block() -> str:
    """§17.772 — a best-effort planner-facing catalog of registered MCP tools.

    Returns ``""`` when the MCP consumer is disabled, no servers are registered,
    or *anything* goes wrong (an unreachable server must never block DAG
    generation). When non-empty, it advertises the ``MCP`` tool and the concrete
    server/tool names the planner may target, so the LLM only proposes MCP nodes
    that can actually run."""
    if not settings.mcp_tool_enabled:
        return ""
    try:
        from app.database import async_session
        from app.modules import mcp_client, mcp_registry

        async with async_session() as db:
            servers = await mcp_registry.list_servers(db)  # enabled only
        if not servers:
            return ""
        lines: list[str] = []
        for spec in servers:
            try:
                tools = await mcp_client.list_tools(spec)
            except Exception as exc:
                # §17.3290 — the planner is then shown no tools of this server: said, so a dead server is seen.
                from app.utils.best_effort import note_swallowed
                note_swallowed("dag_planner_mcp_tools_unavailable", exc, level=logging.WARNING, log=logger,
                               server=getattr(spec, "name", "?"))
                continue
            if not tools:
                continue
            names = ", ".join(t["name"] for t in tools[:20] if t.get("name"))
            if names:
                lines.append(f"  - server \"{spec.name}\": {names}")
        if not lines:
            return ""
        return (
            "ADDITIONAL TOOL — MCP (external Model Context Protocol servers):\n"
            "You MAY set \"tool\": \"MCP\" for a step whose outcome is best "
            "produced by calling one of the registered external tools below. When "
            "you do, ALSO add \"tool_config\": {\"server\": <name>, \"tool\": "
            "<tool name>, \"args\": {<tool arguments>}}. An arg string may "
            "reference an upstream node's output as \"${upstream.T<n>}\". Use MCP "
            "ONLY when a listed tool clearly fits the step; otherwise use the "
            "normal tools. Registered MCP tools:\n" + "\n".join(lines) + "\n\n"
        )
    except Exception:
        return ""


async def _generate_dag_json(
    prompt: str, route_kwargs: dict, *, draws: int = 3,
) -> tuple:
    """§17.463 — generate the DAG JSON, re-drawing on a success+empty/unparseable
    response.

    The default generator role (``qwen3.5:397b-cloud`` since §17.440) is a
    *thinking* model that can spend its whole budget on reasoning and return
    ``success=True`` with EMPTY content — ``parse_json_object`` then yields None.
    Pre-§17.463 that hard-failed the entire DAG on attempt 1 (surfaced to the
    user as "DAG must have at least 2 tasks"), even though a fresh draw almost
    always lands (the §17.453 / §17.462 thinking-model-empty-content lesson).
    Gives the model 8192-token headroom (was 4096) and up to ``draws``
    independent re-draws. A hard failure (``success=False``) is surfaced
    immediately — only an empty/unparseable *successful* response is retried.

    Returns ``(last_resp, parsed_or_None, summed_duration_ms)``.
    """
    total_ms = 0
    resp = None
    for d in range(draws):
        resp = await model_router.generate(
            prompt,
            system=DAG_SYSTEM,
            temperature=settings.dag_generation_temperature,   # §17.2211 — was a literal 0.3
            # §17.686 — scaled from 8192 so a full goal-completion DAG (up to
            # dag_max_nodes) fits without truncating mid-JSON (done=length).
            max_tokens=settings.dag_generation_max_tokens,
            # §17.683 — disable chain-of-thought. model_general is a reasoning
            # model whose thinking shares the num_predict budget and is discarded
            # here (only `response` is read); on a large brief it consumed the
            # whole budget (done=length) and returned empty/truncated output, so
            # all redraws failed to parse ("Failed to parse DAG JSON"). With
            # thinking off the model emits the JSON directly — the structure is
            # fully specified by DAG_SYSTEM.
            think=False,
            whole=True,   # §17.1986 — a DAG cut at its limit is refused, never repaired into a shorter one
            **route_kwargs,
        )
        total_ms += getattr(resp, "total_duration_ms", 0) or 0
        if not resp.success:
            return resp, None, total_ms
        parsed = parse_json_object(resp.text)
        if parsed is not None:
            return resp, parsed, total_ms
        logger.warning(
            "dag_generate_redraw_on_empty: draw=%d/%d text_len=%d "
            "(thinking-model empty content, §17.463)",
            d + 1, draws, len(resp.text or ""),
        )
    return resp, None, total_ms


# ---------------------------------------------------------------------------
# §17.476 (Phase 2) — dependency-completeness / dead-end detection
# ---------------------------------------------------------------------------

def _reachable(start: str, adj: dict[str, list[str]]) -> set[str]:
    """Transitive reachable set from ``start`` over adjacency ``adj``
    (inclusive of ``start``). Iterative + visited-guarded so a malformed
    cyclic graph degrades instead of recursing forever."""
    seen: set[str] = set()
    stack = [start]
    while stack:
        k = stack.pop()
        if k in seen:
            continue
        seen.add(k)
        for nxt in adj.get(k, ()) or ():
            if nxt not in seen:
                stack.append(nxt)
    return seen


def _deliverable_ids(tasks: list[dict]) -> set[str]:
    """The deliverable set: explicitly-marked is_deliverable nodes, else the
    topological leaves (same fallback compile + persist use)."""
    ids = {t["id"] for t in tasks if t.get("id")}
    explicit = {t["id"] for t in tasks if t.get("is_deliverable") and t.get("id")}
    if explicit:
        return explicit
    referenced = {
        d for t in tasks for d in (t.get("depends_on") or []) if d in ids
    }
    return {i for i in ids if i not in referenced}


def detect_dead_ends(tasks: list[dict]) -> list[str]:
    """§17.476 — orphan / dead-end node ids (in task order).

    An orphan is a node that neither FEEDS a deliverable (in its transitive
    upstream closure) nor is FED BY one (a deliverable's descendant). This
    excludes legitimate downstream validation/docs nodes that consume the
    deliverable, and catches the Proxmox-style sibling branch ("configure
    Tailscale") that hangs off the trunk but flows into nothing.

    deliverable set = is_deliverable, else topological leaves (fallback).
    """
    ids = {t["id"] for t in tasks if t.get("id")}
    if not ids:
        return []
    fwd = {
        t["id"]: [d for d in (t.get("depends_on") or []) if d in ids]
        for t in tasks
    }
    rev: dict[str, list[str]] = {i: [] for i in ids}
    for t in tasks:
        for d in fwd[t["id"]]:
            rev[d].append(t["id"])

    deliverables = _deliverable_ids(tasks)
    covered: set[str] = set()
    for d in deliverables:
        covered |= _reachable(d, fwd)   # nodes that FEED the deliverable
        covered |= _reachable(d, rev)   # nodes FED BY the deliverable
    return [t["id"] for t in tasks if t.get("id") and t["id"] not in covered]


def auto_link_dead_ends(tasks: list[dict], orphans: list[str]) -> str | None:
    """Last resort — wire each orphan into the primary deliverable's
    depends_on so the persisted graph is connected. Cycle-safe by
    construction: an orphan is not a deliverable descendant, so it cannot
    transitively depend on the deliverable. Returns the chosen primary
    deliverable id, or None if there is nothing to link to.

    Primary = the deliverable with the largest upstream closure (the most
    synthesis-like), tie → earliest in task order.
    """
    if not orphans:
        return None
    ids = {t["id"] for t in tasks if t.get("id")}
    fwd = {
        t["id"]: [d for d in (t.get("depends_on") or []) if d in ids]
        for t in tasks
    }
    deliverables = _deliverable_ids(tasks)
    if not deliverables:
        return None
    order = {t["id"]: i for i, t in enumerate(tasks) if t.get("id")}
    primary = max(
        deliverables,
        key=lambda d: (len(_reachable(d, fwd)), -order.get(d, 0)),
    )
    by_id = {t["id"]: t for t in tasks if t.get("id")}
    ptask = by_id[primary]
    deps = list(ptask.get("depends_on") or [])
    orphan_set = set(orphans)
    for o in orphans:
        if o != primary and o not in deps and o in by_id:
            deps.append(o)
    ptask["depends_on"] = deps
    return primary


def connect_isolated_nodes(tasks: list[dict]) -> list[str]:
    """§17.668 — wire any ISOLATED node (empty depends_on AND nothing depends on
    it → zero edges) into the graph. ``detect_dead_ends`` MISSES these when the
    generator marks them ``is_deliverable`` (a deliverable trivially "reaches
    itself"), so `auto_link_dead_ends` never fires — the homelab test left
    config/verify steps (Configure Jellyfin, Verify SSH, …) floating with no
    deps, claimable from t=0 and flagged "disconnected from the graph". This is a
    deterministic connectivity guarantee independent of is_deliverable: each
    isolated node is chained onto the nearest preceding step (highest
    execution_order below its own), including previously-wired isolated nodes, so
    config/verify run AFTER the build and in a sensible order. Cycle-safe — an
    isolated node has no path to/from anything, and it only ever gains a
    dependency on a LOWER-order node. Returns the wired node ids."""
    real = [t for t in tasks if t.get("id")]
    ids = {t["id"] for t in real}
    depended_on: set[str] = set()
    has_dep: dict[str, bool] = {}
    for t in real:
        deps = [d for d in (t.get("depends_on") or []) if d in ids]
        has_dep[t["id"]] = bool(deps)
        depended_on.update(deps)
    iso_ids = {t["id"] for t in real
               if not has_dep[t["id"]] and t["id"] not in depended_on}
    if not iso_ids:
        return []
    order = {
        t["id"]: (t["execution_order"] if t.get("execution_order") is not None else i)
        for i, t in enumerate(real)
    }
    by_id = {t["id"]: t for t in real}
    # anchor pool = the connected nodes; grows as we wire isolated ones so they
    # chain instead of all hanging off a single node.
    anchor_pool = [t["id"] for t in real if t["id"] not in iso_ids]
    wired: list[str] = []
    for iid in sorted(iso_ids, key=lambda x: order.get(x, 0)):
        to = order.get(iid, 0)
        preds = [a for a in anchor_pool if a != iid and order.get(a, 0) < to]
        if not preds:  # nothing earlier — fall back to any connected node
            preds = [a for a in anchor_pool if a != iid]
        if not preds:  # degenerate: every node was isolated
            continue
        anchor = max(preds, key=lambda a: order.get(a, 0))
        by_id[iid]["depends_on"] = [anchor]
        anchor_pool.append(iid)
        wired.append(iid)
    return wired


# §17.1092 — split a lumped VALIDATION node into one node per check.
# Live (T37): "Validate entire build — check all services reachable, firewall
# rules correct, VPN works, GPU works, control panel functional" was ONE node.
# When one check failed (Caddy HTTPS blocked on an unmade router forward) the
# whole step stayed open and the engine ground on that one piece — no
# throughline, because the plan never gave it one. The prompt now asks for one
# node per check; this enforces it (prompt rules get ignored, §17.882), the
# same deterministic post-pass shape as connect_isolated_nodes / converge.

_VALIDATION_NAME_RE = re.compile(r"\b(validate|verify|verif|confirm|check|test)\b", re.IGNORECASE)
_VALIDATION_LEAD_RE = re.compile(r"^\s*(?:validate|verify|confirm|check|test|ensure)\b\s*", re.IGNORECASE)
# §17.1568 — a `.` ends the check's text only when a space (or the end) follows it: `/etc/gai.conf`,
# `index.html`, `http://127.0.0.1:3001/api/health`, `10.11.11` are one token. Live, "Confirm … /etc/gai.conf is
# unchanged …" was cut at `gai` and then split on the slashes into "Verify etc" + "Verify gai" (job 977a8a38).
_CHECK_VERB_RE = re.compile(r"\b(?:check|verify|confirm|test|ensure|validate)\b[:\s]+(?P<body>(?:[^.;\n]|\.(?=\S))+)", re.IGNORECASE)
# §17.1568 — a slash or ampersand separates checks only with spaces around it; inside a path, a URL or
# a query string it is part of the token ("Verify: api." + "X answers at." were the halves of one URL check).
_CHECK_SPLIT_RE = re.compile(r"\s*(?:,|;|\s/\s|\band\b|\bplus\b|\s&\s)\s*", re.IGNORECASE)
_CHECK_STOP = frozenset({"all", "the", "each", "every", "is", "are", "works", "working", "correct",
                         "correctly", "functional", "reachable", "present", "valid", "ok", "good",
                         "and", "that", "everything", "entire", "build", "setup", "system"})
# §17.1568 — a clause is a CHECK when it says something about its subject (a predicate), or is long enough
# to. "services reachable" / "VPN works" / "api healthy" are checks; "Name" / "Overview" / "Primary image
# presence" are the ATTRIBUTES of one check ("Verify item metadata completeness: Name, Overview, Primary
# image presence", job 263e920a, which became T7/T7v2/T7v3 "Verify Name"…) and are not split apart.
_CHECK_PREDICATE_RE = re.compile(
    r"\b(?:is|are|was|were|has|have|works?|working|reachable|correct(?:ly)?|active|running|present|answers?|returns?"
    r"|exists?|untouched|unchanged|listed|responds?|resolves?|open|closed|enabled|disabled|set|healthy|connected"
    r"|functional|serves?|shows?|contains?|matches?|pass(?:es)?|starts?|up|down|ok|valid|loaded|mounted|installed"
    r"|configured|accessible|available|first|idle|complete(?:d)?|succeeds?|fails?|restarted|reads?|writes?|boots?"
    r"|pings?|ready|missing|absent|intact|preferred|reaches|answering|listening|bound|points?|equals?)\b", re.IGNORECASE)


def _is_a_check(clause: str) -> bool:
    """§17.1568 — a clause that states something (predicate) or is long enough to be its own check."""
    words = re.findall(r"[A-Za-z][A-Za-z0-9-]+", clause)
    return bool(_CHECK_PREDICATE_RE.search(clause)) or len(words) >= 4


def _check_clauses(text_in: str) -> list[str]:
    """The distinct checks enumerated in a validation node's own words.
    ``"check services reachable, firewall correct, VPN works, GPU works"`` →
    ``["services reachable", "firewall correct", "VPN works", "GPU works"]``.
    Returns [] when it cannot find at least two."""
    # the richest enumeration wins — a leading "Validate entire build" clause
    # has no separators; the real check list ("services reachable, firewall …,
    # VPN …, GPU …") is the body with the most parts.
    bodies = [m.group("body") for m in _CHECK_VERB_RE.finditer(text_in or "")]
    if not bodies:
        return []
    body = max(bodies, key=lambda b: len(_CHECK_SPLIT_RE.split(b)))
    parts = [p.strip(" .-") for p in _CHECK_SPLIT_RE.split(body) if p.strip(" .-")]
    out: list[str] = []
    for p in parts:
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9-]+", p)]
        content = [w for w in words if w.lower() not in _CHECK_STOP]
        if not content:
            # §17.1568 — a part with no content word ("105", "107") is a VALUE in a list: the enumeration
            # belongs to one check ("unchanged on 101, 105, 107 and 108"), and dropping the value while
            # splitting the rest would lose it. One check, not split.
            return []
        # §17.1568 — keep the clause's own text (paths, URLs, numbers intact), whitespace-normalised
        clause = " ".join(p.split())
        if clause.lower() not in {o.lower() for o in out}:
            out.append(clause)
    if len(out) < 2:
        return []
    # §17.1568 — every clause must be a check in its own right; an enumeration of bare attributes
    # ("Name, Overview, Primary image presence") or of bare values ("101, 105, 107 and 108") belongs to
    # ONE check and is not split — a fragment that names no predicate cannot be drafted or judged.
    if not all(_is_a_check(c) for c in out):
        return []
    return out


# §17.2210 — a split check keeps the subject of the step it came from. Live (laptop DB, 694 plan-time nodes over 28
# jobs): 31 pairs of steps in one plan had the SAME title, every one a split fragment that had lost its subject --
# "Verify responses" x3 (from "Verify Palworld endpoint" / "Verify Media endpoints" / …), "Verify api" x5, "Verify
# Radarr" from both "Verify Radarr-Sonarr-Prowlarr wiring" and "Verify download client wiring", "Verify it can reach
# its download client qBittorrent" from both the Radarr and the Sonarr connectivity check, "Verify they exist" /
# "Verify are writable" (5db1b088, after §17.1568). Not overlapping work -- different checks nobody could tell apart.
_CLAUSE_LEAD_RE = re.compile(
    r"^(?:it|its|they|them|their|is|are|was|were|has|have|holds?|returns?|answers?|responds?"
    r"|works?|runs?|serves?|reaches|can|configured|enabled|disabled|writable|readable|reachable|present"
    r"|exists?|correct|valid)\b", re.IGNORECASE)
_SPLIT_NAME_MAX = 72


def _content_words(text_in: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9-]+", text_in or "")
            if w.lower() not in _CHECK_STOP and w.lower() not in ("the", "a", "an", "of", "for", "to", "on", "in")}


def _split_check_name(orig_name: str, clause: str, *, with_subject: bool = False) -> tuple[str, str]:
    """§17.2210 — ``(name, check sentence)`` for one check split out of ``orig_name``. A clause with no subject of
    its own ("responses", "correct JSON", "they exist", "Radarr" out of "… wiring") is stated about the original's
    subject: "Verify Palworld endpoint: responses". A clause that names its own subject keeps its own words, unless
    ``with_subject`` (its name collides with another step's: "the endpoint responds" out of five endpoints)."""
    subject = _VALIDATION_LEAD_RE.sub("", orig_name or "").strip(" :.-—")
    own = _content_words(clause)
    needs_subject = bool(_CLAUSE_LEAD_RE.match(clause.strip())) or len(own) <= 2
    if with_subject and subject and _content_words(subject) and subject.lower() not in clause.lower():
        stated = f"{subject}: {clause}"
    elif subject and _content_words(subject) and needs_subject and not (own & _content_words(subject)):
        stated = f"{subject}: {clause}"
    else:
        stated = clause
    name = "Verify " + stated
    if len(name) > _SPLIT_NAME_MAX:                # §17.1568 — cut at a word, never inside a path or URL
        cut = name[:_SPLIT_NAME_MAX]
        name = cut.rsplit(" ", 1)[0] if " " in cut else cut
    return name, stated


def _validation_shaped(t: dict) -> bool:
    if str(t.get("type", "")).lower() in ("validation", "checkpoint"):
        return True
    name = str(t.get("name") or "")
    # a name that LEADS with a check verb ("Validate entire build") — not one
    # that merely mentions it ("Install and verify Jellyfin", already an action)
    return bool(_VALIDATION_NAME_RE.match(name.strip()))


def split_bundled_validation(tasks: list[dict]) -> list[dict]:
    """§17.1092 — replace a validation node that bundles ≥2 independent checks
    with one validation node per check. Each split depends on the original's
    dependencies; everything that depended on the original now depends on ALL
    splits (so a downstream step still waits for every check). Cycle-safe: the
    splits carry the original's upstream and nothing new points backward.
    Returns the new task list; unchanged when nothing splits."""
    real = [t for t in tasks if t.get("id")]
    ids = {t["id"] for t in real}
    plans: list[tuple[dict, list[str]]] = []
    for t in real:
        if not _validation_shaped(t):
            continue
        clauses = _check_clauses(f"{t.get('name') or ''}. {t.get('notes') or ''}")
        if clauses:
            plans.append((t, clauses[:8]))
    if not plans:
        return tasks
    split_map: dict[str, list[str]] = {}
    new_tasks: list[dict] = []
    consumed: set[str] = set()
    origin: dict[str, tuple[dict, str]] = {}
    for orig, clauses in plans:
        consumed.add(orig["id"])
        deps = [d for d in (orig.get("depends_on") or []) if d in ids]
        made: list[str] = []
        for i, clause in enumerate(clauses):
            nid = orig["id"] if i == 0 else f"{orig['id']}v{i + 1}"
            name, stated = _split_check_name(str(orig.get("name") or ""), clause)     # §17.2210
            new_tasks.append({
                **{k: v for k, v in orig.items() if k not in ("is_deliverable",)},
                "id": nid, "name": name, "type": "validation",
                "depends_on": list(deps), "notes": f"Verify: {stated}. (split from {orig['id']}: {orig.get('name') or ''})",
                "is_deliverable": False,
            })
            made.append(nid)
            origin[nid] = (orig, clause)
        split_map[orig["id"]] = made
        logger.warning("dag_validation_split node=%s -> %d checks: %r", orig["id"], len(made), clauses)
    # §17.2210 — a split check whose name another step of the plan also has is stated about its own step's subject
    taken: dict[str, int] = {}
    for t in [t for t in real if t["id"] not in consumed] + new_tasks:
        taken[str(t.get("name") or "").lower()] = taken.get(str(t.get("name") or "").lower(), 0) + 1
    for t in new_tasks:
        if taken.get(str(t["name"]).lower(), 0) > 1:
            orig, clause = origin[t["id"]]
            t["name"], stated = _split_check_name(str(orig.get("name") or ""), clause, with_subject=True)
            t["notes"] = f"Verify: {stated}. (split from {orig['id']}: {orig.get('name') or ''})"
    # everything else: repoint a depends_on that named a split original to all its parts
    rebuilt: list[dict] = []
    for t in real:
        if t["id"] in consumed:
            continue
        deps = t.get("depends_on") or []
        new_deps: list[str] = []
        for d in deps:
            new_deps.extend(split_map[d]) if d in split_map else new_deps.append(d)
        rebuilt.append({**t, "depends_on": list(dict.fromkeys(new_deps))})
    return rebuilt + new_tasks


# §17.910 — a bare VM that nothing installs an OS on. The live homelab plan
# (job 55f68b7f) contained BOTH shapes side by side:
#
#     T25 Create AI VM  →  T26 Install AI VM OS  →  T28 Install NVIDIA drivers
#     T22 Create PalWorld VM  →  T23 Install PalWorld server
#
# The AI branch got a provisioning step; the PalWorld branch did not, and no
# node anywhere in that plan installed an operating system on VM 106. So T23's
# premise — a booted, reachable Ubuntu — was never established and no step was
# ever going to establish it. The operator spent three days installing an OS
# that WAS NOT IN THE PLAN: every walkthrough was correctly anchored on "Install
# PalWorld server" and therefore useless, every research query asked about
# SteamCMD, and the fix loop had no step to attach the real work to.
#
# This is the §17.668 lesson at plan level: the generator is asked in the prompt
# to produce complete provisioning chains, it does so inconsistently, and a
# deterministic post-pass is the only thing that makes it hold.
#
# CONTAINERS ARE EXCLUDED and that exclusion is load-bearing: `pct create`
# clones a distro template, so an LXC has a userspace the moment it exists.
# Only a `qm`-style VM boots bare and needs an OS installed into it.
_VM_CREATE_RE = re.compile(
    r"\b(?:create|provision|build|spin\s*up|deploy)\b[^.\n]{0,48}?"
    r"\b(?:vm|virtual\s+machine|guest)\b", re.IGNORECASE)
_LXC_RE = re.compile(r"\b(?:lxc|container|ct)\b", re.IGNORECASE)
_OS_INSTALL_RE = re.compile(
    r"\b(?:install|provision|deploy|image|flash)\b[^.\n]{0,48}?"
    r"\b(?:os|operating\s+system|ubuntu|debian|centos|rocky|alma|fedora|"
    r"windows|linux|distro)\b", re.IGNORECASE)
# Anything that runs INSIDE the guest presumes a booted userspace.
_IN_GUEST_RE = re.compile(
    r"\b(?:install|configure|deploy|enable|set\s*up|setup|run|start|harden|"
    r"join|mount|update)\b", re.IGNORECASE)
_LEADING_VERB_RE = re.compile(
    r"^\s*(?:create|provision|build|spin\s*up|deploy)\s+(?:a|an|the)?\s*",
    re.IGNORECASE)


def _label_of(task: dict) -> str:
    return f"{task.get('name') or ''} {task.get('description') or ''}"


def insert_missing_os_install(tasks: list[dict]) -> list[str]:
    """§17.910 — insert an OS-install step between a VM-creating node and any
    dependent that runs commands inside that guest. Returns the new node ids.

    Structural repair in the same family as §17.668's connectivity guarantee:
    deterministic, cycle-safe (the new node depends only on the creator and is
    spliced in front of existing dependents), and a no-op when the generator
    already produced the step.
    """
    real = [t for t in tasks if t.get("id")]
    ids = {t["id"] for t in real}
    by_id = {t["id"]: t for t in real}
    dependents: dict[str, list[str]] = {}
    for t in real:
        for d in (t.get("depends_on") or []):
            if d in ids:
                dependents.setdefault(d, []).append(t["id"])
    added: list[str] = []
    for t in real:
        label = _label_of(t)
        if not _VM_CREATE_RE.search(label) or _LXC_RE.search(label):
            continue
        kids = dependents.get(t["id"], [])
        if not kids:
            continue
        if any(_OS_INSTALL_RE.search(_label_of(by_id[k])) for k in kids):
            continue  # the generator already did it
        in_guest = [
            k for k in kids
            if _IN_GUEST_RE.search(_label_of(by_id[k]))
            and not _OS_INSTALL_RE.search(_label_of(by_id[k]))
        ]
        if not in_guest:
            continue
        new_id = f"{t['id']}_OS"
        n = 2
        while new_id in ids:
            new_id = f"{t['id']}_OS{n}"
            n += 1
        ids.add(new_id)
        subject = _LEADING_VERB_RE.sub("", (t.get("name") or "the VM")).strip()
        node = {
            "id": new_id,
            "name": f"Install OS on {subject}"[:120],
            "type": "action",
            "inputs": [], "outputs": [],
            "depends_on": [t["id"]],
            "tool": t.get("tool") or "LLM",
        }
        if t.get("domain"):
            node["domain"] = t["domain"]
        tasks.append(node)
        by_id[new_id] = node
        for k in in_guest:  # splice: dependents now wait on the OS, not the shell
            by_id[k]["depends_on"] = [
                new_id if d == t["id"] else d for d in (by_id[k]["depends_on"] or [])
            ]
        added.append(new_id)
    return added


# §17.1804 — a fact a machine holds about itself is read off the machine, never asked of the operator.
_ASKS_OPERATOR_RE = re.compile(
    r"\b(?:ask|have|get|collect\s+from|query)\s+(?:the\s+)?(?:operator|user|owner)\b"
    r"|\b(?:operator|user|owner)\s+(?:reports?|provides?|lists?|supplies|tells?|enters?|gives?)\b", re.IGNORECASE)
_MACHINE_FACT_RE = re.compile(
    r"\b(?:model|ram|memory|cpus?|cores?|core\s+count|disks?|disk\s+size|storage|ssd|hdd|specs?|"
    r"specifications|hardware)\b", re.IGNORECASE)
_REACHABLE_RE = re.compile(
    r"\bssh\b[^.\n]{0,60}\bkeys?\b|\bkeys?\b[^.\n]{0,60}\bssh\b|\bpasswordless\b", re.IGNORECASE)
_SETUP_RE = re.compile(
    r"\b(?:install(?:ation)?|walkthrough|operating\s+system|os|lan|network|ssh|boot|usb|bios|partition(?:ing)?|"
    r"connect|wi-?fi|ethernet)\b", re.IGNORECASE)
_MACHINE_NOUN_RE = re.compile(r"\b(laptop|machine|server|node|host|pc|computer|desktop|worker)s?\b", re.IGNORECASE)


def _task_text(t: dict) -> str:
    return " ".join(str(t.get(k) or "") for k in ("name", "description", "notes"))


def read_machine_facts_instead_of_asking(tasks: list[dict]) -> list[str]:
    """§17.1804 — a step that asks the operator for what a machine knows about itself (model, CPU and cores, RAM,
    disks) becomes a read on the machine, once the engine can reach it; the setup that makes it reachable no longer
    waits on those facts, and everything that uses them comes after the read. Returns one line per step changed.

    Live (job f9ca3ee1, a cluster from old laptops): T1 "Ask the operator how many old laptops exist and their
    model, RAM, core count, and disk size"; the capacity estimate, the comparison and the approval stood on it, and
    the OS install walkthrough and the engine's SSH key stood on the approval. The operator: "the owner doesnt know
    the exact models or information and it can be obtained after the engine walks the user through downloading and
    implementing the new os' on the laptops connecting everything then finding out." Deterministic and acyclic:
    the read depends on the reachability step, and no step of the setup chain depends on anything after the read."""
    real = [t for t in tasks if t.get("id")]
    by_id = {t["id"]: t for t in real}
    changed: list[str] = []

    def ancestors(tid: str) -> set[str]:
        seen: set[str] = set()
        stack = list(by_id.get(tid, {}).get("depends_on") or [])
        while stack:
            d = stack.pop()
            if d in by_id and d not in seen:
                seen.add(d)
                stack.extend(by_id[d].get("depends_on") or [])
        return seen

    def descendants(tid: str) -> set[str]:
        return {x for x in by_id if tid in ancestors(x)}

    reach = [t for t in real if _REACHABLE_RE.search(_task_text(t))]
    for t in real:
        text = _task_text(t)
        if not _ASKS_OPERATOR_RE.search(text):
            continue
        if len({m.group(0).lower() for m in _MACHINE_FACT_RE.finditer(text)}) < 2:
            continue
        cands = [r for r in reach if r["id"] != t["id"]]
        if not cands:
            continue
        r = max(cands, key=lambda x: len(ancestors(x["id"])))   # the last step that makes the machines reachable
        # the setup chain: the reachability step and the setup steps it stands on
        chain = {r["id"]}
        stack = [r["id"]]
        while stack:
            for d in by_id[stack.pop()].get("depends_on") or []:
                if d in by_id and d not in chain and d != t["id"] and _SETUP_RE.search(_task_text(by_id[d])):
                    chain.add(d)
                    stack.append(d)
        after = descendants(t["id"]) | {t["id"]}
        for c in chain:
            by_id[c]["depends_on"] = [d for d in by_id[c].get("depends_on") or [] if d in chain or d not in after]
        noun_m = _MACHINE_NOUN_RE.search(text)
        noun = noun_m.group(1).lower() if noun_m else "machine"
        t["name"] = f"Read {noun} hardware"
        t["tool"] = "Shell"
        t["type"] = "action"
        t["notes"] = t["description"] = (                 # `notes` is what is stored as the step's text
            f"On each {noun} the engine can reach (set up in {r['id']}): read its own hardware -- model "
            "(`cat /sys/class/dmi/id/sys_vendor /sys/class/dmi/id/product_name`), CPU and cores (`lscpu`), RAM "
            "(`free -b`), disks (`lsblk -b -d -o NAME,SIZE,ROTA,MODEL`) -- and produce one inventory row per "
            f"{noun}. The operator is never asked for these: the machine holds them. How many {noun}s there are is "
            "the number that were set up.")
        t["depends_on"] = [r["id"]] + [d for d in t.get("depends_on") or [] if d != r["id"] and d not in chain]
        changed.append(f"{t['id']} reads each {noun}'s hardware after {r['id']} instead of asking the operator "
                       f"(setup chain {', '.join(sorted(chain))} no longer waits on it)")
    return changed


def _enforce_deliverable_marking(tasks: list[dict]) -> list[str]:
    """§17.669 — §17.475 says a MID-GRAPH setup step is NEVER the deliverable, but
    the generator over-marks (homelab test: 8/10, incl. 'Download Proxmox ISO',
    'Configure GPU passthrough'). A DAG should mark the node(s) that produce the
    FINAL artifact, not every step. Enforce it deterministically: ``is_deliverable``
    survives only on a TERMINAL node (nothing depends on it) OR a CodeGen node
    (per §17.475 the code IS the deliverable even with downstream validation).
    Mid-graph non-CodeGen marks are cleared. Only removes over-marks — it does not
    add new ones, except the safety fallback to terminal leaves if every mark was
    mid-graph (so we never drop to zero deliverables). Returns the unmarked ids."""
    real = [t for t in tasks if t.get("id")]
    ids = {t["id"] for t in real}
    depended_on: set[str] = set()
    for t in real:
        depended_on |= {d for d in (t.get("depends_on") or []) if d in ids}
    marked = [t for t in real if t.get("is_deliverable")]
    if not marked:
        return []  # zero-marked is handled by the leaf fallback in generate_dag
    def keeps(t: dict) -> bool:
        terminal = t["id"] not in depended_on
        return terminal or str(t.get("tool", "")).lower() == "codegen"
    keep = {t["id"] for t in marked if keeps(t)}
    if not keep:  # every mark was mid-graph non-CodeGen → fall back to leaves
        keep = {t["id"] for t in real if t["id"] not in depended_on}
    unmarked: list[str] = []
    for t in marked:
        if t["id"] not in keep:
            t["is_deliverable"] = False
            unmarked.append(t["id"])
    for t in real:  # only relevant in the leaf-fallback branch
        if t["id"] in keep and not t.get("is_deliverable"):
            t["is_deliverable"] = True
    return unmarked


_DECISION_VERBS = frozenset({
    "decide", "deciding", "decision", "choose", "choosing", "choice",
    "determine", "select", "selecting", "pick", "plan", "planning",
})
_IMPLEMENT_HINTS = frozenset({
    "configure", "config", "setup", "install", "deploy", "create", "apply",
    "provision", "enable", "build", "write", "implement", "mount", "assign",
    "set", "run", "add",
})
_SUBJECT_STOP = frozenset({
    "the", "a", "an", "and", "or", "for", "of", "to", "with", "on", "in",
    "at", "by", "your", "my", "our", "its", "this", "that", "how", "do",
    "does", "into", "from", "final", "step", "node", "task",
})


def _subject_tokens(name: str) -> set[str]:
    """Distinctive subject tokens of a node name (len>=3, minus decision verbs +
    generic stopwords) for decision→implementer matching."""
    toks = re.findall(r"[a-z0-9]+", (name or "").lower())
    return {
        w for w in toks
        if len(w) >= 3 and w not in _SUBJECT_STOP and w not in _DECISION_VERBS
    }


def wire_decisions_to_implementers(tasks: list[dict]) -> list[tuple[str, str]]:
    """§17.671 — a decision node ("Decide/Choose X") should be CONSUMED by the
    step that applies it ("Configure/Install/Deploy X"). The generator often makes
    the decision but never wires it, so it dangles. For each DANGLING decision
    (nothing depends on it), find the best later non-decision step that shares a
    DISTINCTIVE subject token (a token that appears in few node names — so we match
    on 'jellyfin'/'vlan'/'backup', not generic 'configure'/'storage') and make that
    step depend on the decision (additively). Best-effort heuristic: a miss just
    leaves the decision for convergence (§17.670); a wrong match only adds a benign
    ordering edge. Cycle-safe — never wire an implementer the decision already
    (transitively) depends on. Returns [(decision_id, implementer_id)] wired."""
    real = [t for t in tasks if t.get("id")]
    ids = {t["id"] for t in real}
    fwd = {
        t["id"]: [d for d in (t.get("depends_on") or []) if d in ids] for t in real
    }
    order = {
        t["id"]: (t["execution_order"] if t.get("execution_order") is not None else i)
        for i, t in enumerate(real)
    }
    depended_on: set[str] = set()
    for deps in fwd.values():
        depended_on |= set(deps)
    subjects = {t["id"]: _subject_tokens(t.get("name") or "") for t in real}
    freq: dict[str, int] = {}
    for s in subjects.values():
        for w in s:
            freq[w] = freq.get(w, 0) + 1
    distinct_max = max(2, len(real) // 3)   # a token in <=this many names is distinctive
    by_id = {t["id"]: t for t in real}
    wired: list[tuple[str, str]] = []
    for d in real:
        if str(d.get("type", "")).lower() != "decision":
            continue
        did = d["id"]
        if did in depended_on:              # already consumed — leave it
            continue
        dsub = subjects[did]
        dclosure = _reachable(did, fwd)      # what the decision depends on (cycle guard)
        scored = []
        for c in real:
            cid = c["id"]
            if cid == did or str(c.get("type", "")).lower() == "decision":
                continue
            if order.get(cid, 0) <= order.get(did, 0):   # implementer comes after
                continue
            if cid in dclosure:              # decision already depends on it → cycle
                continue
            distinct_shared = [
                w for w in (dsub & subjects[cid]) if freq.get(w, 99) <= distinct_max
            ]
            if not distinct_shared:
                continue
            name = (c.get("name") or "").lower()
            is_impl = bool(subjects[cid] & _IMPLEMENT_HINTS) or any(
                h in name for h in _IMPLEMENT_HINTS
            )
            scored.append(((len(distinct_shared), int(is_impl), -order.get(cid, 0)), cid))
        if not scored:
            continue
        _, best = max(scored, key=lambda x: x[0])
        bt = by_id[best]
        deps = list(bt.get("depends_on") or [])
        if did not in deps:
            deps.append(did)
            bt["depends_on"] = deps
            depended_on.add(did)
            wired.append((did, best))
    return wired


def detect_unimplemented_decisions(tasks: list[dict]) -> list[str]:
    """§17.672 — DECISION nodes with NO step that carries them out. A decision is
    unimplemented when NOTHING depends on it AND no non-decision node shares a
    DISTINCTIVE subject token with it (so §17.671 has no implementer to wire to —
    the generator decided something but never added the step). This is a
    decomposition-completeness gap the deterministic passes cannot fix (they can
    connect an EXISTING node, not invent a missing one), so it is fed to the
    validator retry loop (add the step) and, on survival, surfaced as a warning.
    A decision already consumed by some step is treated as implemented. Returns the
    unimplemented decision ids, in task order."""
    real = [t for t in tasks if t.get("id")]
    ids = {t["id"] for t in real}
    depended_on: set[str] = set()
    for t in real:
        depended_on |= {d for d in (t.get("depends_on") or []) if d in ids}
    subjects = {t["id"]: _subject_tokens(t.get("name") or "") for t in real}
    freq: dict[str, int] = {}
    for s in subjects.values():
        for w in s:
            freq[w] = freq.get(w, 0) + 1
    distinct_max = max(2, len(real) // 3)
    out: list[str] = []
    for d in real:
        if str(d.get("type", "")).lower() != "decision":
            continue
        if d["id"] in depended_on:          # something applies it → implemented
            continue
        dsub = {w for w in subjects[d["id"]] if freq.get(w, 99) <= distinct_max}
        has_impl = any(
            (dsub & subjects[c["id"]])
            for c in real
            if c["id"] != d["id"] and str(c.get("type", "")).lower() != "decision"
        )
        if not has_impl:
            out.append(d["id"])
    return out


def render_unimplemented_decision_corrections(
    tasks: list[dict], unimplemented: list[str], next_attempt: int,
) -> str:
    """§17.672 — correction block: tell the generator to ADD the missing
    implementation step for each decision that has no follow-through."""
    by_id = {t["id"]: t for t in tasks if t.get("id")}
    lines = [
        f"## Unimplemented decisions (attempt {next_attempt})",
        "",
        "These DECISION nodes choose something but the plan has NO later step that "
        "APPLIES the choice — a decision with no follow-through. For EACH, ADD the "
        "missing implementation step (e.g. a 'Decide VLAN scheme' decision needs a "
        "'Configure VLAN bridges' action that depends_on it and carries it out):",
        "",
    ]
    for did in unimplemented:
        nm = (by_id.get(did) or {}).get("name", did)
        lines.append(
            f"- {did} \"{nm}\" — add the action/config step that implements this "
            f"decision, with depends_on including {did}."
        )
    return "\n".join(lines)


def converge_terminal_leaves(tasks: list[dict]) -> tuple[str | None, list[str]]:
    """§17.670 — a well-formed DAG flows to ONE final sink. The generator often
    leaves several terminal leaves (nodes nothing depends on): dangling DECISION
    nodes never consumed by the step that should apply them, plus parallel config
    steps that never join (homelab: T2 VLAN-decision, T4 media-decision, T18
    AdGuard, T22 verify-SSH were all terminal). Pick a single PRIMARY sink and
    make every OTHER terminal feed into it, so the plan converges to one
    deliverable and nothing dangles. Primary = a final-type node
    (output/validation/checkpoint) if present, else the node with the most work
    behind it (largest upstream closure); tie → latest execution_order. Cycle-safe
    by construction: a terminal has NO dependents, so nothing can already reach it,
    and we only make the primary depend on the others. Returns (primary, wired)."""
    real = [t for t in tasks if t.get("id")]
    ids = {t["id"] for t in real}
    depended_on: set[str] = set()
    for t in real:
        depended_on |= {d for d in (t.get("depends_on") or []) if d in ids}
    terminals = [t for t in real if t["id"] not in depended_on]
    if len(terminals) <= 1:
        return None, []
    fwd = {
        t["id"]: [d for d in (t.get("depends_on") or []) if d in ids] for t in real
    }
    order = {
        t["id"]: (t["execution_order"] if t.get("execution_order") is not None else i)
        for i, t in enumerate(real)
    }
    _FINAL = {"output", "validation", "checkpoint"}

    def _score(t: dict):
        return (
            str(t.get("type", "")).lower() in _FINAL,   # prefer a final-type node
            len(_reachable(t["id"], fwd)),               # then the most work behind it
            order.get(t["id"], 0),                       # then the latest step
        )

    primary = max(terminals, key=_score)
    pid = primary["id"]
    deps = list(primary.get("depends_on") or [])
    wired: list[str] = []
    for t in terminals:
        if t["id"] != pid and t["id"] not in deps:
            deps.append(t["id"])
            wired.append(t["id"])
    primary["depends_on"] = deps
    return pid, wired


# §17.645 — terminal reporting verbs. A node whose name says it documents /
# verifies / summarizes / reviews the build is a downstream CONSUMER of the
# build, not a starting step. If the generator leaves it with empty depends_on
# it becomes dependency-ready from t=0, so the assist "next" claim can hand it
# to the operator out of order ("Document the setup" as step 2). detect_dead_ends
# misses it because a depless leaf counts as a deliverable (it is trivially
# "covered"), so this is a separate, narrow backstop.
# §17.2570 — stems take their endings (`summar\w*`): with the trailing \b, "summar", "verif" and "validat" matched
# nothing ("Verify Pi-hole DNS", "Summarize the build" were never seen).
_TERMINAL_REPORT_RE = re.compile(
    r"\b(document\w*|summar\w*|verif\w*|validat\w*|review\w*|write[- ]?up|"
    r"final report)\b",
    re.IGNORECASE,
)


def wire_orphan_terminal_nodes(tasks: list[dict]) -> list[str]:
    """Wire a depless terminal-reporting node into the build leaves it should
    follow. Returns the list of node ids that were rewired (for logging).

    Only touches a node that (a) has empty depends_on, (b) has a
    terminal-reporting name, and (c) is not the graph's only real work — it is
    wired to depend on every current leaf (node nothing depends on) that is not
    itself a depless terminal-reporting node.

    §17.2569 — only a node that is ALSO a leaf (nothing depends on it): a depless ROOT named "Review …" with
    dependents was wired onto the leaves it feeds -- a cycle, after which break_cycles dropped a real planner
    edge. Predecessors that descend from the node are excluded too, and the pass reverts any rewire that would
    leave the graph cyclic rather than hand break_cycles a cycle it made.
    """
    ids = [t["id"] for t in tasks if t.get("id")]
    if len(ids) < 2:
        return []
    id_set = set(ids)
    referenced = {
        d for t in tasks for d in (t.get("depends_on") or []) if d in id_set
    }
    leaves = [i for i in ids if i not in referenced]

    def _is_depless_terminal(t: dict) -> bool:
        return (not (t.get("depends_on") or [])
                and t.get("id") not in referenced                           # §17.2569 — a leaf, not a root
                and bool(_TERMINAL_REPORT_RE.search(t.get("name") or "")))

    def _descendants(start: str) -> set[str]:
        kids: dict[str, list[str]] = {}
        for x in tasks:
            for d in (x.get("depends_on") or []):
                kids.setdefault(d, []).append(x.get("id"))
        seen: set[str] = set()
        stack = list(kids.get(start, []))
        while stack:
            k = stack.pop()
            if k in seen:
                continue
            seen.add(k)
            stack.extend(kids.get(k, []))
        return seen

    depless_terminal = {t["id"] for t in tasks if t.get("id") and _is_depless_terminal(t)}
    if not depless_terminal:
        return []
    rewired: list[str] = []
    for t in tasks:
        if t.get("id") not in depless_terminal:
            continue
        # Predecessors = leaves other than this node and other depless terminal
        # nodes (so two orphan reporting nodes don't wire to each other only).
        below = _descendants(t["id"])
        preds = [l for l in leaves if l != t["id"] and l not in depless_terminal and l not in below]
        if not preds:
            continue
        t["depends_on"] = sorted(preds)
        if _has_cycle(tasks):                                              # §17.2569 — never create one
            t["depends_on"] = []
            logger.warning("orphan_terminal_rewire_reverted node=%s (would create a cycle)", t["id"])
            continue
        rewired.append(t["id"])
    return rewired


def _has_cycle(tasks: list[dict]) -> bool:
    import graphlib
    ids = {t.get("id") for t in tasks if t.get("id")}
    ts = graphlib.TopologicalSorter({t["id"]: [d for d in (t.get("depends_on") or []) if d in ids]
                                     for t in tasks if t.get("id")})
    try:
        ts.prepare()
    except graphlib.CycleError:
        return True
    return False


_NUM_WORDS = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine",
              10: "ten", 11: "eleven", 12: "twelve"}
_NUMBERED_TITLE = re.compile(r"^(?P<stem>.*?\b(?P<noun>[A-Za-z][A-Za-z-]{2,}))\s*#?(?P<n>\d{1,2})$")
#: §17.1742 — the number in the MIDDLE ("Join laptop 1 as worker"), and the planner's own "N" for the rest
#: ("Join laptop N as worker"). Live (job f9ca3ee1, the corrected re-plan): "laptop 1", "laptop 2", "laptop N".
_NUMBERED_ANYWHERE = re.compile(r"^(?P<pre>.*?\b(?P<noun>[A-Za-z][A-Za-z-]{2,}))\s*#?(?P<n>\d{1,2}|N)\b(?P<post>.*)$")


def detect_invented_counts(tasks: list[dict], brief_text: str) -> list[dict]:
    """§17.1729 — copies of one step numbered 1..N ("Install k3s agent laptop1" … "laptop4") when nothing the
    operator gave says there are N of them.

    Live (job f9ca3ee1, 2026-10-21): the laptops are found on the LAN and confirmed by the operator in T3; the
    plan still wrote four install steps and four Ollama steps, one per invented laptop. With three laptops one
    pair cannot run; with five, one laptop is never set up. Returns ``[{noun, count, ids}]`` per group: titles
    equal up to a trailing number, numbered exactly 1..N (so "VM 106"/"VM 110" are not a group), N ≥ 2, and the
    brief never states "N <noun>" (digit or word, up to two words between). Measured over the 18 stored plans
    (790 steps, 20 numbered titles): f9ca3ee1's two groups and nothing else."""
    import collections
    groups: dict[tuple[str, str, str], list[tuple[int, str]]] = collections.defaultdict(list)
    for t in tasks or []:
        m = _NUMBERED_ANYWHERE.match(str(t.get("name") or t.get("title") or "").strip())
        if m:
            n = 99 if m.group("n") == "N" else int(m.group("n"))          # §17.1742 — "N" is the rest of the series
            groups[(m.group("pre").strip().lower(), m.group("noun").lower(), m.group("post").strip().lower())].append(
                (n, str(t.get("id") or t.get("node_key") or "")))
    text = (brief_text or "").lower()
    out: list[dict] = []
    for (_pre, noun, _post), members in groups.items():
        nums = sorted(n for n, _ in members)
        digits = [n for n in nums if n != 99]
        if len(nums) < 2 or digits != list(range(1, len(digits) + 1)) or nums.count(99) > 1:
            continue
        k = len(nums)
        said = rf"\b(?:{k}|{_NUM_WORDS.get(k, k)})\s+(?:[a-z-]+\s+){{0,2}}{re.escape(noun)}"
        if re.search(said, text):
            continue
        out.append({"noun": noun, "count": k, "ids": [i for _, i in sorted(members)]})
    return out


def collapse_invented_counts(tasks: list[dict], brief_text: str) -> list[dict]:
    """§17.1729 — the deterministic last resort when the redrafts still carry numbered copies: each group becomes
    its FIRST node, renamed to work over every confirmed item, depending on everything any copy depended on, and
    everything that depended on any copy now depends on it. Live (job f9ca3ee1, 2026-10-21): three drafts, the
    Ollama copies were merged by the model, the four "Install k3s agent laptop N" copies came back every time.
    Mutates ``tasks`` in place; returns the groups merged."""
    groups = detect_invented_counts(tasks, brief_text)
    for g in groups:
        by_id = {t.get("id"): t for t in tasks}
        keep_id, drop = g["ids"][0], set(g["ids"][1:])
        keep = by_id.get(keep_id)
        if keep is None:
            continue
        noun = g["noun"]
        m = _NUMBERED_ANYWHERE.match(str(keep.get("name") or "").strip())
        prefix = (m.group("pre")[: -len(m.group("noun"))] if m else str(keep.get("name") or "")).rstrip()
        # Names are cut to five words by _normalize_tasks; the full meaning rides in the notes.
        joined = re.search(r"\b(?:on|to|for|into|onto)$", prefix, re.I)
        post = (m.group("post").strip() if m else "")
        if post:                                   # §17.1742 — "Join laptop 1 as worker" → "Join every laptop as worker"
            keep["name"] = " ".join((prefix.split() + ["every", noun] + post.split())[:5])
        else:
            tail = ["every", noun] if joined else [",", "every", noun]
            words = prefix.split()[: 5 - 2]
            keep["name"] = (" ".join(words) + (" " if joined else "") + " ".join(tail)).replace(" ,", ",")
        keep["notes"] = (f"Do this for EVERY {noun} confirmed earlier in the plan, one after another — how many there "
                         f"are is what that step found, not a fixed number (§17.1729 merged {', '.join(g['ids'])}). "
                         f"As drafted for one {noun}: {keep.get('notes') or ''}").strip()
        deps: list[str] = []
        for i in g["ids"]:
            for d in (by_id.get(i) or {}).get("depends_on") or []:
                if d not in g["ids"] and d not in deps:
                    deps.append(d)
        keep["depends_on"] = deps
        if any((by_id.get(i) or {}).get("is_deliverable") for i in g["ids"]):
            keep["is_deliverable"] = True
        tasks[:] = [t for t in tasks if t.get("id") not in drop]
        for t in tasks:
            if t is keep:
                continue
            dl = t.get("depends_on") or []
            if any(d in drop or d == keep_id for d in dl):
                new: list[str] = []
                for d in dl:
                    d2 = keep_id if d in drop else d
                    if d2 not in new:
                        new.append(d2)
                t["depends_on"] = new
    groups += _merge_a_lone_n_into_its_every(tasks)
    return groups


def _repoint(tasks: list[dict], drop: str, keep_id: str) -> None:
    for t in tasks:
        dl = t.get("depends_on") or []
        if drop in dl:
            new: list[str] = []
            for d in dl:
                d2 = keep_id if d == drop else d
                if d2 not in new and d2 != t.get("id"):
                    new.append(d2)
            t["depends_on"] = new


def _merge_a_lone_n_into_its_every(tasks: list[dict]) -> list[dict]:
    """§17.1742 — a lone "… laptop N" step beside an "… every laptop" step with the same opening is the same work:
    merged into the "every" one. Live (job f9ca3ee1): T8 "Guide OS install, every laptop" (merged by §17.1729) and
    T10 "Guide OS install laptop N — repeat walkthrough for each remaining laptop"."""
    merged: list[dict] = []
    for t in list(tasks):
        m = _NUMBERED_ANYWHERE.match(str(t.get("name") or "").strip())
        if not m or m.group("n") != "N":
            continue
        noun = m.group("noun").lower()
        head = re.sub(r"[^a-z0-9 ]", "", m.group("pre")[: -len(m.group("noun"))].lower()).split()[:2]
        every = next((o for o in tasks if o is not t and f"every {noun}" in str(o.get("name") or "").lower()
                      and re.sub(r"[^a-z0-9 ]", "", str(o.get("name") or "").lower()).split()[:2] == head), None)
        if every is None or not head:
            continue
        deps = list(every.get("depends_on") or [])
        for d in t.get("depends_on") or []:
            if d not in deps and d != every.get("id"):
                deps.append(d)
        every["depends_on"] = deps
        tasks[:] = [x for x in tasks if x is not t]
        _repoint(tasks, str(t.get("id")), str(every.get("id")))
        merged.append({"noun": noun, "count": 0, "ids": [str(every.get("id")), str(t.get("id"))]})
    return merged


def render_invented_count_corrections(groups: list[dict], next_attempt: int) -> str:
    lines = [f"## Invented counts (attempt {next_attempt})", ""]
    for g in groups:
        lines.append(f"- {', '.join(g['ids'])}: {g['count']} numbered copies of one step, one per {g['noun']} — but "
                     f"nothing the operator gave says there are {g['count']} {g['noun']}s.")
    lines += ["", "How many there are is only known when an earlier node finds or confirms them. Replace each group "
              "with ONE node that does the work for EVERY confirmed item (name the earlier node that lists them), "
              "and re-point anything that depended on a copy to that one node."]
    return "\n".join(lines)


def render_dead_end_corrections(
    tasks: list[dict], orphans: list[str], next_attempt: int,
) -> str:
    """Correction block fed back to the generator so it re-decomposes a graph
    where every node flows into a deliverable."""
    by_id = {t["id"]: t for t in tasks if t.get("id")}
    lines = [
        f"## Dependency-completeness corrections needed (attempt {next_attempt})",
        "",
        "These nodes produce output that NO deliverable (is_deliverable) node "
        "consumes, even transitively — they are dead-end branches that hang off "
        "the graph and flow into nothing:",
        "",
    ]
    for o in orphans:
        name = (by_id.get(o) or {}).get("name", "?")
        lines.append(f"- {o} ({name})")
    lines.append("")
    lines.append(
        "Re-decompose so EVERY node feeds the final deliverable (directly or "
        "through the chain): either make a deliverable depend on the orphan's "
        "output, fold the orphan's work into a node the deliverable already "
        "uses, or remove it if it is genuinely unnecessary. Do not leave any "
        "node disconnected from the deliverable."
    )
    return "\n".join(lines)


async def _generate_dag_with_validator(
    brief_data: dict,
    route_kwargs: dict,
) -> dict:
    """Run LLM → validator → strict-retry loop, returning the chosen DAG.

    Returns a dict with keys:
        dag_data:        parsed DAG JSON (None on hard failure of attempt 1)
        raw_text:        last LLM raw text (for error surfacing)
        model:           model name returned by the last LLM call
        duration_ms:     summed total_duration_ms across all calls
        warnings:        list of validator-related diagnostic strings
        error:           populated only when attempt 1 fails outright
        attempts:        how many generator calls happened (1..max_attempts)
        validator_calls: how many validator calls happened (0..max_attempts)

    Validator behavior:
        - Runs after each parse, before the next retry.
        - "fail-open": if the validator LLM errors or returns malformed JSON,
          we ship the current DAG (rather than failing the job).
        - Circuit-breaker: if two consecutive validator passes return the
          identical issue set, the regenerator clearly isn't taking the hint —
          break out and ship the current DAG with a warning.
        - On the last allowed attempt with issues still present, ship the
          DAG and surface the remaining issues as a warning.
    """
    warnings: list[str] = []
    total_duration_ms = 0
    last_text = ""
    last_model: str | None = None
    corrections_block: str | None = None
    last_issue_signature: tuple | None = None

    if settings.dag_validator_enabled:
        max_attempts = 1 + settings.dag_validator_max_retries
    else:
        max_attempts = 1

    dag_data: dict | None = None

    # §17.576 — learning flywheel: inject similar high-grounding exemplars as
    # few-shot "proven prior solutions" (opt-in; "" when disabled or none found).
    # Computed once outside the retry loop; fail-soft inside retrieve_exemplars.
    _exemplar_block = ""
    try:
        from app.modules.flywheel import retrieve_exemplars
        _ex_query = ""
        if isinstance(brief_data, dict):
            _ex_query = str(brief_data.get("description") or brief_data.get("title") or "")
        _exemplar_block = await retrieve_exemplars(_ex_query or json.dumps(brief_data)[:500])
    except Exception:
        _exemplar_block = ""

    # §17.772 — advertise registered MCP tools to the planner (best-effort,
    # flag-gated; "" when disabled / no servers / any error).
    _mcp_block = await _build_mcp_catalog_block()

    _max_nodes = max_nodes_for(brief_data)                       # §17.2310 — a small job is planned small
    if _max_nodes != settings.dag_max_nodes:
        logger.info("dag_small_job max_nodes=%d title=%r", _max_nodes, str(brief_data.get("title") or "")[:80])
    for attempt in range(1, max_attempts + 1):
        prompt_body = DAG_PROMPT.format(
            brief=json.dumps(brief_data, indent=2),
            max_nodes=_max_nodes,
        )
        prompt = (corrections_block + "\n\n" + prompt_body) if corrections_block else prompt_body
        if _exemplar_block:
            prompt = _exemplar_block + prompt
        if _mcp_block:
            prompt = _mcp_block + prompt
        if isinstance(brief_data, dict) and brief_data.get("prescribed"):
            from app.modules.engine_setup import PRESCRIBED_BLOCK
            prompt = PRESCRIBED_BLOCK + prompt
        # §17.1727 — a brief that adds AI compute is told the engine can USE it (the Ollama pool).
        from app.modules import ollama_pool as _pool
        if _pool.planner_note_applies(brief_data):
            prompt = _pool.PLANNER_NOTE + prompt

        # §17.463 — retry-on-empty around the generator call (thinking-model
        # empty-content guard). 8192-token headroom + up to 3 re-draws.
        resp, parsed, draw_ms = await _generate_dag_json(prompt, route_kwargs)
        last_text = resp.text or ""
        last_model = resp.model
        total_duration_ms += draw_ms

        if not resp.success:
            if attempt == 1:
                return {
                    "dag_data": None, "raw_text": last_text, "model": last_model,
                    "duration_ms": total_duration_ms, "warnings": warnings,
                    "error": resp.error, "attempts": attempt, "validator_calls": 0,
                }
            warnings.append(f"validator_retry_call_failed_attempt_{attempt}: {resp.error}")
            break

        if parsed is None:
            if attempt == 1:
                return {
                    "dag_data": None, "raw_text": last_text, "model": last_model,
                    "duration_ms": total_duration_ms, "warnings": warnings,
                    "error": "LLM output was not valid JSON",
                    "attempts": attempt, "validator_calls": 0,
                }
            warnings.append(f"validator_retry_parse_failed_attempt_{attempt}")
            break

        dag_data = parsed

        if not settings.dag_validator_enabled:
            return {
                "dag_data": dag_data, "raw_text": last_text, "model": last_model,
                "duration_ms": total_duration_ms, "warnings": warnings,
                "error": None, "attempts": attempt, "validator_calls": 0,
            }

        # Validator pass.
        outcome = await validate_tool_picks(
            dag_data.get("tasks", []),
            model_overrides=route_kwargs.get("overrides"),
            max_tokens=settings.dag_validator_max_tokens,
            empty_redraws=settings.dag_validator_empty_redraws,
        )

        if outcome.error:
            warnings.append(f"validator_failed_open_attempt_{attempt}: {outcome.error}")
            return {
                "dag_data": dag_data, "raw_text": last_text, "model": last_model,
                "duration_ms": total_duration_ms, "warnings": warnings,
                "error": None, "attempts": attempt, "validator_calls": attempt,
            }

        # §17.476 — dependency-completeness check alongside the tool-pick
        # validator. An orphan node (feeds / is fed by no deliverable) is the
        # §17.471-474 defect; flag-and-retry so the model re-decomposes. Any
        # survivor is auto-linked in generate_dag as a deterministic last
        # resort. Same retry budget as the tool-pick validator.
        dead_ends = (
            detect_dead_ends(dag_data.get("tasks", []))
            if settings.dag_dead_end_check_enabled else []
        )
        # §17.672 — decisions with no implementer step (decomposition gap the
        # deterministic passes can't fix — no node to wire to). Retry so the model
        # ADDS the missing step.
        unimplemented = (
            detect_unimplemented_decisions(dag_data.get("tasks", []))
            if settings.dag_decision_impl_check_enabled else []
        )

        # §17.1729 — numbered copies of a step for a count nobody gave. Retry so the model writes ONE node.
        invented = detect_invented_counts(dag_data.get("tasks", []), json.dumps(brief_data))
        # §17.1807 — a brief adding AI compute: the plan uses the engine's Ollama pool, or it is re-asked
        from app.modules import ollama_pool as _pool_g
        pool_gap = _pool_g.plan_misses_pool(dag_data.get("tasks", []), brief_data)

        if not outcome.issues and not dead_ends and not unimplemented and not invented and not pool_gap:
            if attempt > 1:
                warnings.append(f"validator_clean_after_retry_attempt_{attempt}")
            return {
                "dag_data": dag_data, "raw_text": last_text, "model": last_model,
                "duration_ms": total_duration_ms, "warnings": warnings,
                "error": None, "attempts": attempt, "validator_calls": attempt,
            }

        # Something to fix (tool-pick issues and/or dead-ends).
        if attempt == max_attempts:
            if outcome.issues:
                warnings.append(
                    f"validator_retries_exhausted: {len(outcome.issues)} issue(s) "
                    f"remain after {attempt} attempts: " + "; ".join(
                        f"{i.node_id}:{i.current_tool}->{i.proposed_tool}"
                        for i in outcome.issues
                    )
                )
            if dead_ends:
                warnings.append(
                    f"dead_end_retries_exhausted: {len(dead_ends)} orphan node(s) "
                    f"remain after {attempt} attempts: " + ", ".join(dead_ends)
                    + " (auto-link fallback will connect them)"
                )
            if unimplemented:
                warnings.append(
                    f"unimplemented_decisions: {len(unimplemented)} decision(s) with "
                    f"no implementer step after {attempt} attempts: "
                    + ", ".join(unimplemented)
                    + " (decided but never carried out — plan may be incomplete)"
                )
            if pool_gap:
                warnings.append(f"pool_plan_gap: {'; '.join(pool_gap)} after {attempt} attempts")
            if invented:
                warnings.append(
                    "invented_counts: " + "; ".join(
                        f"{', '.join(g['ids'])} ({g['count']} {g['noun']}s, a count nobody gave)" for g in invented)
                    + f" after {attempt} attempts")
            return {
                "dag_data": dag_data, "raw_text": last_text, "model": last_model,
                "duration_ms": total_duration_ms, "warnings": warnings,
                "error": None, "attempts": attempt, "validator_calls": attempt,
            }

        sig = (
            issue_set_signature(outcome.issues),
            tuple(sorted(dead_ends)),
            tuple(sorted(unimplemented)),
            tuple(sorted(i for g in invented for i in g["ids"])),
            tuple(pool_gap),
        )
        if sig == last_issue_signature:
            warnings.append(
                f"validator_circuit_break_attempt_{attempt}: identical issue "
                f"set ({len(outcome.issues)} tool-pick, {len(dead_ends)} "
                f"dead-end) — regenerator not converging"
            )
            return {
                "dag_data": dag_data, "raw_text": last_text, "model": last_model,
                "duration_ms": total_duration_ms, "warnings": warnings,
                "error": None, "attempts": attempt, "validator_calls": attempt,
            }
        last_issue_signature = sig

        correction_parts: list[str] = []
        if outcome.issues:
            warnings.append(
                f"validator_found_{len(outcome.issues)}_issues_attempt_{attempt}: "
                + "; ".join(
                    f"{i.node_id}:{i.current_tool}->{i.proposed_tool}"
                    for i in outcome.issues
                )
            )
            correction_parts.append(
                render_corrections_block(outcome.issues, attempt + 1)
            )
        if dead_ends:
            warnings.append(
                f"dead_end_found_{len(dead_ends)}_attempt_{attempt}: "
                + ", ".join(dead_ends)
            )
            correction_parts.append(
                render_dead_end_corrections(
                    dag_data.get("tasks", []), dead_ends, attempt + 1,
                )
            )
        if unimplemented:
            warnings.append(
                f"unimplemented_decision_found_{len(unimplemented)}_attempt_{attempt}: "
                + ", ".join(unimplemented)
            )
            correction_parts.append(
                render_unimplemented_decision_corrections(
                    dag_data.get("tasks", []), unimplemented, attempt + 1,
                )
            )
        if invented:
            warnings.append(
                f"invented_count_found_{len(invented)}_attempt_{attempt}: "
                + ", ".join("/".join(g["ids"]) for g in invented)
            )
            correction_parts.append(render_invented_count_corrections(invented, attempt + 1))
        if pool_gap:
            warnings.append(f"pool_plan_gap_attempt_{attempt}: " + "; ".join(pool_gap))
            correction_parts.append(_pool_g.render_pool_corrections(pool_gap, attempt + 1))
        corrections_block = "\n\n".join(correction_parts)

    # Reached only when the loop broke mid-flight after attempt 1 (e.g., a
    # retry call/parse failed). dag_data here is the most recent successful parse.
    return {
        "dag_data": dag_data, "raw_text": last_text, "model": last_model,
        "duration_ms": total_duration_ms, "warnings": warnings,
        "error": None, "attempts": attempt, "validator_calls": min(attempt, max_attempts),
    }


# ---------------------------------------------------------------------------
# §17.181 — DAG input hash for re-entry idempotency
# ---------------------------------------------------------------------------

def _compute_dag_input_hash(
    brief: Any,
    model: str | None,
    model_overrides: dict | None,
) -> str:
    """SHA-256 over the inputs that fully determine the generated DAG.

    Used by ``generate_dag`` to tell "idempotent retry of the same /dag call"
    (return 409 — DAG already materialized) from "the brief changed since the
    last generation" (recompute when safe). Stable across processes: the JSON
    serialization uses ``sort_keys=True`` and a single separator pair so a key
    reordering in Postgres' JSONB return doesn't flip the hash.
    """
    payload = {
        "brief": brief if isinstance(brief, (dict, list)) else json.loads(brief)
            if isinstance(brief, str) else brief,
        "model": model,
        "model_overrides": model_overrides or {},
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Core DAG generation
# ---------------------------------------------------------------------------

async def generate_dag(
    job_id: str,
    db: AsyncSession,
    model: str | None = None,
    model_overrides: dict | None = None,
) -> dict:
    """Generate a DAG from a job's refined brief and persist nodes.

    Returns dict with job_id, strategy, task_count, tasks, edges, validation.
    """
    uid = UUID(job_id)

    # §17.3054 — a job a workflow template started already holds its plan: it starts with that plan, no new draw.
    from app.modules.workflow_templates import template_plan_ready
    from_template = await template_plan_ready(db, job_id)
    if from_template is not None:
        return from_template

    # 1. Fetch job + refined brief + existing dag_nodes count under a row lock.
    # FOR UPDATE serializes concurrent /dag calls on the same job_id so the
    # status + node-count checks below are race-free with the INSERT block.
    # Lock is released on commit/rollback at the end of this transaction.
    # §17.181: also fetch dag_input_hash (NULL on pre-§17.181 jobs) so the
    # re-entry guard can tell idempotent retry from a brief-edit drift.
    result = await db.execute(
        text("""
            SELECT j.status, j.refined_brief, j.dag_input_hash, j.research_data,
                   j.input_text,
                   (SELECT COUNT(*) FROM dag_nodes WHERE job_id = j.id) AS node_count,
                   COALESCE(j.metadata->>'prescriptive', '') = 'true' AS prescriptive
            FROM jobs j
            WHERE j.id = :id
            FOR UPDATE OF j
        """),
        {"id": uid},
    )
    row = result.first()
    if not row:
        await db.rollback()
        return {"error": f"Job {job_id} not found"}

    status, brief, stored_hash, research_data, input_text, node_count, prescriptive = row
    # H6: accept 'planning' OR 'running' — execute_all_nodes flips to 'running'
    # before calling generate_dag on auto-gen path.
    if status not in ("planning", "running"):
        await db.rollback()
        return {
            "error": "Job is not in an executable planning/running status",
            "job_id": job_id,
            "current_status": status,
            "http_status": 409,
        }
    if not brief:
        await db.rollback()
        return {"error": "Job has no refined_brief — run idea refinement first"}

    brief_data = brief if isinstance(brief, dict) else json.loads(brief)
    # §17.663 — thread the research-surfaced operator decision (§17.662) into the
    # brief so the DAG builds an explicit `decision` node for it. Merged BEFORE
    # the input hash so a different surfaced decision correctly re-plans.
    # §17.1081b — a prescriptive brief (jobs.metadata.prescriptive) already
    # made its decisions: no research-surfaced decision node, and the planner
    # is told to follow the listed steps. The flag rides in brief_data so the
    # input hash (and the prompt JSON) carry it.
    if prescriptive:
        brief_data = {**brief_data, "prescribed": True}
        logger.info("dag_prescriptive_brief: job=%s (no decision node, steps as listed)", job_id)
    else:
        brief_data = _brief_with_operator_decision(brief_data, research_data)
    # §17.1725 — the operator's answers and the engine's own feasibility reach the planner as their own keys.
    brief_data = _brief_with_engine_findings(brief_data, research_data)
    current_hash = _compute_dag_input_hash(brief_data, model, model_overrides)

    # §17.181: re-entry guard. Three cases when nodes already exist:
    #   (a) stored_hash matches current_hash → idempotent retry, return 409.
    #   (b) stored_hash differs (or is NULL on pre-§17.181 rows) AND some
    #       existing node has already left 'pending' → execution underway,
    #       refuse with an explicit drift message rather than blowing away
    #       in-flight work. NULL hash treated as "unknown" → conservative 409.
    #   (c) stored_hash differs AND all existing nodes are still 'pending' →
    #       log + DELETE the stale nodes and fall through to fresh generation.
    if (node_count or 0) > 0:
        if stored_hash is not None and stored_hash == current_hash:
            logger.warning(
                "idempotency_rejected: job=%s existing_nodes=%d hash_match=1",
                job_id, node_count,
            )
            await db.rollback()
            return {
                "error": "DAG already exists for this job",
                "job_id": job_id,
                "node_count": node_count,
                "http_status": 409,
            }

        non_pending = (await db.execute(
            text("""
                SELECT COUNT(*) FROM dag_nodes
                WHERE job_id = :j AND status <> 'pending'
            """),
            {"j": uid},
        )).scalar_one()
        if stored_hash is None or non_pending > 0:
            logger.warning(
                "idempotency_rejected: job=%s existing_nodes=%d "
                "non_pending=%d stored_hash=%s drift=1",
                job_id, node_count, non_pending,
                "null" if stored_hash is None else "set",
            )
            await db.rollback()
            return {
                "error": (
                    "DAG already exists for this job and cannot be recomputed "
                    "safely (execution has started or hash is unknown)"
                ),
                "job_id": job_id,
                "node_count": node_count,
                "http_status": 409,
            }

        logger.warning(
            "dag_input_drift: job=%s existing_nodes=%d — brief or overrides "
            "changed since last generation; recomputing", job_id, node_count,
        )
        await db.execute(
            text("DELETE FROM dag_nodes WHERE job_id = :j"),
            {"j": uid},
        )

    # 2-3. Call LLM (with W.3 validator-driven retry loop) and parse output.
    route_kwargs = (
        {"model": model} if model
        else {"role": "model_general", "overrides": model_overrides}
    )
    gen_result = await _generate_dag_with_validator(brief_data, route_kwargs)
    validator_warnings = gen_result["warnings"]

    if gen_result["dag_data"] is None:
        # Hard failure on the first attempt — propagate the original error.
        if gen_result["error"] == "LLM output was not valid JSON":
            # §17.293 — surface JSONDecodeError diagnostics (lineno /
            # colno / msg / pos) alongside the truncated raw output.
            # Pre-§17.293 the operator only saw `raw_output[:500]` and
            # had to eyeball the snippet for the syntax error. The
            # diagnose helper re-parses with `json.loads` to recover
            # the same exception parse_json_object swallows, so the
            # field is available without changing the parser API.
            parse_diag = diagnose_json_object_parse(gen_result["raw_text"])
            await _fail_job(db, uid, "Failed to parse DAG JSON from LLM output")
            return {
                "job_id": job_id,
                "status": "failed",
                "error": "LLM output was not valid JSON",
                "raw_output": gen_result["raw_text"][:500],
                "parse_error": parse_diag,  # None if the first parse would have succeeded
            }
        await _fail_job(db, uid, f"LLM DAG generation failed: {gen_result['error']}")
        return {"job_id": job_id, "status": "failed", "error": gen_result["error"]}

    dag_data = gen_result["dag_data"]
    tasks = dag_data.get("tasks", [])
    if len(tasks) < 2:
        await _fail_job(db, uid, "DAG must have at least 2 tasks")
        return {"job_id": job_id, "status": "failed", "error": "Less than 2 tasks generated"}

    # §17.645 — wire depless terminal-reporting nodes (document / verify /
    # summarize the build) into the build leaves they should follow, BEFORE the
    # dead-end pass. Without deps such a node is claimable from t=0, so the
    # assist "next" claim hands it to the operator out of order (live browser
    # test: "Document setup for beginner" surfaced as step 2, before anything
    # was built). detect_dead_ends can't catch it — a depless leaf counts as a
    # deliverable — so this narrow deterministic fix runs first.
    rewired_terminals = wire_orphan_terminal_nodes(tasks)
    if rewired_terminals:
        validator_warnings.append(
            f"terminal_nodes_wired: {', '.join(rewired_terminals)} had no "
            f"dependencies but document/verify the build — wired to the build "
            f"leaves so they run last, not first"
        )
        logger.warning(
            "dag_terminal_nodes_wired: job=%s nodes=%s", job_id, rewired_terminals,
        )

    # §17.476 (Phase 2) — dead-end auto-link, last resort. The validator loop
    # already flagged orphans and retried; any survivor is wired into the
    # primary deliverable's depends_on here so the persisted graph is connected
    # (cycle-safe — an orphan can't transitively depend on the deliverable).
    if settings.dag_dead_end_check_enabled:
        orphans = detect_dead_ends(tasks)
        if orphans:
            primary = auto_link_dead_ends(tasks, orphans)
            if primary:
                validator_warnings.append(
                    f"dead_end_auto_linked: {len(orphans)} orphan node(s) "
                    f"({', '.join(orphans)}) wired into deliverable {primary} "
                    f"after the generator did not connect them"
                )
                logger.warning(
                    "dag_dead_end_auto_linked: job=%s orphans=%s primary=%s",
                    job_id, orphans, primary,
                )

    # §17.1729 — numbered copies the redrafts did not merge are merged here, before nodes are normalized.
    _merged = collapse_invented_counts(tasks, json.dumps(brief_data))
    if _merged:
        validator_warnings.append(
            "invented_counts_merged: " + "; ".join(
                f"{', '.join(g['ids'])} → {g['ids'][0]} (one step for every confirmed {g['noun']})" for g in _merged))
        logger.warning("dag_invented_counts_merged: job=%s groups=%s", job_id, [g["ids"] for g in _merged])

    # 3b-4b. Node-count enforcement + normalize + semantic validation
    # (single try/except so any ValueError from these steps fails the job cleanly)
    _coverage: dict | None = None      # §17.2256 — the coverage critic's record (None when the critic is off)
    try:
        tasks = _enforce_node_count(tasks, max_count=max_nodes_for(brief_data))
        normalized, errors, normalize_warnings = _normalize_tasks(tasks)
        if errors:
            await _fail_job(db, uid, f"Task validation errors: {'; '.join(errors)}")
            return {"job_id": job_id, "status": "failed", "errors": errors}
        # §17.1092 — split a lumped "validate everything" node into one node per
        # check BEFORE edges/connectivity are computed, so the splits are edged
        # and validated like any node. Off-by-flag; default on.
        if settings.dag_split_validation_enabled:
            _before = {t["id"] for t in normalized}
            normalized = split_bundled_validation(normalized)
            _added = [t["id"] for t in normalized if t["id"] not in _before]
            if _added:
                validator_warnings.append(
                    f"validation_split: a bundled validation node was split into "
                    f"one check per node ({len(_added)} added: {', '.join(_added[:6])})"
                )
        # §17.2256 — the model judges whether the plan does what the brief asks. A requirement no step covers gets
        # the step the critic proposes, inserted HERE so the passes below wire and validate it like any planner
        # node (bounded: plan_coverage_critic_max_added, one pass). A critic failure never blocks the plan.
        if settings.plan_coverage_critic_enabled:
            from app.modules import plan_critic
            _verdict = await plan_critic.critique_plan(brief_data, normalized, route_kwargs)
            _gaps = (plan_critic.repair_plan(normalized, _verdict,
                                             max_added=settings.plan_coverage_critic_max_added)
                     if _verdict.ran else [])
            _coverage = plan_critic.coverage_record(_verdict, _gaps)
            for _w in plan_critic.coverage_warnings(_coverage):
                validator_warnings.append(_w)
                logger.warning("dag_coverage: job=%s %s", job_id, _w)
        # §17.668 — connectivity guarantee: wire any isolated node (zero edges)
        # into the graph. Catches the is_deliverable-marked orphans that
        # detect_dead_ends/auto_link_dead_ends miss (see connect_isolated_nodes).
        if settings.dag_dead_end_check_enabled:
            _iso_wired = connect_isolated_nodes(normalized)
            if _iso_wired:
                validator_warnings.append(
                    f"isolated_nodes_connected: {', '.join(_iso_wired)} had no "
                    f"dependencies and nothing depended on them (floating from "
                    f"t=0) — chained onto the preceding step"
                )
                logger.warning(
                    "dag_isolated_nodes_connected: job=%s nodes=%s",
                    job_id, _iso_wired,
                )
        # §17.910 — provisioning completeness: a bare VM whose dependents run
        # in-guest commands needs an OS installed first. Runs BEFORE validate_dag
        # and _build_edges so the inserted node is validated and edged like any
        # other. See insert_missing_os_install for the live plan that motivated it.
        if settings.dag_os_install_gap_check_enabled:
            _os_added = insert_missing_os_install(normalized)
            if _os_added:
                validator_warnings.append(
                    f"os_install_step_inserted: {', '.join(_os_added)} — a VM was "
                    f"created with no step installing an operating system on it, "
                    f"while later steps ran commands inside that guest"
                )
                logger.warning(
                    "dag_os_install_gap_repaired: job=%s nodes=%s", job_id, _os_added,
                )
        # §17.1808 — a plan for added AI compute that still has no step running Ollama on the added machines gets one
        try:
            from app.modules import ollama_pool as _pool_i
            for _c in _pool_i.insert_member_ollama(normalized, brief):
                validator_warnings.append(f"member_ollama_inserted: {_c}")
                logger.warning("dag_member_ollama_inserted: job=%s %s", job_id, _c)
        except Exception as exc:                          # noqa: BLE001 — the plan stands without it; logged loudly
            logger.warning("dag_member_ollama_pass_failed: job=%s err=%r", job_id, exc)
        # §17.1804 — what a machine holds about itself is read off it once reachable, never asked of the operator
        try:
            for _c in read_machine_facts_instead_of_asking(normalized):
                validator_warnings.append(f"machine_facts_read_not_asked: {_c}")
                logger.warning("dag_machine_facts_read_not_asked: job=%s %s", job_id, _c)
        except Exception as exc:                          # noqa: BLE001 — the plan stands without it; logged loudly
            logger.warning("dag_machine_facts_pass_failed: job=%s err=%r", job_id, exc)
        # §17.1766 — a plan for code that extends the engine: each module tested where it is written, no engine
        # module's name taken, one step that wires the parts in. Before validate_dag so an added step is edged.
        try:
            from app.modules import engine_plan, engine_source
            _brief_d = brief if isinstance(brief, dict) else (json.loads(brief) if isinstance(brief, str) and brief else {})
            _brief_d = engine_source.brief_for_the_engine(_brief_d, input_text)       # §17.1813
            if engine_source.targets_the_engine(_brief_d):
                try:
                    async with db.begin_nested():
                        _carried = await engine_source.carried_modules(db, job_id)             # §17.1814
                except Exception as exc:                  # noqa: BLE001 — a plan without a prior job's names
                    logger.warning("dag_carried_modules_failed: job=%s err=%r", job_id, exc)
                    _carried = []
                for _c in engine_plan.complete_engine_plan(normalized, _brief_d, _carried):
                    validator_warnings.append(_c)
                    logger.warning("dag_engine_plan_completed: job=%s %s", job_id, _c)
        except Exception as exc:                          # noqa: BLE001 — the plan stands without it; logged loudly
            logger.error("dag_engine_plan_failed: job=%s err=%r", job_id, exc)
        normalized, dag_warnings = validate_dag(normalized)
    except ValueError as exc:
        await _fail_job(db, uid, str(exc))
        return {"job_id": job_id, "status": "failed", "error": str(exc)}

    # 5. Build edges and validate graph
    edges = _build_edges(normalized)
    graph_errors, warnings = _validate_graph(normalized, edges)
    warnings.extend(dag_warnings)
    warnings.extend(normalize_warnings)  # #26 #25
    warnings.extend(validator_warnings)  # W.3
    # §17.1220 — ENFORCE the decisions, do not merely ask for them. Anything the
    # operator could not answer gets a `decision` node inserted here if the
    # planner did not write one, and every step about that same thing is made to
    # wait on it. A prompt instruction was not enough: §17.686 has asked planners
    # for a configure-step-per-install since long before this operator's media
    # stack was installed and never configured.
    # §17.1498 — `normalized` is still the planner's vocabulary (id/name/type);
    # the backstop speaks the row vocabulary, so the translation lives in ONE
    # place (`decisions_for_tasks`). Nothing is inserted into the live list until
    # the edges and the graph check have accepted the result: the first live
    # brief with an open question no step touched inserted a row-shaped node,
    # raised on the edge build, swallowed it, and handed the half-inserted list
    # to the leaf computation — `KeyError('id')`, job stranded in `planning`.
    try:
        from app.modules.unanswered import combine_decisions, decisions_for_tasks
        _asks = decisions_for_tasks(normalized, brief_data)
        if is_small_job(brief_data):                          # §17.2310 — one sitting, every question kept
            _asks = combine_decisions(_asks)
        if _asks:
            _candidate = [dict(t) for t in normalized]
            _by = {t["id"]: t for t in _candidate}
            for _a in _asks:
                for _w in _a.pop("_waiters", []):
                    _n = _by.get(_w)
                    if _n is not None and _a["id"] not in (_n.get("depends_on") or []):
                        _n["depends_on"] = list(_n.get("depends_on") or []) + [_a["id"]]
            _candidate = list(_asks) + _candidate        # decisions come first
            _edges = _build_edges(_candidate)
            graph_errors, _graph_warnings = _validate_graph(_candidate, _edges)
            normalized, edges = _candidate, _edges
            warnings.extend(w for w in _graph_warnings if w not in warnings)
            logger.warning("plan_decisions_inserted job=%s n=%d keys=%s", job_id, len(_asks),
                           [a["id"] for a in _asks])
            for _a in _asks:
                warnings.append(f"{_a['id']} inserted: the operator could not answer this "
                                f"and steps were being planned around it")
    except Exception as exc:                        # never block a plan on this
        logger.warning("ensure_decisions_failed job=%s err=%r", job_id, exc)

    # §17.1219 — a service this plan installs and never configures is work the
    # operator will discover at the end and have to finish themselves. Recorded
    # as a warning on the plan, named per service, so it is visible rather than
    # inferred from what is missing.
    try:
        from app.modules.plan_coverage import uncovered as _uncovered
        for _g in _uncovered(normalized):                 # §17.2571 — the tasks as they are (id/name)
            warnings.append(
                f"{_g['node_key']} installs {_g['subject']} and no step configures it — "
                f"the operator will have to set it up themselves")
    except Exception as exc:                       # never block a plan on this
        logger.warning("plan_coverage_failed job=%s err=%r", job_id, exc)
    if graph_errors:
        await _fail_job(db, uid, f"Graph validation errors: {'; '.join(graph_errors)}")
        return {"job_id": job_id, "status": "failed", "errors": graph_errors}

    # 6. Infer strategy
    strategy = dag_data.get("strategy", "")
    if strategy not in VALID_STRATEGIES:
        strategy = _infer_strategy(normalized)

    # 7. Persist DAG nodes to database
    # 6b. Compute leaf set (#97): node is a leaf if nothing depends on it.
    referenced = set()
    for t in normalized:
        for dep in t.get("depends_on", []) or []:
            referenced.add(dep)
    leaf_keys = {t["id"] for t in normalized if t["id"] not in referenced}

    # §17.475: deliverable fallback. If the model marked no node as the
    # deliverable (old prompt, omission, or a non-conforming draw), fall back
    # to the topological leaves so compile's primary (explicit) path still
    # fires. When the model DID mark deliverable(s), honor exactly those.
    if not any(t.get("is_deliverable") for t in normalized):
        for t in normalized:
            t["is_deliverable"] = t["id"] in leaf_keys

    # §17.671 — wire dangling DECISION nodes to the step that applies them
    # ("Decide Jellyfin media storage" → "Configure Jellyfin media library"), when
    # such an implementer exists. Runs BEFORE convergence so genuinely-consumed
    # decisions no longer count as loose ends; a decision with no implementer in
    # the plan still falls through to convergence.
    if settings.dag_wire_decisions_enabled:
        _dec_wired = wire_decisions_to_implementers(normalized)
        if _dec_wired:
            _pairs = ", ".join(f"{d}->{c}" for d, c in _dec_wired)
            validator_warnings.append(
                f"decisions_wired_to_implementers: {_pairs} — decision nodes "
                f"connected to the steps that apply them"
            )
            logger.warning(
                "dag_decisions_wired: job=%s pairs=%s", job_id, _dec_wired,
            )

    # §17.670 — converge multiple terminal leaves into a single final sink so the
    # plan flows to one deliverable (dangling decisions/config steps get joined).
    # Runs after connectivity (§17.668) and BEFORE deliverable marking, so the
    # single sink is what gets marked.
    if settings.dag_converge_terminals_enabled:
        _primary, _converged = converge_terminal_leaves(normalized)
        if _converged:
            validator_warnings.append(
                f"terminals_converged: {', '.join(_converged)} were loose ends — "
                f"wired into the final sink {_primary} so the plan converges"
            )
            logger.warning(
                "dag_terminals_converged: job=%s primary=%s wired=%s",
                job_id, _primary, _converged,
            )

    # §17.669 — clear MID-GRAPH deliverable over-marks (§17.475: a setup step is
    # never the deliverable). Runs after the graph is fully connected (§17.668)
    # and converged (§17.670), so "terminal" is computed on the final edges.
    _demarked = _enforce_deliverable_marking(normalized)
    if _demarked:
        validator_warnings.append(
            f"deliverable_overmark_cleared: {', '.join(_demarked)} were marked "
            f"is_deliverable but are mid-graph setup steps — cleared (§17.475)"
        )
        logger.warning(
            "dag_deliverable_overmark_cleared: job=%s nodes=%s", job_id, _demarked,
        )

    # §17.2209 — the planner's own `outputs` for a step are what finishing it produces: kept on the node
    # (`planned_outputs`, always) and, with the flag on, stated in a step whose notes give no "Done when" of their
    # own, so the walkthrough, the executor and the verifier judge the step against the planner's bar. Before the
    # provenance pass below, so a value the outputs state is marked like any other.
    if settings.dag_outputs_done_when_enabled:
        _bars = outputs_as_done_when(normalized)
        if _bars:
            warnings.append(f"outputs_as_done_when: {len(_bars)} step(s) state the planner's outputs as their "
                            f"done-when ({', '.join(_bars[:10])})")

    # §17.1038 — plan-level value provenance: every address / port / version /
    # URL a task states is traced to the brief, the operator's request and the
    # research record. A value none of them mentions is kept but marked ASSUMED
    # in the task's notes (the node's prompt template, so every downstream
    # prompt and the operator see it) and carried as `assumed_values`. Runs
    # LAST so it sees the final task text, and BEFORE persistence so the mark
    # is what gets stored.
    from app.modules.plan_evidence import mark_assumed_values, plan_corpus
    _assumed = mark_assumed_values(
        normalized, plan_corpus(brief_data, input_text, research_data), job_id=job_id,
    )
    if _assumed:
        warnings.append(
            "plan_values_assumed: "
            + "; ".join(
                f"{m['id']} " + ", ".join(f"{u['value']} ({u['kind']})" for u in m["values"][:4])
                for m in _assumed[:10])
            + " — stated by the plan but by nothing the operator gave; marked "
              "in the task notes for confirmation"
        )

    try:
        for i, task in enumerate(normalized):
            await db.execute(
                text("""
                    INSERT INTO dag_nodes
                        (job_id, node_key, title, node_type, status,
                         depends_on, assigned_model, prompt_template,
                         execution_order, tool, domain, is_output_node,
                         is_deliverable, tool_config, planned_outputs)
                    VALUES
                        (:job_id, :node_key, :title, :node_type, 'pending',
                         :depends_on, :assigned_model, :prompt_template,
                         :execution_order, :tool, :domain, :is_output_node,
                         :is_deliverable, CAST(:tool_config AS jsonb),
                         CAST(:planned_outputs AS jsonb))
                """),
                {
                    "job_id": uid,
                    "node_key": task["id"],
                    "title": task["name"],
                    "node_type": _map_node_type(task["type"]),
                    "depends_on": task.get("depends_on", []),
                    "assigned_model": task.get("assigned_model"),
                    "prompt_template": task.get("notes"),
                    "execution_order": i,
                    "tool": task.get("tool", "LLM"),
                    "domain": task.get("domain"),
                    "is_output_node": task["id"] in leaf_keys,
                    "is_deliverable": bool(task.get("is_deliverable", False)),
                    # §17.772 — an MCP node carries {server, tool, args}; the
                    # generator emits it as task["tool_config"] when it selects
                    # the MCP tool. Non-MCP nodes leave it NULL.
                    "tool_config": json.dumps(task["tool_config"])
                    if task.get("tool_config") is not None else None,
                    # §17.2209 — the planner's outputs, kept (they were normalized and then dropped here)
                    "planned_outputs": json.dumps(_outs) if (_outs := planned_outputs_of(task)) else None,
                },
            )

        # 8. Transition job to executing and persist the input hash so a
        # re-entry with the same inputs is recognized as idempotent
        # (§17.181). The hash is stored *after* successful node persist so a
        # mid-flight failure doesn't leave a hash pointing at no DAG.
        # §17.1107 (ledger S-3) — guarded: a cancel during DAG generation is
        # no longer resurrected to 'executing' by this success write.
        # §17.2256 — the coverage critic's record (what it judged, what it added, every gap left open, or why it
        # did not run) is kept on the job, where the plan view reads it, and an open gap is named in the status
        # reason (a job_events row) — never only in a response nobody stored.
        _reason = "dag_generated"
        if _coverage is not None:
            from app.modules import plan_critic as _pc
            await db.execute(
                text("UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:m AS jsonb) "
                     "WHERE id = :id"),
                {"id": uid, "m": json.dumps({"plan_coverage": _coverage})},
            )
            _reason += _pc.status_note(_coverage)
        else:   # a re-plan with the critic off must not keep showing the earlier plan's record
            await db.execute(
                text("UPDATE jobs SET metadata = metadata - 'plan_coverage' "
                     "WHERE id = :id AND metadata -> 'plan_coverage' IS NOT NULL"),
                {"id": uid},
            )
        await transition(
            db, uid, to="executing", set_columns={"dag_input_hash": current_hash},
            reason=_reason,
        )
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.exception("dag_insert_failed: job=%s", job_id)
        await _fail_job(db, uid, f"DAG persistence failed: {exc}")
        return {"job_id": job_id, "status": "failed", "error": f"DAG persistence failed: {exc}"}
    logger.info("dag_generated: job=%s node_count=%d", job_id, len(normalized))

    # 9. Generate Mermaid diagram
    mermaid = _render_mermaid(normalized, edges)

    return {
        "job_id": job_id,
        "status": "executing",
        "strategy": strategy,
        "task_count": len(normalized),
        "tasks": normalized,
        "edges": edges,
        "warnings": warnings,
        "mermaid_dag": mermaid,
        "model_used": gen_result["model"],
        "duration_ms": gen_result["duration_ms"],
        "validator_attempts": gen_result["attempts"],
        "validator_calls": gen_result["validator_calls"],
        "plan_coverage": _coverage,     # §17.2256 — None when the critic is off
    }


# ---------------------------------------------------------------------------
# Node count enforcement
# ---------------------------------------------------------------------------

_DONE_WHEN_RE = re.compile(r"\bdone when\b", re.IGNORECASE)


def planned_outputs_of(task: dict) -> list[str]:
    """§17.2209 — the planner's ``outputs`` for a step: the non-empty strings, whitespace-normalised, at most 8."""
    raw = task.get("outputs")
    if not isinstance(raw, list):
        return []
    return [" ".join(str(o).split())[:300] for o in raw if isinstance(o, str) and o.strip()][:8]


def outputs_as_done_when(tasks: list[dict]) -> list[str]:
    """§17.2209 — state each step's planned outputs as its "Done when", in its notes, when the notes give none of
    their own. Mutates ``tasks``; returns the ids changed. A step whose notes already say "Done when" keeps its own
    bar (406 of 1,293 live nodes do); a step with no outputs (the engine's own inserted steps) is left alone."""
    changed: list[str] = []
    for t in tasks:
        outs = planned_outputs_of(t)
        notes = str(t.get("notes") or "")
        if not outs or _DONE_WHEN_RE.search(notes):
            continue
        bar = "; ".join(o.rstrip(".") for o in outs)
        t["notes"] = (notes.rstrip() + "\n\n" if notes.strip() else "") + f"Done when: {bar}."
        changed.append(str(t.get("id")))
    return changed


# §17.2310 — a brief that targets machines is planned one step per machine on purpose (the run pauses,
# frames and verifies per guest), so "low complexity" alone is not small: live, "Disable IPv6 on seven
# LXC containers" (24 steps, completed) and "Fix IPv6 egress on six LXC containers" (23) were both `low`.
# Not "container", "node" or "instance" alone: measured on the live `low` briefs, the four Docker-script
# briefs all say "container" in Docker's sense (the volumes' containers) and were wrongly kept big.
_TARGETS_MACHINES = re.compile(
    r"\b(?:lxcs?|ct\s*\d{2,5}|vms?|virtual machines?|guests?|proxmox|pve|hosts?|servers?"
    r"|cluster|pct|qm|ssh)\b", re.I)


def is_small_job(brief: object) -> bool:
    """§17.2310 — the refined brief rates the job `complexity: low`, targets no machine, and is not prescribed."""
    if not settings.dag_small_job_enabled or not isinstance(brief, dict) or brief.get("prescribed"):
        return False
    if str(brief.get("complexity") or "").strip().lower() != "low":
        return False
    words = " ".join([str(brief.get("title") or ""), str(brief.get("description") or ""),
                      " ".join(str(g) for g in (brief.get("goals") or []))])
    return not _TARGETS_MACHINES.search(words)


def max_nodes_for(brief: object) -> int:
    """§17.2310 — the step budget the planner is given and held to for this brief."""
    return settings.dag_small_max_nodes if is_small_job(brief) else settings.dag_max_nodes


def _enforce_node_count(
    tasks: list[dict], min_count: int = 3, max_count: int = 10
) -> list[dict]:
    """Enforce node count bounds. Truncates excess nodes and cleans dangling refs."""
    if len(tasks) < min_count:
        # #23: undercount is a hard failure now. generate_dag catches ValueError
        # at the validate_dag boundary and rolls the job to failed via _fail_job.
        raise ValueError(
            f"dag_undercount: got {len(tasks)} tasks, required minimum {min_count}"
        )

    if len(tasks) > max_count:
        # §17.615 (audit #14) — topology-aware truncation. The terminal
        # synthesis/output node is a SINK (nothing depends on it) and is
        # typically the highest-numbered, so the old tail-drop silently deleted
        # the deliverable — and the persist-time fallback then re-marked a
        # mutilated leaf as deliverable, so the user's requested artifact was
        # never produced with NO error. Preserve sink (terminal/deliverable)
        # nodes and drop from the middle (higher-numbered non-sinks) instead.
        def _num(t: dict) -> int:
            return int(re.sub(r"\D", "", t.get("id", "0")) or "0")

        depended_upon = {d for t in tasks for d in t.get("depends_on", [])}
        sinks = [t for t in tasks if t["id"] not in depended_upon]
        non_sinks = sorted((t for t in tasks if t["id"] in depended_upon), key=_num)

        if len(sinks) >= max_count:
            # Pathological: more terminal nodes than the cap — can't keep them
            # all. Keep the lowest-numbered sinks; the deliverable is still among
            # the preserved terminals.
            logger.warning(
                "dag_truncate_sink_overflow: sinks=%d exceeds max_count=%d",
                len(sinks), max_count,
            )
            kept = sorted(sinks, key=_num)[:max_count]
        else:
            slots = max_count - len(sinks)
            kept = sorted(non_sinks[:slots] + sinks, key=_num)

        kept_keys = {t["id"] for t in kept}
        dropped_keys = {t["id"] for t in tasks} - kept_keys

        # Rewrite depends_on to remove references to dropped nodes
        for task in kept:
            task["depends_on"] = [
                d for d in task.get("depends_on", []) if d in kept_keys
            ]

        logger.warning(
            "dag_truncated: original_count=%d kept_count=%d dropped_keys=%s sinks_preserved=%d",
            len(tasks), len(kept), sorted(dropped_keys), len(sinks),
        )
        return kept

    return tasks


# ---------------------------------------------------------------------------
# Task normalization (from WA tool logic)
# ---------------------------------------------------------------------------

def _normalize_tasks(tasks: list[dict]) -> tuple[list[dict], list[str], list[str]]:
    """Normalize and validate task list. Returns (tasks, errors, warnings).

    #26: warnings list surfaces silent coercions (unknown type/tool defaulting)
    and #25 Milvus-without-domain to the caller instead of log-only.
    """
    errors: list[str] = []
    warnings: list[str] = []
    normalized: list[dict] = []
    seen_ids: set[str] = set()

    for i, raw in enumerate(tasks):
        if not isinstance(raw, dict):
            errors.append(f"Task {i}: must be an object")
            continue

        task_id = str(raw.get("id", "")).strip()
        name = str(raw.get("name", "")).strip()
        task_type = str(raw.get("type", "")).strip()

        if not task_id:
            errors.append(f"Task {i}: missing 'id'")
            continue
        if not name:
            errors.append(f"Task {i}: missing 'name'")
            continue  # #99
        # §17.507 — the 5-word cap (#104) is a stylistic guideline given to the
        # LLM, not a data constraint (the `title` column is unbounded). A
        # non-deterministic model occasionally returns a 6-7 word name; failing
        # the ENTIRE DAG build over one aesthetic miss (and marking the job
        # `failed`) is wrong. Coerce-with-warning instead — truncate to 5 words
        # — consistent with the unknown-type/tool coercions below. Full detail
        # still lives in the node's `notes`/description.
        name_words = name.split()
        if len(name_words) > 5:  # #104
            truncated = " ".join(name_words[:5])
            msg = (
                f"Task {task_id or i}: name >5 words, truncated "
                f"{name!r} -> {truncated!r}"
            )
            logger.warning(msg)
            warnings.append(msg)
            name = truncated
        if task_type not in VALID_TASK_TYPES:
            msg = f"Task {task_id}: unknown type '{task_type}', coercing to 'action'"  # #26
            logger.warning(msg)
            warnings.append(msg)
            task_type = "action"
        if task_id in seen_ids:
            errors.append(f"Task {i}: duplicate id '{task_id}'")
            continue

        seen_ids.add(task_id)

        depends_on = raw.get("depends_on", [])
        if not isinstance(depends_on, list):
            depends_on = []

        task = {
            "id": task_id,
            "name": name,
            "type": task_type,
            "inputs": raw.get("inputs", []) if isinstance(raw.get("inputs"), list) else [],
            "outputs": raw.get("outputs", []) if isinstance(raw.get("outputs"), list) else [],
            "depends_on": [str(d).strip() for d in depends_on if str(d).strip()],
            "tool": str(raw.get("tool", "LLM")).strip(),
        }
        # Preserve domain for Milvus nodes (validated against VALID_DOMAINS)
        # #108: compute once, reuse for gate + validity check
        raw_domain = raw.get("domain")
        domain_val = str(raw_domain).strip().lower() if raw_domain else ""
        if domain_val and domain_val not in ("none", "null"):
            if domain_val in VALID_DOMAINS:
                task["domain"] = domain_val
            else:
                logger.warning(
                    "invalid_domain_defaulted: node_key=%s original_domain=%s",
                    task_id, raw_domain,
                )
        if task["tool"] not in VALID_TOOLS:
            msg = f"Task {task_id}: unknown tool '{task['tool']}', coercing to 'LLM'"  # #26
            logger.warning(msg)
            warnings.append(msg)
            task["tool"] = "LLM"
        # §17.772 — carry an MCP node's tool_config ({server, tool, args})
        # through the dict rebuild. Only meaningful for the MCP tool; dropped
        # otherwise so non-MCP rows stay NULL.
        if task["tool"].lower() == "mcp":
            cfg = raw.get("tool_config")
            if isinstance(cfg, dict):
                task["tool_config"] = cfg
        raw_model = str(raw.get("assigned_model", "")).strip()
        if raw_model and raw_model.lower() not in ("none", "null", ""):
            # §17.1950 — a model the PLANNER names is its own guess, not the operator's choice (that is a node edit):
            # dropped, so the step runs on its role's model. Live (2026-10-15 → 11-05): the planner, itself
            # deepseek-v4-pro, wrote its own tag on 68 CodeGen steps of four jobs -- every one bypassed `model_coder`
            # (§17.427's rule) and drew on the account's costliest model: 43M of DeepSeek's 67M prompt tokens in 35
            # days were CodeGen, the weekly usage limit reached after a few days of work
            logger.info("planner_model_pin_dropped: node_key=%s tool=%s model=%s", task_id, task["tool"], raw_model)
        # §17.427 — do NOT auto-assign a model to CodeGen nodes. Leaving
        # assigned_model unset lets execution_agent route them through the
        # `model_coder` role (config.py:196 → execution_agent.py:799). The old
        # hardcode here (since the Apr-2 initial commit) set "qwen2.5-coder:7b",
        # which made `_assigned` truthy and silently bypassed the model_coder
        # role — pinning ALL generated code to the local specialized coder that
        # §17.346's A/B test explicitly rejected (21× slower on this CPU AND it
        # ignored the no-markdown-fences instruction the cloud model honored).
        if raw.get("notes"):
            task["notes"] = str(raw["notes"]).strip()

        # §17.475: model-asserted deliverable marker. Truthy-coerce; default
        # False. A persist-time leaf fallback (in generate_dag) fills this when
        # the model marks no node, so old prompts / omissions still compile.
        task["is_deliverable"] = bool(raw.get("is_deliverable", False))

        # #25: Milvus nodes require a domain; warn if missing or dropped as invalid
        if task.get("tool") == "Milvus" and not task.get("domain"):
            msg = f"Task {task_id}: Milvus tool requires 'domain' field; none set"
            logger.warning(msg)
            warnings.append(msg)

        normalized.append(task)

    return normalized, errors, warnings


# ---------------------------------------------------------------------------
# DAG semantic validation (standalone, unit-testable)
# ---------------------------------------------------------------------------

def _acyclic_residual(nodes: list[dict]) -> list[str]:
    """Kahn's topological sort; returns the node_keys still in a cycle (empty ⇒
    the graph is acyclic). Ignores deps pointing outside the node set."""
    ids = {n["id"] for n in nodes}
    in_degree: dict[str, int] = {n["id"]: 0 for n in nodes}
    adjacency: dict[str, list[str]] = {n["id"]: [] for n in nodes}
    for node in nodes:
        for dep in node.get("depends_on", []) or []:
            if dep in ids and dep != node["id"]:
                adjacency[dep].append(node["id"])
                in_degree[node["id"]] += 1
    queue: deque[str] = deque(k for k, v in in_degree.items() if v == 0)
    seen = 0
    while queue:
        cur = queue.popleft()
        seen += 1
        for nb in adjacency[cur]:
            in_degree[nb] -= 1
            if in_degree[nb] == 0:
                queue.append(nb)
    return [k for k, v in in_degree.items() if v > 0]


def break_cycles(nodes: list[dict]) -> list[tuple[str, str]]:
    """§17.696 — deterministically break dependency cycles so a cyclic LLM DAG is
    REPAIRED, not failed. A cyclic draw used to raise → the whole component job
    failed with 0 nodes (e.g. the "VLAN Segmentation & AdGuard Home DNS"
    component). This mirrors the §17.668-670 well-formedness passes: remove the
    minimal set of back-edges found by a DFS (a standard feedback-arc heuristic)
    so the result is GUARANTEED acyclic. Deterministic — nodes and neighbours are
    visited in sorted key order, so the same cyclic draw always heals the same
    way. Returns the removed ``(node_key, dropped_dep)`` edges for logging;
    mutates each node's ``depends_on`` in place."""
    ids = {n["id"] for n in nodes}
    # adjacency: dep -> [dependents]  (edge dep→node means node depends_on dep)
    adj: dict[str, list[str]] = {n["id"]: [] for n in nodes}
    for node in nodes:
        for dep in node.get("depends_on", []) or []:
            if dep in ids and dep != node["id"]:
                adj[dep].append(node["id"])
    for k in adj:
        adj[k].sort()
    color: dict[str, int] = {k: 0 for k in adj}  # 0=white 1=gray(on-stack) 2=black
    removed: list[tuple[str, str]] = []

    def dfs(root: str) -> None:
        # Iterative DFS with an explicit stack (avoids recursion limits on large
        # graphs). A back-edge to a GRAY node is a cycle edge → mark for removal.
        stack: list[tuple[str, int]] = [(root, 0)]
        color[root] = 1
        while stack:
            u, i = stack[-1]
            if i < len(adj[u]):
                stack[-1] = (u, i + 1)
                w = adj[u][i]           # edge u→w  (w depends_on u)
                if color[w] == 1:
                    removed.append((w, u))   # drop w's dependency on u
                elif color[w] == 0:
                    color[w] = 1
                    stack.append((w, 0))
            else:
                color[u] = 2
                stack.pop()

    for k in sorted(adj):
        if color[k] == 0:
            dfs(k)
    if removed:
        remset = set(removed)
        for node in nodes:
            node["depends_on"] = [
                d for d in (node.get("depends_on") or [])
                if (node["id"], d) not in remset
            ]
    return removed


def validate_dag(nodes: list[dict]) -> tuple[list[dict], list[str]]:
    """Validate and clean a parsed DAG node list.

    Performs:
      - Dependency reference validation (strips invalid refs)
      - Self-reference removal
      - Tool validation (defaults invalid tools to 'LLM')
      - Cycle detection via topological sort; §17.696 — cycles are BROKEN
        (back-edges removed) and only raise if somehow still cyclic.

    Returns (cleaned_nodes, warnings).
    """
    warnings: list[str] = []
    valid_keys = {n["id"] for n in nodes}

    for node in nodes:
        nk = node["id"]

        # ── Tool validation ──
        if node.get("tool") not in VALID_TOOLS:
            original = node.get("tool")
            node["tool"] = "LLM"
            msg = f"invalid_tool_defaulted: node_key={nk} original_tool={original} defaulted_to=LLM"
            logger.warning(msg)
            warnings.append(msg)

        # ── Self-reference removal ──
        if nk in node.get("depends_on", []):
            node["depends_on"] = [d for d in node["depends_on"] if d != nk]
            msg = f"self_reference_removed: node_key={nk}"
            logger.warning(msg)
            warnings.append(msg)

        # ── Invalid dependency removal ──
        cleaned_deps: list[str] = []
        for dep in node.get("depends_on", []):
            if dep in valid_keys:
                cleaned_deps.append(dep)
            else:
                msg = (
                    f"invalid_dependency: node_key={nk} "
                    f"invalid_ref={dep} valid_keys={sorted(valid_keys)}"
                )
                logger.warning(msg)
                warnings.append(msg)
        node["depends_on"] = cleaned_deps

    # ── Cycle detection (Kahn's topological sort) ──
    in_degree: dict[str, int] = {n["id"]: 0 for n in nodes}
    adjacency: dict[str, list[str]] = {n["id"]: [] for n in nodes}
    for node in nodes:
        for dep in node["depends_on"]:
            adjacency[dep].append(node["id"])
            in_degree[node["id"]] += 1

    queue: deque[str] = deque(k for k, v in in_degree.items() if v == 0)
    sorted_count = 0
    while queue:
        cur = queue.popleft()
        sorted_count += 1
        for neighbor in adjacency[cur]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    if sorted_count != len(nodes):
        cycle_nodes = [k for k, v in in_degree.items() if v > 0]
        # §17.696 — REPAIR, don't fail. Deterministically remove the back-edges
        # that form the cycle(s), then re-check. Previously this raised and the
        # whole component job failed with 0 nodes.
        if settings.dag_break_cycles_enabled:
            removed = break_cycles(nodes)
            residual = _acyclic_residual(nodes)
            if removed and not residual:
                pairs = ", ".join(f"{n}⊘{d}" for n, d in removed)
                msg = (f"dag_cycle_broken: removed back-edge(s) {pairs} "
                       f"(cycle involved {cycle_nodes})")
                logger.warning(msg)
                warnings.append(msg)
                return nodes, warnings
            logger.error(
                "dag_cycle_unbroken: involved=%s removed=%s residual=%s",
                cycle_nodes, removed, residual,
            )
        msg = f"dag_cycle_detected: involved_keys={cycle_nodes}"
        logger.error(msg)
        raise ValueError(msg)

    return nodes, warnings


# ---------------------------------------------------------------------------
# Graph validation (cycle detection via Kahn's algorithm)
# ---------------------------------------------------------------------------

def _build_edges(tasks: list[dict]) -> list[dict]:
    """Build edge list from task dependencies."""
    edges = []
    for task in tasks:
        for dep in task.get("depends_on", []):
            edges.append({"from": dep, "to": task["id"]})
    return edges


def _validate_graph(tasks: list[dict], edges: list[dict]) -> tuple[list[str], list[str]]:
    """Validate DAG structure (roots, leaves, connectivity). Returns (errors, warnings)."""
    errors: list[str] = []
    warnings: list[str] = []
    ids = [t["id"] for t in tasks]
    id_set = set(ids)


    # Check for roots and leaves
    sources = {e["from"] for e in edges}
    targets = {e["to"] for e in edges}
    roots = id_set - targets
    # #27: removed dead `leaves = id_set - sources`

    if not roots and len(ids) > 1:
        errors.append("No root node found (every task has a dependency)")

    # Check for disconnected nodes
    connected = sources | targets
    for tid in ids:
        if tid not in connected and len(ids) > 1:
            warnings.append(f"Task '{tid}' is disconnected from the graph")

    return errors, warnings


# ---------------------------------------------------------------------------
# Strategy inference (from WA tool logic)
# ---------------------------------------------------------------------------

def _infer_strategy(tasks: list[dict]) -> str:
    """Infer decomposition strategy from task structure."""
    task_map = {t["id"]: t for t in tasks}

    if any(t.get("type") == "decision" for t in tasks):
        return "conditional"

    parent_counts: dict[str, int] = {}
    has_join = False
    for task in tasks:
        deps = task.get("depends_on", [])
        if len(deps) > 1:
            has_join = True
        for dep in deps:
            parent_counts[dep] = parent_counts.get(dep, 0) + 1

    has_branch = any(c > 1 for c in parent_counts.values())

    if has_branch and has_join:
        return "hybrid"
    if has_branch:
        return "parallel"
    return "sequential"


# ---------------------------------------------------------------------------
# Mermaid rendering
# ---------------------------------------------------------------------------

def _render_mermaid(tasks: list[dict], edges: list[dict]) -> str:
    """Generate Mermaid flowchart from tasks and edges.

    #102: render even 1-2 task DAGs; Mermaid handles single nodes fine.
    Empty task list still returns empty string to avoid malformed output.
    """
    if not tasks:
        return ""

    lines = ["flowchart TD"]
    names = {t["id"]: t["name"] for t in tasks}
    for edge in edges:
        src, tgt = edge["from"], edge["to"]
        src_label = _safe_label(names.get(src, src))
        tgt_label = _safe_label(names.get(tgt, tgt))
        lines.append(f"  {src}[{src_label}] --> {tgt}[{tgt_label}]")
    return "\n".join(lines)


def _safe_label(value: str) -> str:
    # #28: escape all Mermaid-breaking chars, not just square brackets
    replacements = [
        ("[", "("), ("]", ")"),
        ("{", "("), ("}", ")"),
        ("|", "/"), ('"', "'"),
        ("#", "No."),
    ]
    for old, new in replacements:
        value = value.replace(old, new)
    return value


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _brief_with_operator_decision(brief_data: dict, research_data) -> dict:
    """§17.663 — merge the research-surfaced operator decision (§17.662's
    ``research_data['options']``) into the brief as ``operator_decision``, so
    generate_dag's prompt directs an explicit ``decision`` node.

    No-op (returns ``brief_data`` unchanged) when: it isn't a dict, it already
    carries an ``operator_decision``, ``research_data`` is missing/malformed, or
    the options payload has no non-empty ``options`` list. Never raises."""
    if not isinstance(brief_data, dict) or "operator_decision" in brief_data:
        return brief_data
    try:
        rd = research_data if isinstance(research_data, dict) else (
            json.loads(research_data) if research_data else None
        )
    except (ValueError, TypeError):
        return brief_data
    options = (rd or {}).get("options") if isinstance(rd, dict) else None
    if isinstance(options, dict) and options.get("options"):
        return {**brief_data, "operator_decision": options}
    return brief_data


def _brief_with_engine_findings(brief_data: dict, research_data) -> dict:
    """§17.1725 — what the planner was never shown: the operator's answers, paired with their questions, and
    the engine's own Phase-1 feasibility (summary + risks).

    Live (job f9ca3ee1, 2026-10-21): the operator answered "VM 110 and the laptops should work together as one
    pool" and the plan tainted VM 110 so AI work ran on the laptops only; Phase 1's feasibility said "must use
    k3s, not full k8s" and the plan installed kubeadm. The answers rode in the prompt only as `user_feedback`, a
    raw string beside the ambiguities it answered; the feasibility lived in `research_data` and never reached
    the prompt at all. Adds ``operator_answers`` (answered pairs only — a non-answer stays an open question,
    §17.1218) and ``engine_feasibility``. Never raises; a key already present is kept."""
    if not isinstance(brief_data, dict):
        return brief_data
    out = dict(brief_data)
    if "operator_answers" not in out:
        try:
            from app.modules.unanswered import answers
            pairs = [{"question": p["question"], "answer": p["answer"]} for p in answers(out) if p["answered"]]
        except Exception:
            pairs = []
        if pairs:
            out["operator_answers"] = pairs
    if "engine_feasibility" not in out:
        try:
            rd = research_data if isinstance(research_data, dict) else (
                json.loads(research_data) if research_data else None)
        except (ValueError, TypeError):
            rd = None
        feas = (rd or {}).get("feasibility") if isinstance(rd, dict) else None
        if isinstance(feas, dict):
            kept = {k: feas[k] for k in ("summary", "risks") if feas.get(k)}
            if kept:
                out["engine_feasibility"] = kept
    return out


def _map_node_type(task_type: str) -> str:
    """Map WA task types to dag_nodes.node_type enum."""
    mapping = {
        "research": "task",
        "decision": "decision",
        "action": "task",
        "validation": "checkpoint",
        "output": "task",
    }
    return mapping.get(task_type, "task")


# ---------------------------------------------------------------------------
# Sprint W.5 — Subgraph prompt-template regeneration
# ---------------------------------------------------------------------------

REGEN_SYSTEM = """You are updating short execution hints for downstream tasks after an upstream task changed.

You will be given:
  - the project goal
  - the changed root node + its NEW output (what the human just submitted)
  - a list of downstream nodes that depend on the root, each with current
    title, depends_on, and current execution hint (prompt_template)

For each downstream node, decide if its hint still aligns with the new
root output. Rewrite hints that no longer fit; leave aligned hints alone.

Rules:
  - Hints are short — one sentence, max 20 words.
  - Do NOT invent new tasks or change the title field; only rewrite the hint.
  - If a hint is fine as-is, return it unchanged in the output (or omit).
  - Only return updates for node_keys that appeared in the input.

OUTPUT FORMAT (strict JSON, no markdown fences):
{
  "updates": [
    {"node_key": "T2", "new_template": "Implement Rust parser using nom"},
    {"node_key": "T3", "new_template": "Write README documenting the Rust API"}
  ]
}

Return ONLY the JSON object."""


REGEN_PROMPT = """PROJECT GOAL:
{goal}

CHANGED ROOT NODE:
- node_key: {root_key}
- title: {root_title}
- new_output:
{root_output}

DOWNSTREAM NODES (depend transitively on the root):
{subgraph_yaml}

Rewrite hints that no longer align. Return ONLY the JSON."""


async def regenerate_subgraph(
    *,
    job_id: str,
    root_node_key: str,
    root_evidence: str,
    affected_keys: list[str],
    db: AsyncSession,
    model_overrides: dict | None = None,
) -> dict:
    """Rewrite ``prompt_template`` for nodes whose upstream just changed.

    Called by ``assist_replan.apply_selective_replan`` (or any future caller
    that wants a fresh hint for an affected subgraph). Fail-open: if the LLM
    call errors, returns malformed JSON, or the schema is wrong, returns
    {"regenerated": 0, "errors": [...]} and persists no template changes.

    Args:
        job_id: parent job UUID.
        root_node_key: the node whose output triggered the replan
            (its new ``output_text`` is in ``root_evidence``).
        root_evidence: the human-supplied output that diverged.
        affected_keys: the BFS-computed list of nodes that depend on
            ``root_node_key``. Empty list short-circuits.
        db: an open AsyncSession.
        model_overrides: optional per-call model-router overrides.

    Returns:
        dict with keys ``regenerated`` (int — count of UPDATE statements
        committed) and ``errors`` (list of strings — diagnostics).
    """
    if not affected_keys:
        return {"regenerated": 0, "errors": []}

    if not settings.assist_replan_regen_enabled:
        return {"regenerated": 0, "errors": ["regen_disabled"]}

    rows = (await db.execute(
        text("""
            SELECT j.refined_brief, n.node_key, n.title, n.prompt_template,
                   n.depends_on
              FROM dag_nodes n
              JOIN jobs j ON j.id = n.job_id
             WHERE n.job_id = :jid
               AND n.node_key = ANY(:keys)
        """),
        {"jid": job_id, "keys": affected_keys},
    )).mappings().all()

    if not rows:
        return {"regenerated": 0, "errors": ["subgraph_not_found"]}

    brief = rows[0]["refined_brief"] or {}
    if isinstance(brief, str):
        try:
            brief = json.loads(brief)
        except (ValueError, TypeError):
            brief = {}
    goal = (brief.get("description") or "").strip() if isinstance(brief, dict) else ""
    if not goal and isinstance(brief, dict):
        goals = brief.get("goals") or []
        if isinstance(goals, list) and goals:
            goal = str(goals[0])

    # Fetch root title for context.
    root_row = (await db.execute(
        text("SELECT title FROM dag_nodes WHERE job_id = :jid AND node_key = :nk"),
        {"jid": job_id, "nk": root_node_key},
    )).mappings().first()
    root_title = (root_row or {}).get("title") or "(unknown)"

    subgraph_lines = []
    for r in rows:
        deps = r.get("depends_on") or []
        deps_str = ", ".join(deps) if isinstance(deps, list) else str(deps)
        subgraph_lines.append(
            f"- node_key: {r['node_key']}\n"
            f"  title: {r['title']}\n"
            f"  depends_on: [{deps_str}]\n"
            f"  current_hint: {r.get('prompt_template') or '(none)'}"
        )
    subgraph_yaml = "\n".join(subgraph_lines)

    prompt = REGEN_PROMPT.format(
        goal=goal or "(unspecified)",
        root_key=root_node_key,
        root_title=root_title,
        root_output=(root_evidence or "")[:4000],
        subgraph_yaml=subgraph_yaml,
    )

    route_kwargs = {"role": "model_general"}
    if model_overrides:
        route_kwargs["overrides"] = model_overrides

    try:
        resp = await model_router.generate(
            prompt,
            system=REGEN_SYSTEM,
            temperature=0.2,
            max_tokens=settings.assist_replan_regen_max_tokens,
            # §17.684 — same as DAG generation (§17.683): model_general is a
            # reasoning model whose discarded thinking shares the num_predict
            # budget; on a large subgraph it starves this structured regen
            # output. Disable thinking so the whole budget goes to the answer.
            think=False,
            whole=True,   # §17.1986
            **route_kwargs,
        )
    except Exception as exc:
        logger.warning("regen_subgraph_call_failed: job=%s error=%s", job_id, exc)
        return {"regenerated": 0, "errors": [f"call_failed: {exc}"]}

    if not resp.success:
        logger.warning(
            "regen_subgraph_response_unsuccessful: job=%s error=%s",
            job_id, resp.error,
        )
        return {"regenerated": 0, "errors": [f"response_unsuccessful: {resp.error}"]}

    parsed = parse_json_object(resp.text)
    if not isinstance(parsed, dict):
        logger.warning("regen_subgraph_parse_failed: raw=%r", (resp.text or "")[:200])
        return {"regenerated": 0, "errors": ["json_parse_failed"]}

    raw_updates = parsed.get("updates")
    if not isinstance(raw_updates, list):
        logger.warning("regen_subgraph_schema_mismatch: parsed=%r", parsed)
        return {"regenerated": 0, "errors": ["schema_mismatch"]}

    affected_set = set(affected_keys)
    before_tpl = {r["node_key"]: r.get("prompt_template") for r in rows}
    regenerated = 0
    skipped: list[str] = []
    held: list[str] = []
    from app.modules.node_editor import _audit
    for raw in raw_updates:
        if not isinstance(raw, dict):
            continue
        nk = str(raw.get("node_key", "")).strip()
        new_template = str(raw.get("new_template", "")).strip()
        if not nk or not new_template:
            continue
        if nk not in affected_set:
            skipped.append(nk)
            continue
        # §17.2572 — a step a live executor holds (running) or the operator settled (skipped) is not rewritten under
        # them, and every rewrite leaves its pre-image in dag_node_edits (it was the one prompt edit with no ledger).
        moved = (await db.execute(
            text("""
                UPDATE dag_nodes
                   SET prompt_template = :tpl, updated_at = NOW()
                 WHERE job_id = :jid AND node_key = :nk
                   AND status NOT IN ('running', 'skipped')
                RETURNING node_key
            """),
            {"tpl": new_template, "jid": job_id, "nk": nk},
        )).first()
        if not moved:
            held.append(nk)
            continue
        await _audit(db, job_id, nk, "regen", {"prompt_template": before_tpl.get(nk)},
                     {"prompt_template": new_template, "root": root_node_key}, "assist_replan")
        regenerated += 1

    if regenerated:
        await db.commit()

    errors: list[str] = []
    if skipped:
        errors.append(f"ignored_unaffected_nodes: {','.join(sorted(set(skipped)))}")
    if held:
        errors.append(f"left_running_or_skipped: {','.join(sorted(set(held)))}")
    logger.info(
        "regen_subgraph_complete: job=%s root=%s affected=%d regenerated=%d skipped=%d",
        job_id, root_node_key, len(affected_keys), regenerated, len(skipped),
    )
    return {"regenerated": regenerated, "errors": errors}



