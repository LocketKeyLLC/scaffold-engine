"""
dag_viewer.py  --  Step 18
Open WebUI Pipeline: fetch DAG for a job and render as Mermaid diagram.

Usage in Open WebUI:
  /dagviz <job_id>  -> fetches nodes from orchestrator, renders Mermaid
  (Renamed from /dag in #8.20 to avoid overlap with scaffold_router.)
"""

from typing import List, Optional
import requests
from pydantic import BaseModel


# Module-level Session for connection reuse. Tests patch
# ``_HTTP_SESSION.get`` directly.
_HTTP_SESSION = requests.Session()




# §17.297 — STATUS_ICONS loaded from pipelines/_vendor/_status_icons.py
# (vendor pattern from §17.190 / §17.296). Single source of truth across
# all 5 pipelines. Bootstrap is per-pipeline because OWUI's auto-discovery
# loads each as an isolated module.
import importlib.util as _iu
import pathlib as _pl
_si_spec = _iu.spec_from_file_location(
    "pipeline_status_icons",
    _pl.Path(__file__).parent / "_vendor" / "_status_icons.py",
)
_si_mod = _iu.module_from_spec(_si_spec)
_si_spec.loader.exec_module(_si_mod)
STATUS_ICONS = _si_mod.STATUS_ICONS
del _iu, _pl, _si_spec, _si_mod

# #8.21 — Mermaid has several reserved characters that break node labels:
# `"` ends the label, `[` `]` `(` `)` `{` `}` are grouping/shape syntax,
# `|` is used for edge labels, `#` starts comments. Plus backtick / newline
# confuse the renderer. Replace them with safe alternatives.
_MERMAID_LABEL_UNSAFE = {
    '"': "'",
    "[": "(",
    "]": ")",
    "{": "(",
    "}": ")",
    "|": "/",
    "#": "♯",   # musical sharp, visually similar
    "`": "'",
    "\n": " ",
    "\r": " ",
    "<": "⟨",   # mathematical angle bracket
    ">": "⟩",
}


def _escape_mermaid_label(label: str) -> str:
    """Sanitize a string for safe inclusion inside a Mermaid node label."""
    if not label:
        return ""
    # Mermaid itself has no escape syntax — best we can do is substitute.
    for bad, good in _MERMAID_LABEL_UNSAFE.items():
        label = label.replace(bad, good)
    return label


# #8.29 — cap Mermaid output so oversized DAGs don't flood chat.
_MAX_NODES_RENDERED = 200


# ---------------------------------------------------------------------------
# §17.2808 — valve bootstrap, shared by the four small pipelines from
# pipelines/_vendor/_valves.py (a subdirectory: the loader only scans top-level
# pipelines/*.py). It never rewrites valves.json from code defaults — the old
# inlined copy did, on every start, wiping values set in the OWUI valve UI —
# and resolves api_key / orchestrator_url at call time (valve, else env).
# ---------------------------------------------------------------------------
import os as _vp_os
import importlib.util as _vp_iu

_vp_spec = _vp_iu.spec_from_file_location(
    "pipeline_valves_helpers", _vp_os.path.join(_vp_os.path.dirname(_vp_os.path.abspath(__file__)),
                                                "_vendor", "_valves.py"))
_valves = _vp_iu.module_from_spec(_vp_spec)
_vp_spec.loader.exec_module(_valves)
_PIPELINES_DIR = _vp_os.path.dirname(_vp_os.path.abspath(__file__))
del _vp_iu, _vp_spec


class Pipeline:
    class Valves(BaseModel):
        api_key: str = ""
        orchestrator_url: str = "http://scaffold-orchestrator:8000"
        request_timeout: int = 30

    def __init__(self):
        self.id = "dag_viewer"
        self.name = "DAG Viewer"
        _valves.bootstrap_valves(_PIPELINES_DIR, "dag_viewer")
        self.valves = self.Valves()
        _valves.apply_int_env_fallbacks(_PIPELINES_DIR, "dag_viewer", self.valves)   # in memory only
        self._api_key_drift_detected = _valves.api_key_drift(_PIPELINES_DIR, "dag_viewer")

    def _drift_hint(self) -> str:
        """Markdown line appended to user-visible 401 responses so the
        valves.json / SCAFFOLD_API_KEY env mismatch surfaces in the OWUI
        UI rather than only in the container logs."""
        _valves.note_unauthorized()   # §17.3180 — a 401: the collected Open WebUI key may be replaced; re-collect
        if not getattr(self, "_api_key_drift_detected", False):
            return ""
        return (
            "\n\n⚠️ This pipeline detected that `api_key` in `valves.json` "
            "differs from `SCAFFOLD_API_KEY` in the environment. The 401 "
            "above is likely caused by one of those values being stale. "
            "Reconcile both sides and reload the pipeline."
        )

    async def on_startup(self):  # #8.27 — parity with other pipelines
        pass

    async def on_shutdown(self):  # #8.27
        pass

    def pipe(self, user_message: str, model_id: str = "", messages: list = None, body: dict = None,
             __user__: dict = None) -> Optional[str]:
        """§17.2960 — every engine call this turn makes carries the OWUI user (X-Scaffold-On-Behalf-Of)."""
        with _valves.acting_for(body, __user__):
            return self._pipe(user_message, model_id, messages, body)

    def _pipe(self, user_message: str, model_id: str, messages: List[dict], body: dict) -> Optional[str]:
        msg = user_message.strip()

        if not msg.startswith("/dagviz"):
            return None

        parts = msg.split(None, 1)
        if len(parts) < 2:
            return "Usage: `/dagviz <job_id>`"

        job_id = parts[1].strip()

        try:
            r = _HTTP_SESSION.get(
                f"{_valves.base_url(self.valves)}/dag/{job_id}",
                headers=_valves.auth_headers(self.valves),
                timeout=self.valves.request_timeout,
            )
            if r.status_code == 404:
                return f"⚠️ Job `{job_id}` not found."
            if r.status_code != 200:
                hint = self._drift_hint() if r.status_code == 401 else ""
                return f"⚠️ Error {r.status_code}: {r.text[:200]}{hint}"

            # §17.275 — the outer `except Exception` at the function bottom
            # WOULD catch a ValueError from .json() and emit a generic
            # "⚠️ Error: ..." message, but that loses the diagnostic that
            # the body shape was wrong vs. a connection-level issue. Inline
            # guard gives the operator an actionable error.
            try:
                data = r.json()
            except ValueError as e:
                return f"⚠️ DAG: orchestrator returned non-JSON body ({e}); raw: {r.text[:200]}"
            if not isinstance(data, dict):
                return f"⚠️ DAG: orchestrator reply not a dict; raw: {str(data)[:200]}"
            nodes = data.get("nodes", [])
            if not nodes:
                return f"No DAG nodes found for job `{job_id}`."

            return self._render(job_id, data, nodes)

        except requests.exceptions.ConnectionError:
            return f"⚠️ Cannot reach orchestrator at {_valves.base_url(self.valves)}. Is it running?"
        except Exception as e:
            return f"⚠️ Error: {e}"

    def _render(self, job_id: str, data: dict, nodes: list) -> str:
        status_icon = STATUS_ICONS  # #8.17 alias so existing references below keep working
        style_map = {
            "pending":  "fill:#444,stroke:#888,color:#fff",
            "running":  "fill:#1a6b9a,stroke:#4fc3f7,color:#fff",
            "done":     "fill:#1b5e20,stroke:#66bb6a,color:#fff",
            "failed":   "fill:#7f0000,stroke:#ef5350,color:#fff",
            "skipped":  "fill:#4a148c,stroke:#ce93d8,color:#fff",
        }

        # #8.29 — truncate oversized DAGs. Keep the first N nodes and their edges;
        # drop the rest and signal truncation in the summary.
        total_nodes = len(nodes)
        truncated = total_nodes > _MAX_NODES_RENDERED
        rendered_nodes = nodes[:_MAX_NODES_RENDERED] if truncated else nodes
        rendered_keys = {n["node_key"] for n in rendered_nodes}

        # #8.28 — single pass collects node decls, edges, styles, summary rows
        mermaid_lines = ["```mermaid", "graph TD"]
        edge_lines: list[str] = []
        style_lines: list[str] = []
        summary_rows: list[str] = []

        for node in rendered_nodes:
            key = node["node_key"]
            title_raw = node.get("title", "")
            title = _escape_mermaid_label(title_raw)
            status = node.get("status", "pending")
            icon = status_icon.get(status, "⬜")

            mermaid_lines.append(f'    {key}["{icon} {key}: {title}"]')

            for dep in (node.get("depends_on") or []):
                # Only draw edges to nodes that survived truncation
                if dep in rendered_keys:
                    edge_lines.append(f"    {dep} --> {key}")

            style = style_map.get(status, "")
            if style:
                style_lines.append(f"    style {key} {style}")

            summary_rows.append(
                f"| `{key}` | {title_raw} | {icon} {status} |"
            )

        mermaid_lines.extend(edge_lines)
        mermaid_lines.extend(style_lines)
        mermaid_lines.append("```")

        job_status = data.get("job_status", "unknown")
        header = [
            f"\n**Job:** `{job_id}`  |  **Status:** `{job_status}`\n",
            "| Node | Title | Status |",
            "|---|---|---|",
        ]
        if truncated:
            dropped_keys = [n["node_key"] for n in nodes[_MAX_NODES_RENDERED:]]
            # Show up to 20 dropped keys inline so the user can spot
            # whether a node they care about was clipped; full list is
            # available via /jobs + /dag/{job_id}.
            shown = ", ".join(f"`{k}`" for k in dropped_keys[:20])
            more = f" (+{len(dropped_keys) - 20} more)" if len(dropped_keys) > 20 else ""
            header.insert(
                0,
                f"⚠️  DAG has {total_nodes} nodes; rendering first "
                f"{_MAX_NODES_RENDERED} only.\n\n"
                f"**Dropped from diagram:** {shown}{more}\n",
            )

        return "\n".join(mermaid_lines) + "\n" + "\n".join(header + summary_rows)
