"""§17.1085 — the fail-safes are a REGISTRY, cover every surface, cannot fail
silently, and bite on the real drafts that got through.

Three tests, three properties:
1. coverage — every gate is applied on every surface the registry says it
   must be (walks the code; a new call site or renderer that lacks one fails);
2. fail-loud — a crashing gate is contained, logged under one event, counted,
   and shown on /health as degraded;
3. replay — the corpus in tests/fixtures/assist_replay holds the real drafts,
   records and facts from incidents; each must produce the outcome recorded.
"""
from __future__ import annotations

import json
import logging
import pathlib

import pytest

from app.modules import assist_gates as ag

ROOT = pathlib.Path(__file__).resolve().parents[1]
MOD = ROOT / "app" / "modules"
CORPUS = ROOT / "tests" / "fixtures" / "assist_replay"


def _region(path: pathlib.Path, start: str, end: str) -> str:
    src = path.read_text(encoding="utf-8")
    i = src.index(start)
    j = src.index(end, i)
    return src[i:j]


def test_registry_shape():
    names = [g.name for g in ag.GATES]
    assert len(names) == len(set(names)) and len(names) >= 18
    for g in ag.GATES:
        assert (MOD / f"{g.module}.py").exists(), g.module
        assert g.kind in ("answer", "record", "prompt", "retrieval") and g.surfaces and g.since.startswith("§17.")
        assert g.symbol.rstrip("(=") in (MOD / f"{g.module}.py").read_text(encoding="utf-8") or g.symbol in ("missing_tools", "guess_before_look"), g.name


@pytest.mark.parametrize("surface", [s for s in sorted(ag.SURFACE_CODE) if not s.endswith("_post")])
def test_every_answer_surface_carries_every_gate_it_must(surface):
    """The verify_answer call region on each surface must pass the inputs the
    gates need. §17.751/§17.914/§17.1083 each found a surface a new gate had
    missed; this makes that a test failure instead of a live incident."""
    region = ""
    for part in ag.SURFACE_UNION.get(surface, (surface,)):
        fname, start, end = ag.SURFACE_CODE[part]
        region += _region(MOD / fname, start, end)
    fname, start, _ = ag.SURFACE_CODE[surface]
    required = [g for g in ag.GATES if surface in g.surfaces and g.kind in ("answer", "retrieval")]
    missing = []
    for g in required:
        if g.symbol == "verify_answer":
            if "verify_answer(" not in region and "verify_answer(" not in start:
                missing.append(g.name)
        elif g.name == "ingress_prerequisite":
            if "prerequisite_env=" not in region:
                missing.append(g.name)
        elif g.module == "assist_coherence":
            continue  # attached via enforce_coherence — test_coherence_gate_attached_to_guide_funnels
        elif surface in ag.DRAFT_PIPELINE_SURFACES and g.name in ag.DRAFT_GATES:
            continue  # attached via apply_draft_gates — test_draft_pipeline_parity
        elif g.symbol not in region:
            missing.append(g.name)
    assert not missing, f"{surface} lacks gates {missing} in {fname} region {start!r}"


def test_coherence_gate_attached_to_guide_funnels():
    """§17.1098 — the single-action + no-self-contradiction gates run through
    enforce_coherence, which must (a) route both detectors through run_gate
    (fail-loud) and (b) be called on both the streamed and non-streamed guide
    paths. Anchors the coverage exemption above."""
    src = (MOD / "assist_guide.py").read_text(encoding="utf-8")
    assert "async def enforce_coherence(" in src
    assert 'run_gate("single_action", coh.multi_action_issue' in src
    assert 'run_gate("no_self_contradiction", coh.self_contradictions' in src
    # §17.2482 — called ONCE, inside the shared draft pipeline both guide
    # surfaces run (test_draft_pipeline_parity holds both callers to it)
    assert src.count("await enforce_coherence(") == 1, "enforce_coherence belongs to apply_draft_gates only"
    pipe = _fn_region(src, "async def apply_draft_gates(")
    assert "await enforce_coherence(" in pipe
    assert 'label="assist_guide_stream"' in src and 'label="assist_guide"' in src


# ── §17.2482 — the streamed walkthrough runs the same gates as the non-stream one ──

def _fn_region(src: str, start: str) -> str:
    i = src.index(start)
    nxt = [k for k in (src.find("\ndef ", i + 10), src.find("\nasync def ", i + 10)) if k > 0]
    return src[i:min(nxt) if nxt else len(src)]


# the per-gate enforcers/detectors a producer must NOT call directly — they
# belong to apply_draft_gates, which is how the two paths drifted seven times
_DIRECT_DRAFT_CALLS = ("enforce_coherence(", "enforce_banned_values(", "enforce_resource_kinds(",
                       "find_presupposed_completion(")


def _draft_pipeline_violations(src: str) -> list[str]:
    out: list[str] = []
    pipe = _fn_region(src, "async def apply_draft_gates(")
    coh = _fn_region(src, "async def enforce_coherence(")
    cand = _fn_region(src, "def draft_candidate_hits(")
    for name in ag.DRAFT_GATES:
        g = ag.BY_NAME.get(name)
        if g is None:
            out.append(f"{name}: not registered")
            continue
        missing = [s for s in ag.DRAFT_PIPELINE_SURFACES if s not in g.surfaces]
        if missing:
            out.append(f"{name}: registry lacks surfaces {missing}")
        # run (fail-loud) by the pipeline or by enforce_coherence/enforce_* it calls
        body = pipe + coh + _fn_region(src, "async def enforce_banned_values(") + \
            _fn_region(src, "async def enforce_resource_kinds(")
        if f'run_gate("{name}"' not in body:
            out.append(f"{name}: not run through run_gate in the draft pipeline")
        if f'"{name}"' not in cand:
            out.append(f"{name}: the regenerated-candidate check does not test it")
    for enforcer in ("enforce_coherence(", "enforce_banned_values(", "enforce_resource_kinds("):
        if f"await {enforcer}" not in pipe and f"{enforcer.rstrip('(')}," not in pipe:
            out.append(f"apply_draft_gates does not run {enforcer}")
    for surface, start in ag.DRAFT_PIPELINE_CALLERS.items():
        body = _fn_region(src, start)
        if body.count("await apply_draft_gates(") != 1:
            out.append(f"{surface}: {start} must call apply_draft_gates exactly once")
        for call in _DIRECT_DRAFT_CALLS:
            if call in body:
                out.append(f"{surface}: {start} calls {call} directly instead of through apply_draft_gates")
    return out


def test_draft_pipeline_parity():
    """§17.2482 — both walkthrough producers run the ONE post-draft pipeline,
    the pipeline runs every registered DRAFT_GATES gate fail-loud, and the
    grounding-regen candidate check tests every one of them."""
    src = (MOD / "assist_guide.py").read_text(encoding="utf-8")
    assert _draft_pipeline_violations(src) == []


def test_draft_pipeline_parity_bites():
    """The check must fail on the shapes that drifted: a stream path that
    lost the pipeline call, and one that went back to calling a gate itself."""
    src = (MOD / "assist_guide.py").read_text(encoding="utf-8")
    stream = _fn_region(src, "async def generate_guidance_stream(")
    dropped = src.replace(stream, stream.replace("await apply_draft_gates(", "await _not_the_pipeline("))
    assert any("generate_guidance_stream" in v for v in _draft_pipeline_violations(dropped))
    direct = src.replace(stream, stream.replace(
        "await apply_draft_gates(", "find_presupposed_completion(text_out, ctx.title)\n    await apply_draft_gates(", 1))
    assert any("calls find_presupposed_completion(" in v for v in _draft_pipeline_violations(direct))
    pipe = _fn_region(src, "async def apply_draft_gates(")
    no_gate = src.replace(pipe, pipe.replace('run_gate("presupposed_completion"', 'run_gate("x"'))
    assert any(v.startswith("presupposed_completion") for v in _draft_pipeline_violations(no_gate))


def test_both_renderers_carry_every_prompt_guard():
    for fname, start in ag.RENDERERS:
        src = (MOD / fname).read_text(encoding="utf-8")
        i = src.index(start)
        nxt = [k for k in (src.find("\ndef ", i + 10), src.find("\nasync def ", i + 10)) if k > 0]
        region = src[i:min(nxt) if nxt else len(src)]
        for g in ag.GATES:
            if g.kind == "prompt":
                assert g.symbol in region, f"{fname}::{start} lacks prompt guard {g.name} ({g.symbol})"


def test_record_invariants_are_attached_to_their_write_funnels():
    state = (MOD / "assist_state.py").read_text(encoding="utf-8")
    assert state.count('run_gate("state_invariants", reconcile_system_state') == 2      # parse + merge
    env = (MOD / "assist_environment.py").read_text(encoding="utf-8")
    assert 'run_gate("fact_reconcile", reconcile_fact' in env
    # verify_answer routes its gates through the runner (both the draft and the candidate)
    ev = (MOD / "assist_evidence.py").read_text(encoding="utf-8")
    for name in ("unsourced_values", "citation_backing", "addresses_question", "ingress_target"):
        assert ev.count(f'run_gate("{name}"') + ev.count(f'run_gate_async("{name}"') == 2, name   # draft + candidate
    assert ev.count('run_gate("command_shape"') == 2


def test_a_crashing_gate_is_contained_logged_counted_and_visible(caplog):
    ag.reset_for_tests()
    caplog.set_level(logging.ERROR, logger="scaffold")
    def boom(x):
        raise KeyError("new shape")
    assert ag.run_gate("state_invariants", boom, 1, default=({}, [])) == ({}, [])
    assert ag.run_gate("state_invariants", boom, 1, default=({}, [])) == ({}, [])
    assert "assist_gate_crashed gate=state_invariants count=2" in caplog.text
    h = ag.gate_health()
    assert h["status"] == "degraded" and h["crashed"]["state_invariants"]["count"] == 2
    assert "KeyError" in h["crashed"]["state_invariants"]["last_error"] and h["runs"]["state_invariants"] == 2
    ag.reset_for_tests()
    assert ag.gate_health()["status"] == "up"
    src = (ROOT / "app" / "health.py").read_text(encoding="utf-8")
    assert '"assist_gates": _gate_health_safe()' in src


@pytest.mark.asyncio
async def test_async_runner_too():
    ag.reset_for_tests()
    async def boom():
        raise RuntimeError("x")
    assert await ag.run_gate_async("citation_backing", boom, default=None) is None
    assert ag.gate_health()["crashed"]["citation_backing"]["count"] == 1
    ag.reset_for_tests()


# ── replay corpus ──

_ENV = json.loads((CORPUS / "environment.json").read_text(encoding="utf-8"))
_CASES = sorted(p for p in CORPUS.glob("*.json") if p.name != "environment.json")


@pytest.mark.parametrize("path", _CASES, ids=[p.stem for p in _CASES])
def test_replay_corpus(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    exp = case["expect"]
    if case["surface"] in ("research", "fix", "guide", "stream"):
        from app.modules.assist_inventory import build_system_map, ingress_issues
        sm = build_system_map(_ENV)
        issues = ingress_issues(case["draft"], sm)
        if "ingress_target" in exp:
            assert issues == exp["ingress_target"], case["note"]
        if "ingress_target_kinds" in exp:
            assert sorted({i["kind"] for i in issues}) == sorted(exp["ingress_target_kinds"]), case["note"]
        if "ingress_target_ports" in exp:
            assert sorted(i["port"] for i in issues if i["kind"] == "mgmt_port") == exp["ingress_target_ports"], case["note"]
    elif case["surface"] == "state_write":
        from app.modules.assist_state import reconcile_system_state
        clean, _ = reconcile_system_state(case["state"])
        want = exp["state_invariants"]
        for rid, fields in want.items():
            if rid.endswith("_keeps_mac"):
                mid = rid.split("_")[0]
                assert any("BC:24:11" in v for v in clean[mid]["devices"].values()) is fields, case["note"]
                continue
            for k, v in fields.items():
                assert clean[rid][k] == v, f"{case['note']}: {rid}.{k}"
    elif case["surface"] == "query":
        from app.modules.assist_evidence import class_query, derive_need
        need = derive_need(case["question"], operator_notes=case.get("notes"), assume_question=True)
        from app.modules.assist_evidence import dominant_products
        products = dominant_products({"facts": case.get("products_from_facts") or []}) if case.get("products_from_facts") else None
        cq = class_query(need, case["question"], operator_notes=case.get("notes"),
                         local_names=[m.get("name") for m in _ENV.get("system_state", {}).values() if isinstance(m, dict) and (m.get("attrs") or {}).get("hostname")]
                         + ["caddy-proxy", "jellyfin"], products=products)
        assert len(cq.split()) == len({t.lower() for t in cq.split()}), (cq, "duplicated tokens")
        want = exp["class_query"]
        assert cq.startswith(want["starts_with"]), (cq, case["note"])
        assert all(w in cq for w in want["contains"]), (cq, case["note"])
        assert not any(x.lower() in cq.lower().split() or x in cq for x in want["excludes"]), (cq, case["note"])
    elif case["surface"] == "prerequisite":
        from app.modules.assist_inventory import prerequisite_issues
        iss = prerequisite_issues(case["draft"], case["env"], focus=case.get("focus", ""))
        want = exp["prerequisite"]
        assert len(iss) == want["issues"], (iss, case["note"])
        if want.get("entry_id"):
            assert iss[0]["entry_id"] == want["entry_id"], case["note"]
    elif case["surface"] == "screen_paste":
        from app.modules.assist_screens import looks_like_screen_paste, surface_fact_present
        want = exp["surface_fact"]
        assert looks_like_screen_paste(case["paste"]) is want["is_screen"], case["note"]
        if want.get("first_pass_fact_counts_as_surface"):
            assert surface_fact_present(want["first_pass_fact_counts_as_surface"])
        if want.get("not_a_surface_fact"):
            assert not surface_fact_present(want["not_a_surface_fact"])
    elif case["surface"] == "fact_plan":
        from app.modules.assist_plan_facts import blocking_candidates
        cands = blocking_candidates(case["facts"], case["pending"])
        want = exp["fact_plan_trigger"]
        assert len(cands) == want["facts_flagged"], (cands, case["note"])
        if want.get("first_node"):
            assert cands[0]["node_keys"][0] == want["first_node"], (cands, case["note"])
    elif case["surface"] == "coherence":
        from app.modules.assist_coherence import multi_action_issue, self_contradictions
        ma = multi_action_issue(case["text"])
        sc = self_contradictions(case["text"])
        if "single_action" in exp:
            assert bool(ma) is exp["single_action"]["multi_action"], case["note"]
        if "no_self_contradiction" in exp:
            assert len(sc) == exp["no_self_contradiction"]["contradictions"], case["note"]
    elif case["surface"] == "fact_write":
        from app.modules.assist_inventory import reconcile_fact
        stored, upd = reconcile_fact(case["fact"], _ENV)
        want = exp["fact_reconcile"]
        assert want["contains"] in stored, case["note"]
        assert upd and want["update_id"] in upd and upd[want["update_id"]]["attrs"]["ip"] == want["update_ip"], case["note"]
    else:
        pytest.fail(f"unknown surface {case['surface']}")


def test_corpus_has_a_hit_and_a_non_hit_for_every_gate_it_covers():
    """A detector proven only by a quiet run proves nothing: for each gate the
    corpus exercises, at least one case must expect a hit and one must expect
    none (feedback: detector proof needs a hit)."""
    seen: dict[str, set[str]] = {}
    for p in _CASES:
        case = json.loads(p.read_text(encoding="utf-8"))
        for key, val in case["expect"].items():
            gate = {"prerequisite": "ingress_prerequisite"}.get(key, key.split("_kinds")[0].split("_ports")[0])
            none = val in ([], {}, None) or (isinstance(val, dict) and (
                val.get("is_screen") is False or val.get("facts_flagged") == 0 or val.get("issues") == 0
                or val.get("multi_action") is False or val.get("contradictions") == 0))
            seen.setdefault(gate, set()).add("none" if none else "hit")
    assert seen.get("ingress_target") == {"hit", "none"}
    assert "hit" in seen.get("state_invariants", set()) and "hit" in seen.get("fact_reconcile", set())
    assert "hit" in seen.get("class_query", set())
    assert seen.get("surface_fact") == {"hit", "none"}
    assert seen.get("fact_plan_trigger") == {"hit", "none"}
    assert seen.get("ingress_prerequisite") == {"hit", "none"}
    assert seen.get("single_action") == {"hit", "none"}
    assert seen.get("no_self_contradiction") == {"hit", "none"}


# ── §17.2147 — the FIX surface's gates run through the runner ──

_FIX_DETECTORS = ("find_repeated_failed", "_repeats_in_primary_action", "find_retested_hypothesis",
                  "find_verified_file_rewrites", "find_novel_urls", "find_banned_values",
                  "find_resource_kind_violations", "find_shell_unsafe_commands", "find_guess_before_look",
                  "find_contradicted_facts", "find_redundant_discovery", "find_repeated_lookups",
                  "find_dead_channel_commands")


def test_every_fix_gate_is_called_through_run_gate():
    """§17.2147 — `generate_fix`'s `_gate` called its detectors bare, so one that
    raised escaped into the fix turn (the generate_fix call site has no try)
    and /health never showed the crash. Every FIX gate in the registry must be
    run as `run_gate("<name>", …)` there, and no detector may be called bare."""
    fname, start, end = ag.SURFACE_CODE[ag.FIX]
    region = _region(MOD / fname, start, end)
    fix_gates = [g for g in ag.GATES if ag.FIX in g.surfaces and g.module != "assist_coherence"
                 and g.symbol != "verify_answer" and g.kind == "answer" and g.module in ("assist_guide", "assist_state", "assist_draft")]
    assert len(fix_gates) >= 8, [g.name for g in fix_gates]          # the walk is not blind
    missing = [g.name for g in fix_gates if f'run_gate("{g.name}"' not in region]
    assert not missing, f"FIX gates not run through run_gate: {missing}"
    bare = [fn for fn in _FIX_DETECTORS if f"{fn}(" in region]
    assert not bare, f"detectors called bare in the fix _gate (a raise fails the turn): {bare}"

