"""§17.968 — the engine's own artefacts, checked against each other.

Operator: *"did you again give it the answer instead of fixing the problem?"*

They had. §17.965 recorded a file's size, §17.967 its content hash — and the
live defect was in neither file, it was BETWEEN two of them:

    server.js  app.get('/status', …) → const results = {}; res.json(results)
    App.jsx    fetch(`${API_BASE}/status`) → setServices(data)
               services.find(item => item.vmid === s.id)

The engine wrote both. Both sat in its transcript for hours while it rewrote a
third file that was already correct.
"""
import inspect

import pytest

from app.modules.assist_contracts import (
    bounded_artefacts,
    client_endpoints,
    find_contract_conflicts,
    render_contract_conflicts,
    response_shapes,
    server_endpoints,
    state_sources,
)
from app.modules.assist_directives import apply_contract_conflict

# Reduced from the live files, preserving the exact shapes that matter.
_SERVER = """
const app = express();
app.get('/status', async (req, res) => {
  try {
    const results = {};
    for (const [name, id] of Object.entries(SERVICES)) { results[name] = 'running'; }
    res.json(results);
  } catch (error) { res.status(500).json({ error: 'Failed' }); }
});
app.post('/power', async (req, res) => { res.json({ ok: true }); });
app.listen(3001, () => console.log('Backend API running on port 3001'));
"""

_CLIENT = """
function App() {
  const [services, setServices] = useState([]);
  const [loading, setLoading] = useState(true);
  const API_BASE = 'http://192.168.50.25:3001';
  useEffect(() => {
    fetch(`${API_BASE}/status`)
      .then(res => res.json())
      .then(data => { setServices(data); setLoading(false); });
  }, []);
  return (<div>{SERVICES.map(s => {
    const status = services.find(item => item.vmid === s.id)?.status || 'unknown';
    return <span>{status}</span>;
  })}</div>);
}
"""

_BE = "/opt/control-panel-backend/server.js"
_FE = "/opt/control-panel-ui/src/App.jsx"


# ── extraction ────────────────────────────────────────────────────────────


def test_server_endpoints_and_shapes_are_read():
    assert server_endpoints(_SERVER) == {"/status", "/power"}
    assert response_shapes(_SERVER)["/status"] == "object"


def test_client_endpoints_survive_template_interpolation():
    """`fetch(`${API_BASE}/status`)` has to resolve to `/status`."""
    assert client_endpoints(_CLIENT) == {"/status", "/power"} - {"/power"}


def test_state_is_linked_back_to_the_endpoint_that_filled_it():
    assert state_sources(_CLIENT) == {"services": "/status"}


# ── the live conflict ─────────────────────────────────────────────────────


def test_the_live_blank_page_is_found():
    conflicts = find_contract_conflicts({_BE: _SERVER, _FE: _CLIENT})
    shape = [c for c in conflicts if c["kind"] == "shape"]
    assert shape, conflicts
    c = shape[0]
    assert c["endpoint"] == "/status" and c["var"] == "services"
    assert c["ops"] == ["find"]
    assert c["server"] == _BE and c["client"] == _FE
    assert "Array methods" in c["detail"]


def test_matching_shapes_are_silent():
    """The same code with the server returning an array is not a conflict."""
    ok = _SERVER.replace("const results = {};", "const results = [];")
    assert [c for c in find_contract_conflicts({_BE: ok, _FE: _CLIENT})
            if c["kind"] == "shape"] == []


def test_an_object_response_without_array_ops_is_silent():
    plain = _CLIENT.replace("services.find(item => item.vmid === s.id)?.status",
                            "services[s.name.toLowerCase()]")
    assert [c for c in find_contract_conflicts({_BE: _SERVER, _FE: plain})
            if c["kind"] == "shape"] == []


# ── the other two checks ──────────────────────────────────────────────────


def test_a_call_to_an_endpoint_nobody_serves():
    client = _CLIENT.replace("/status", "/state")
    hits = [c for c in find_contract_conflicts({_BE: _SERVER, _FE: client})
            if c["kind"] == "endpoint"]
    assert hits and hits[0]["endpoint"] == "/state"


def test_a_call_to_a_port_nothing_listens_on():
    client = _CLIENT.replace(":3001", ":3002")
    hits = [c for c in find_contract_conflicts({_BE: _SERVER, _FE: client})
            if c["kind"] == "port"]
    assert hits and "3002" in hits[0]["detail"]


def test_the_live_pair_has_no_port_or_endpoint_conflict():
    """Both genuinely match — so parity checks alone would NOT have caught this
    bug, which is why the shape check exists."""
    conflicts = find_contract_conflicts({_BE: _SERVER, _FE: _CLIENT})
    assert [c for c in conflicts if c["kind"] in ("port", "endpoint")] == []


# ── safety ────────────────────────────────────────────────────────────────


def test_a_single_artefact_is_never_a_conflict():
    assert find_contract_conflicts({_BE: _SERVER}) == []
    assert find_contract_conflicts({}) == []
    assert find_contract_conflicts(None) == []


def test_unrelated_files_produce_nothing():
    assert find_contract_conflicts({
        "/etc/hosts": "127.0.0.1 localhost",
        "/opt/notes.md": "# just some notes\nnothing to see"}) == []


def test_only_retained_bodies_are_checked():
    state = {_BE: {"expected": 10, "sha": "x"},          # no body kept
             _FE: {"expected": 10, "sha": "y", "body": _CLIENT}}
    assert bounded_artefacts(state) == {_FE: _CLIENT}
    assert find_contract_conflicts(bounded_artefacts(state)) == []


# ── surfaced and acted on ─────────────────────────────────────────────────


def test_the_block_names_both_files_and_the_remedy():
    block = render_contract_conflicts(
        find_contract_conflicts({_BE: _SERVER, _FE: _CLIENT}))
    assert "CONTRADICT EACH OTHER" in block
    assert _BE in block and _FE in block
    assert "Fix the DISAGREEMENT" in block
    assert render_contract_conflicts([]) == ""


def test_the_directive_forbids_rewriting_unchanged():
    out = apply_contract_conflict("SYS", conflicts=find_contract_conflicts(
        {_BE: _SERVER, _FE: _CLIENT}))
    assert "CONTRADICT EACH OTHER" in out
    assert "Rewriting either file unchanged cannot fix it" in out
    assert "the disagreement is yours to resolve" in out
    assert apply_contract_conflict("SYS", conflicts=None) == "SYS"


def test_conflicts_reach_the_prompt_and_the_fix_path():
    from app.modules import assist_guide, assist_render

    assert "find_contract_conflicts" in inspect.getsource(assist_render)
    fix = inspect.getsource(assist_guide.generate_fix)
    assert "find_contract_conflicts" in fix and "apply_contract_conflict" in fix


def test_the_ledger_actually_keeps_the_text_now():
    """§17.967 hashed the body and discarded it, which made every check above
    impossible. That regression must not come back."""
    from app.modules.assist_files import parse_file_writes

    got = parse_file_writes(
        "```bash\ncat > /opt/a/server.js <<'EOF'\napp.listen(3001);\nEOF\n```")
    assert got["/opt/a/server.js"].get("body")


# ── §17.972 — a placeholder the engine wrote and never came back for ──────
#
# Live T33: the engine composed server.js with `<PVE_TOKEN_ID>` /
# `<PVE_TOKEN_SECRET>`, and the operator pasted that file back with the markers
# intact across EIGHT turns (1725-1741). Nothing resolved them. The backend
# authenticates with the literal string `<PVE_TOKEN_ID>`, every call fails,
# /status returns its error payload, the frontend .catch leaves `services`
# empty, and the panel renders every service "unknown" — reported twenty turns
# and a whole step later as "its unsure what is currently on".

from app.modules.assist_contracts import find_unresolved_placeholders  # noqa: E402

_SERVER_WITH_PLACEHOLDER = """
const PVE_HOST = '192.168.50.25';
const PVE_TOKEN_ID = '<PVE_TOKEN_ID>';
const PVE_TOKEN_SECRET = '<PVE_TOKEN_SECRET>';
app.listen(3001);
"""


def test_the_live_unresolved_tokens_are_found():
    hits = find_unresolved_placeholders({_BE: _SERVER_WITH_PLACEHOLDER})
    assert len(hits) == 1
    assert hits[0]["names"] == ["PVE_TOKEN_ID", "PVE_TOKEN_SECRET"]
    assert "runtime" in hits[0]["detail"].lower()


def test_a_placeholder_needs_no_second_file():
    """Cross-checks need a pair; this does not — and the live file sat alone in
    the ledger for eight turns."""
    assert find_contract_conflicts({_BE: _SERVER_WITH_PLACEHOLDER})


def test_it_is_reported_before_the_shape_conflict():
    """Both are real, but the placeholder is what is failing RIGHT NOW: it keeps
    /status erroring, which masks the shape bug entirely."""
    conflicts = find_contract_conflicts(
        {_BE: _SERVER_WITH_PLACEHOLDER + _SERVER, _FE: _CLIENT})
    kinds = [c["kind"] for c in conflicts]
    assert kinds[0] == "placeholder"
    assert "shape" in kinds


@pytest.mark.parametrize("body", [
    "<div>hello</div>",                     # lowercase tags
    "return <Button onClick={x} />;",       # JSX component
    "const t: Array<String> = [];",         # generics
    "if (a < B && c > d) return;",          # comparison
    "<h1>Title</h1>\n<br>",
    "<HTML><BODY></BODY></HTML>",           # uppercase tags are excluded
    "const x = 1;",
])
def test_real_code_is_not_flagged(body):
    assert find_unresolved_placeholders({"/opt/a/f.js": body}) == []


def test_the_real_frontend_is_clean():
    """Measured: App.jsx as actually written contains no placeholders, so JSX
    does not trip this."""
    assert find_unresolved_placeholders({_FE: _CLIENT}) == []


def test_the_finding_names_the_value_to_ask_for():
    block = render_contract_conflicts(
        find_unresolved_placeholders({_BE: _SERVER_WITH_PLACEHOLDER}))
    assert "PVE_TOKEN_ID" in block
    assert "Ask the operator for the value" in block


# ── §17.2478 — parameterised routes and a server's own outbound calls ─────

_PARAM_SERVER = """
const PVE = 'https://10.20.30.40:8006';
const app = express();
app.get('/api/vm/:id', async (req, res) => {
  const r = await fetch(`${PVE}/api2/json/nodes/pve/qemu/${req.params.id}/status/current`);
  res.json(await r.json());
});
app.get('/api/list', (req, res) => { const vms = []; res.json(vms); });
app.listen(3001);
"""

_PARAM_CLIENT = """
const API_BASE = 'http://10.20.30.41:3001';
function Vm({ id }) {
  useEffect(() => { fetch(`${API_BASE}/api/vm/${id}`).then(r => r.json()); }, [id]);
  fetch('https://cdn.made-up-host.test:9443/lib/data.json');
}
"""


def test_a_parameterised_route_and_an_outbound_server_call_are_not_conflicts():
    conflicts = find_contract_conflicts({_BE: _PARAM_SERVER, _FE: _PARAM_CLIENT})
    assert [c for c in conflicts if c["kind"] == "endpoint"] == [], conflicts


def test_a_parameterised_call_to_an_unserved_path_is_still_caught():
    client = _PARAM_CLIENT.replace("/api/vm/${id}", "/api/vms/${id}/power")
    hits = [c for c in find_contract_conflicts({_BE: _PARAM_SERVER, _FE: client})
            if c["kind"] == "endpoint"]
    assert [h["endpoint"] for h in hits] == ["/api/vms/:param/power"]


def test_a_template_hole_becomes_a_segment_not_an_empty_one():
    assert client_endpoints(_PARAM_CLIENT, {"3001"}) == {"/api/vm/:param"}
    # the server's own Proxmox call is not one of this session's calls
    assert client_endpoints(_PARAM_SERVER, {"3001"}) == set()
