"""§17.2268–2270 — how the assist ask path queries the local knowledge base.

§17.2267a measured the ask path on the 120 real (question, hint) pairs of the
one laptop assist session (read-only replay of production ``query_rag``):

- §17.2268 — EVERY hint (120/120) led with "SAX1V1K ES2251 node internal
  modules loader main nodes": `hardware_identifiers` took six words of a
  pasted Node.js stack trace as hardware model numbers, because the letter/
  digit lookaheads of `_MODEL_TOKEN_RE` scanned to the next SPACE, so a bare
  word borrowed the digits at the end of ``node:internal/modules/cjs/loader:1210``.
- §17.2269 — 74% of the asks are pasted terminal output, and the whole paste
  was the embedding, BM25 AND CrossEncoder query.
- §17.2270 — the 420-char hint was part of the RERANK query too.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from app.modules import assist_research_lib as lib
from app.modules import rag_pipeline as rp
from app.modules.assist_agent import _kb_hint_from
from app.modules.assist_evidence import derive_need, is_pasted_output, symptom_lines
from app.modules.assist_render import hardware_for_text, hardware_identifiers

# ── real fixtures (the live session's note ledger and asks; LAN addresses changed) ──

ROUTER_NOTE = ("Decision (established in conversation, 2026-08-29): abandon the VLAN segmentation "
               "approach — the Spectrum SAX1V1K router cannot trunk tagged VLANs, and the ES2251 "
               "modem has no usable LAN port for an inline switch.")
SWITCH_NOTE = ("Operator has decided the HP E2500 switch is NOT to be placed between the modem and "
               "router; it may be used later as a plain access switch behind the router, or omitted entirely.")
# The operator pasted this into a note verbatim (the listing names a file `server`,
# so the note passes the hardware-noun test).
TRACE_NOTE = """root@pve:~# pct exec 111 -- bash -c 'cd /opt/control-panel-backend && timeout 5 node index.js'
node:internal/modules/cjs/loader:1210
  throw err;
  ^

Error: Cannot find module '/opt/control-panel-backend/index.js'
    at Module._resolveFilename (node:internal/modules/cjs/loader:1207:15)
    at Module._load (node:internal/modules/cjs/loader:1038:27)
    at Function.executeUserEntryPoint [as runMain] (node:internal/modules/run_main:164:12)
    at node:internal/main/run_main_module:28:49 {
  code: 'MODULE_NOT_FOUND',
  requireStack: []
}

Node.js v20.20.2
root@pve:~# pct exec 111 -- ls -la /opt/control-panel-backend
total 60
drwxr-xr-x  3 root root  4096 Sep  6 15:21 .
drwxr-xr-x  5 root root  4096 Sep  6 15:20 ..
drwxr-xr-x 80 root root  4096 Sep  6 15:20 node_modules
-rw-r--r--  1 root root 37554 Sep  6 15:20 package-lock.json
-rw-r--r--  1 root root   330 Sep  6 15:20 package.json
-rw-r--r--  1 root root  1669 Sep  6 17:45 server
root@pve:~# qm config 100
Configuration file 'nodes/pve/qemu-server/100.conf' does not exist
root@pve:~#"""
LIVE_NOTES = [{"text": t} for t in (ROUTER_NOTE, SWITCH_NOTE, TRACE_NOTE,
                                    "Operator has updated the palworld.service unit in VM 106 to include "
                                    "'Restart=on-failure' and 'RestartSec=30'.")]

# A real T37 ask (pasted output) and that step's recap OPEN/GOAL terms.
PASTE_ASK = """root@pve:~# pct exec 120 -- curl -vk https://localhost 2>&1 | tail -5
* TLSv1.3 (OUT), TLS handshake, Client hello (1):
* TLSv1.3 (IN), TLS alert, internal error (592):
* OpenSSL/3.0.15: error:0A000438:SSL routines::tlsv1 alert internal error
* Closing connection 0
curl: (35) OpenSSL/3.0.15: error:0A000438:SSL routines::tlsv1 alert internal error
root@pve:~# pct exec 120 -- systemctl is-active caddy
active
root@pve:~#"""
T37_GOAL = ("HTTPS inside CT 120 still fails: `curl -k https://localhost` returns `tlsv1 alert internal "
            "error` — TLS handshake broken even after config rewrite No validation yet of services, firewall, "
            "VPN, GPU, or control panel Validate the entire build end-to-end")
RUNNER_ASK = """[local-runner] ran the walkthrough's read-only look-up through your local runner (pve-runner) — these commands ran ON THE TARGET MACHINE itself, in the runner's own shell there, not in a sandbox:
$ qm config 110 | grep ide2
boot: order=scsi0;ide2
ide2: none,media=cdrom
$ pvesm list local --content iso
Volid                                          Format  Type            Size VMID
local:iso/ubuntu-22.04.3-live-server-amd64.iso iso     iso       2133391360"""
PROSE_ASK = "on the ubuntu installer download, should i do ubuntu server or ubuntu server (minimized)?"
HINT = ("SAX1V1K ES2251 E2500 Verify the service is actually running and the game server is reachable "
        "Configure PalWorld service Build out a comprehensive home network and home lab on an existing "
        "Supermicro dual-Xeon server JELLYFIN_IP PROWLARR_IP RADARR_IP SONARR_IP CADDY_IP CONTROL_PANEL_IP "
        "PALWORLD_IP AI_VM_IP GPU_VM_IP TAILSCALE_IP DUCKDNS_DOMAIN PROXMOX_HOST_IP ROUTER_IP")


# ── §17.2268 hardware_identifiers ─────────────────────────────────────────────

def test_stack_trace_words_are_not_hardware_ids():
    """Pre-fix this returned ['SAX1V1K', 'ES2251', 'node', 'internal', 'modules',
    'loader', 'main', 'nodes'] on the live ledger."""
    ids = hardware_identifiers(LIVE_NOTES)
    assert not {"node", "internal", "modules", "loader", "main", "nodes", "RestartSec"} & set(ids), ids
    assert ids[:2] == ["SAX1V1K", "ES2251"]


def test_real_model_numbers_are_kept():
    assert hardware_identifiers(LIVE_NOTES) == ["SAX1V1K", "ES2251", "E2500"]
    assert hardware_identifiers([{"text": "The Tesla P40 GPU sits in slot 2."}]) == ["P40"]
    assert hardware_identifiers([{"text": "The X9DRD-7LN4F motherboard has 2 NICs."}]) == ["X9DRD-7LN4F"]
    assert hardware_identifiers([{"text": "The NVMe drive nvme0n1 is a Samsung MZ-V8P1T0."}]) \
        == ["nvme0n1", "MZ-V8P1T0"]


def test_code_and_format_identifiers_are_not_hardware():
    note = [{"text": "The router has ipv6 enabled on eth0 and vmbr0; sha256 a3f9c2e1b4d7f0e9 checked."}]
    assert hardware_identifiers(note) == []


def test_hardware_for_text_shares_the_rule():
    """The deterministic query side reads the same notes: a trace word must not
    ride into a query about the trace."""
    got = hardware_for_text("node loader error: Cannot find module server", LIVE_NOTES)
    assert not {"node", "loader", "internal", "modules", "main", "nodes"} & set(got), got


def test_the_live_kb_hint_no_longer_leads_with_trace_words():
    hint = _kb_hint_from({"title": "Home lab"}, {}, LIVE_NOTES,
                         step_recap="GOAL: Configure PalWorld service\nOPEN:\n- Verify the service is running")
    assert hint.startswith("SAX1V1K ES2251 E2500 Verify the service"), hint[:80]
    assert "loader" not in hint


# ── §17.2269 pasted output ────────────────────────────────────────────────────

@pytest.mark.parametrize("text,paste", [
    (PASTE_ASK, True), (RUNNER_ASK, True), (TRACE_NOTE, True),
    (PROSE_ASK, False), ("192.168.50.127/24 i believe is the ip", False),
    ("i was able to do the port forwarding for the proxmox. however the container doesn't appear to be "
     "able to reserve ip addrress which is needed to  do port forwardingg.", False),
])
def test_paste_detection_is_the_derive_need_rule(text, paste):
    assert is_pasted_output(text) is paste


def test_symptom_lines_are_bounded_and_distinct():
    got = symptom_lines(PASTE_ASK)
    assert 1 <= len(got) <= 3
    assert all(len(x) <= 160 for x in got)
    assert any("tlsv1 alert internal error" in x for x in got)
    assert not any(x.startswith("root@pve") for x in got)


def test_a_paste_is_searched_and_reranked_by_its_focus_not_its_text():
    search, rerank = lib.kb_retrieval_queries(PASTE_ASK, extra=HINT, goal=T37_GOAL)
    assert rerank is not None
    assert PASTE_ASK not in search and PASTE_ASK not in rerank
    lines = rerank.split("\n")
    assert lines[0].startswith("HTTPS inside CT 120 still fails") and len(lines[0]) <= 150
    assert any("tlsv1 alert internal error" in ln for ln in lines[1:]), "a printed failure line"
    assert "pct exec 120 -- systemctl is-active caddy" not in lines, "commands are the fallback only (measured)"
    assert not any(ln.startswith(("root@pve", "* Closing")) or "Client hello" in ln or ln == "active"
                   for ln in lines), "no non-failure output"
    assert HINT in search and HINT not in rerank, "the hint biases the search only"
    assert len(lines) <= 1 + 3 and len(rerank) <= 150 + 3 * 161


def test_a_paste_with_no_goal_and_no_failure_is_its_commands():
    search, rerank = lib.kb_retrieval_queries(RUNNER_ASK, extra=None, goal=None)
    assert search == "qm config 110 | grep ide2\npvesm list local --content iso"
    assert rerank is None


def test_the_copy_buttons_sentinel_echo_is_not_a_command():
    paste = ('root@pve:~# qm status 106\nroot@pve:~# echo "== S:ADD65/cb80c422 =="\nstatus: stopped\n'
             '== S:ADD65/cb80c422 ==\n$ echo "== S:ADD65/cb80c422 =="')
    search, _ = lib.kb_retrieval_queries(paste, extra=None, goal=None)
    assert search == "qm status 106"


def test_a_paste_with_a_goal_and_no_failure_is_the_goal():
    """The commands join only when there is neither: measured, adding them beside
    the goal kept more distractors than on-subject rows (§17.2271)."""
    search, rerank = lib.kb_retrieval_queries(RUNNER_ASK, extra=HINT, goal="Attach the ISO to VM 110's ide2 CD-ROM")
    assert search == f"Attach the ISO to VM 110's ide2 CD-ROM\n{HINT}"
    assert rerank == "Attach the ISO to VM 110's ide2 CD-ROM"


def test_an_open_none_recap_is_not_a_goal_term():
    from app.modules.assist_agent import _recap_goal_terms
    from app.modules.assist_evidence import recap_open_lines
    recap = "GOAL: Control-panel backend must listen on port 3001.\n\nOPEN: none.\n\nNEXT: verify"
    assert _recap_goal_terms(recap) == "Control-panel backend must listen on port 3001."
    assert recap_open_lines(recap) == ["Control-panel backend must listen on port 3001."]


def test_derive_need_keeps_its_classification():
    """`derive_need` now reads the shared `_is_paste` rule; same answers."""
    assert derive_need(PROSE_ASK).kind == "question"
    assert derive_need(PASTE_ASK).kind == "error"


# ── §17.2270 rerank on the question ───────────────────────────────────────────

def test_prose_reranks_on_the_question_plus_150_chars_of_goal():
    search, rerank = lib.kb_retrieval_queries(PROSE_ASK, extra=HINT, goal=T37_GOAL)
    assert search == f"{PROSE_ASK}\n{HINT}", "the search query is unchanged"
    head, goal = rerank.split("\n", 1)
    assert head == PROSE_ASK
    assert 0 < len(goal) <= 150 and T37_GOAL.startswith(goal)


def test_no_goal_reranks_on_the_question_alone():
    assert lib.kb_retrieval_queries(PROSE_ASK, extra=HINT, goal=None) == (f"{PROSE_ASK}\n{HINT}", PROSE_ASK)
    assert lib.kb_retrieval_queries(PROSE_ASK, extra=None, goal=None) == (PROSE_ASK, None)


def test_both_switches_off_is_the_old_query(monkeypatch):
    monkeypatch.setattr(settings, "assist_kb_paste_focus", False)
    monkeypatch.setattr(settings, "assist_kb_rerank_on_question", False)
    for q in (PASTE_ASK, PROSE_ASK):
        assert lib.kb_retrieval_queries(q, extra=HINT, goal=T37_GOAL) == (f"{q}\n{HINT}", None)


async def test_confirm_query_hands_the_rerank_query_to_milvus_search():
    from app.modules import execution_agent as ea
    ms = AsyncMock(return_value="")
    with patch.object(ea, "_milvus_search", ms), patch.object(ea, "_searxng_search", AsyncMock(return_value="")):
        await lib._confirm_query(PASTE_ASK, node_key="T37", domain=None, kb_query_extra=HINT, kb_goal=T37_GOAL)
    search, rerank = lib.kb_retrieval_queries(PASTE_ASK, extra=HINT, goal=T37_GOAL)
    assert ms.await_args.args[0] == search
    assert ms.await_args.kwargs["rerank_query"] == rerank


async def test_milvus_search_passes_rerank_query_and_defaults_to_none():
    from app.modules import execution_agent as ea
    qr = AsyncMock(return_value={"results": [], "metadata": {}})
    with patch.object(ea, "query_rag", qr):
        await ea._milvus_search("q\nhint", rerank_query="q")
        assert qr.await_args.kwargs["rerank_query"] == "q"
        await ea._milvus_search("q")
        assert qr.await_args.kwargs["rerank_query"] is None


async def test_query_rag_searches_with_query_and_reranks_with_rerank_query():
    seen: dict = {}

    async def fake_embed(q, **kw):
        seen["embed"] = q
        return [0.0] * 4

    async def fake_vec(coll, emb, k, **kw):
        return [rp.RagResult(content="c", title="t", tags="", source_url="", entry_id="E1", domain="eng",
                             vector_score=0.9, keyword_score=0.0, version=1, supersedes_id="",
                             confidence_score=0.0, source_type="")], []

    async def fake_kw(coll, q, k, **kw):
        seen["keyword"] = q
        return [], []

    async def fake_rerank(query, results, top_k, *, max_candidates=None, doc_truncate=None):
        seen["rerank"] = query
        return [rp.replace(r, rerank_score=0.9, final_score=0.9) for r in results], \
            {"backend": "CROSS_ENCODER", "skipped_rerank": False, "warnings": []}

    cache = AsyncMock()
    cache.get.return_value = None
    with patch.object(rp, "_get_client", lambda: object()), patch.object(rp, "_embed_query", fake_embed), \
         patch.object(rp, "_vector_search", fake_vec), patch.object(rp, "_keyword_search", fake_kw), \
         patch.object(rp, "_rerank", fake_rerank), patch.object(rp, "_lookup_superseded", AsyncMock(return_value=set())), \
         patch.object(rp, "get_rag_result_cache", lambda: cache), \
         patch.object(rp, "get_provenance_batch", AsyncMock(return_value={})):
        await rp.query_rag("question\nlong hint", rerank_query="question")
        assert seen == {"embed": "question\nlong hint", "keyword": "question\nlong hint", "rerank": "question"}
        key_with = cache.get.await_args.args[0]
        await rp.query_rag("question\nlong hint")
        assert seen["rerank"] == "question\nlong hint", "no rerank_query → the search query, as before"
        assert cache.get.await_args.args[0] == "question\nlong hint"
        assert key_with != "question\nlong hint", "a different rerank query must not share a cache entry"


class _Lines:
    def __init__(self):
        import logging
        self.lines: list[str] = []
        self.handler = logging.Handler(logging.DEBUG)
        self.handler.emit = lambda r: self.lines.append(r.getMessage())

    def __enter__(self):
        import logging
        self._lvl = lib.logger.level
        lib.logger.addHandler(self.handler)
        lib.logger.setLevel(logging.INFO)
        return self.lines

    def __exit__(self, *exc):
        lib.logger.removeHandler(self.handler)
        lib.logger.setLevel(self._lvl)


async def _kb_log(ask: str, **kw) -> str:
    from app.modules import execution_agent as ea
    with _Lines() as lines, patch.object(ea, "_milvus_search", AsyncMock(return_value="")), \
            patch.object(ea, "_searxng_search", AsyncMock(return_value="")):
        await lib._confirm_query(ask, node_key="T37", domain=None, **kw)
    hits = [ln for ln in lines if ln.startswith("assist_kb_query ")]
    assert len(hits) == 1, lines
    return hits[0]


@pytest.mark.asyncio
async def test_a_focused_paste_leaves_a_trace_with_no_text_in_it():
    """§17.2281 — the paste path was invisible in the logs; it now logs flags and sizes, never the ask."""
    line = await _kb_log(PASTE_ASK, kb_query_extra=HINT, kb_goal=T37_GOAL)
    assert "node_key=T37 pasted=True focused=True rerank_differs=True" in line, line
    assert f"ask_chars={len(PASTE_ASK)} " in line
    for leak in ("curl", "pct exec", "localhost", "tlsv1"):
        assert leak not in line, (leak, line)


@pytest.mark.asyncio
async def test_prose_logs_unfocused_and_the_switch_off_logs_a_paste_it_did_not_focus(monkeypatch):
    assert "pasted=False focused=False" in await _kb_log(PROSE_ASK, kb_query_extra=HINT, kb_goal=None)
    monkeypatch.setattr(settings, "assist_kb_paste_focus", False)
    assert "pasted=True focused=False" in await _kb_log(PASTE_ASK, kb_query_extra=HINT, kb_goal=T37_GOAL)


@pytest.mark.asyncio
async def test_the_guide_prepass_that_skips_the_kb_logs_nothing():
    from app.modules import execution_agent as ea
    with _Lines() as lines, patch.object(ea, "_searxng_search", AsyncMock(return_value="")):
        await lib._confirm_query(PASTE_ASK, node_key="T37", domain=None, include_kb=False)
    assert not [ln for ln in lines if ln.startswith("assist_kb_query ")]
