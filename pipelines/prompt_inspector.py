"""
title: Prompt Inspector
author: scaffold-engine
version: 0.1.0
description: View and edit optimized prompts for DAG nodes.
"""

import requests
from typing import Optional
from pydantic import BaseModel


# Module-level Session for connection reuse. Tests patch
# ``_HTTP_SESSION.get`` / ``.post`` directly.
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
        self.id = "prompt_inspector"
        self.name = "prompt_inspector"
        _valves.bootstrap_valves(_PIPELINES_DIR, "prompt_inspector")
        self.valves = self.Valves()
        _valves.apply_int_env_fallbacks(_PIPELINES_DIR, "prompt_inspector", self.valves)   # in memory only
        self._api_key_drift_detected = _valves.api_key_drift(_PIPELINES_DIR, "prompt_inspector")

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

    async def on_startup(self):
        pass

    async def on_shutdown(self):
        pass

    def _help(self) -> str:
        return (
            "## 🔍 Prompt Inspector\n\n"
            "| Command | Description |\n"
            "|---|---|\n"
            "| `/prompt list <job_id>` | List all node prompts for a job |\n"
            "| `/prompt view <job_id> <node_key>` | View full prompt for a node |\n"
            "| `/prompt edit <job_id> <node_key> <new prompt>` | Edit prompt in a single message (newlines preserved) |\n"
            "| `/prompt help` | Show this help |\n"
        )

    def _list(self, parts: list) -> str:
        if len(parts) < 3:
            return "❌ Usage: `/prompt list <job_id>`"

        job_id = parts[2]
        try:
            resp = _HTTP_SESSION.get(
                f"{_valves.base_url(self.valves)}/prompts/{job_id}",
                headers=_valves.auth_headers(self.valves),
                timeout=self.valves.request_timeout
            )
            if resp.status_code != 200:
                hint = self._drift_hint() if resp.status_code == 401 else ""
                # §17.276 — orchestrator may return 4xx/5xx with HTML body;
                # bare .json() would raise ValueError before .get() ran.
                try:
                    detail = resp.json().get("detail", resp.text)
                except ValueError:
                    detail = resp.text[:200] or "(non-JSON body)"
                return f"❌ Error: {detail}{hint}"

            # §17.276 — non-JSON 200 body would have crashed pre-fix.
            try:
                data = resp.json()
            except ValueError as e:
                return f"❌ Prompts list: orchestrator returned non-JSON body ({e}); raw: {resp.text[:200]}"
            if not isinstance(data, dict):
                return f"❌ Prompts list: orchestrator reply not a dict; raw: {str(data)[:200]}"
            nodes = data.get("nodes", [])
            lines = [
                f"## 📋 Prompts for Job `{job_id[:8]}...`\n",
                f"**{data.get('node_count', len(nodes))} nodes**\n",
                "| # | Node | Status | Template | Optimized |",
                "|---|---|---|---|---|",
            ]
            for n in nodes:
                t_icon = "✅" if n.get("has_template") else "❌"
                o_icon = "✅" if n.get("has_optimized") else "⬜"
                status = n.get("status", "?")
                s_icon = STATUS_ICONS.get(status, status)
                lines.append(
                    f"| {n.get('execution_order', '?')} | `{n.get('node_key', '?')}` | "
                    f"{s_icon} {status} | {t_icon} | {o_icon} |"
                )

            lines.append(f"\nUse `/prompt view {job_id} <node_key>` for full details.")
            return "\n".join(lines)
        except requests.exceptions.RequestException as e:
            return f"❌ Connection error: {e}"

    def _view(self, parts: list) -> str:
        if len(parts) < 4:
            return "❌ Usage: `/prompt view <job_id> <node_key>`"

        job_id, node_key = parts[2], parts[3]
        try:
            resp = _HTTP_SESSION.get(
                f"{_valves.base_url(self.valves)}/prompts/{job_id}/{node_key}",
                headers=_valves.auth_headers(self.valves),
                timeout=self.valves.request_timeout
            )
            if resp.status_code != 200:
                hint = self._drift_hint() if resp.status_code == 401 else ""
                # §17.276 — same defensive pattern as _list above.
                try:
                    detail = resp.json().get("detail", resp.text)
                except ValueError:
                    detail = resp.text[:200] or "(non-JSON body)"
                return f"❌ Error: {detail}{hint}"

            # §17.276 — non-JSON 200 body would have crashed pre-fix.
            try:
                d = resp.json()
            except ValueError as e:
                return f"❌ Prompt view: orchestrator returned non-JSON body ({e}); raw: {resp.text[:200]}"
            if not isinstance(d, dict):
                return f"❌ Prompt view: orchestrator reply not a dict; raw: {str(d)[:200]}"
            status = d.get("status", "?")
            s_icon = STATUS_ICONS.get(status, status)
            model = d.get("assigned_model") or "default"

            lines = [
                f"## 🔍 Node `{d.get('node_key', '?')}` — {d.get('title', '')}",
                f"**Status:** {s_icon} {status} · "
                f"**Order:** {d.get('execution_order', '?')} · **Model:** `{model}`\n",
            ]

            if d.get("prompt_template"):
                lines.append("### Original Template")
                lines.append(f"```\n{d['prompt_template']}\n```\n")

            if d.get("optimized_prompt"):
                lines.append("### Optimized Prompt")
                lines.append(f"```\n{d['optimized_prompt']}\n```\n")

            if d.get("has_output"):
                lines.append("### Output Preview")
                lines.append(f"```\n{d.get('output_preview', '')}\n```\n")

            if status in ("pending", "failed"):
                lines.append(
                    f"💡 Editable — use `/prompt edit {job_id} {node_key} <new prompt>`."
                )

            return "\n".join(lines)
        except requests.exceptions.RequestException as e:
            return f"❌ Connection error: {e}"

    # Client-side prompt length cap. MUST stay aligned with
    # app/config.py:Settings.prompt_max_chars (default 16_384) so the
    # OWUI pre-check fails at the same threshold as the orchestrator's
    # update_prompt() server-side check. If the cap moves at the
    # orchestrator, update this constant to match — the values do not
    # auto-sync because the pipelines run in a separate container with
    # no app.config import path.
    _MAX_PROMPT_CHARS = 16_384

    def _edit(self, raw_message: str) -> str:
        """Single-step edit: /prompt edit <job_id> <node_key> <new prompt>

        Everything after the node_key is treated verbatim as the new prompt,
        including newlines (#8.19 — no " ".join tokenization).
        """
        # Split only off the first 4 whitespace-delimited tokens to preserve
        # internal whitespace/newlines in the prompt body.
        header_parts = raw_message.split(None, 3)
        if len(header_parts) < 4:
            return (
                "❌ Usage: `/prompt edit <job_id> <node_key> <new prompt text>`\n\n"
                "Everything after `<node_key>` is used verbatim as the new prompt "
                "(newlines preserved)."
            )
        _, _, job_id, rest = header_parts
        # rest now contains node_key followed by the prompt body
        node_parts = rest.split(None, 1)
        if len(node_parts) < 2 or not node_parts[1].strip():
            return "❌ Missing prompt body. Usage: `/prompt edit <job_id> <node_key> <new prompt text>`"
        node_key, new_prompt = node_parts

        # #8.26 — client-side length validation
        if len(new_prompt) > self._MAX_PROMPT_CHARS:
            return (
                f"❌ Prompt too long: {len(new_prompt):,} chars (limit "
                f"{self._MAX_PROMPT_CHARS:,}). Shorten and retry."
            )

        return self._post_prompt(job_id, node_key, new_prompt)

    def _post_prompt(self, job_id: str, node_key: str, new_prompt: str) -> str:
        try:
            resp = _HTTP_SESSION.post(
                f"{_valves.base_url(self.valves)}/prompts/{job_id}/{node_key}",
                json={"prompt": new_prompt},
                headers=_valves.auth_headers(self.valves),
                timeout=self.valves.request_timeout,
            )
            if resp.status_code != 200:
                try:
                    detail = resp.json().get("detail", resp.text)
                except ValueError:
                    detail = resp.text
                hint = self._drift_hint() if resp.status_code == 401 else ""
                return f"❌ Error: {detail}{hint}"

            d = resp.json()
            # #8.25 — defensive .get() with fallbacks
            old_len = d.get("old_length", "?")
            new_len = d.get("new_length", len(new_prompt))
            return (
                f"✅ **Prompt updated for `{node_key}`**\n\n"
                f"Old length: {old_len} chars → New length: {new_len} chars"
            )
        except requests.exceptions.RequestException as e:
            return f"❌ Connection error: {e}"

    # Back-compat: /prompt save <job> <node> <prompt> still works the same.
    def _save(self, raw_message: str) -> str:
        """Deprecated — use /prompt edit. Still accepted for compatibility."""
        header_parts = raw_message.split(None, 3)
        if len(header_parts) < 4:
            return "❌ Usage: `/prompt save <job_id> <node_key> <new prompt text>` (deprecated — prefer `/prompt edit`)"
        _, _, job_id, rest = header_parts
        node_parts = rest.split(None, 1)
        if len(node_parts) < 2 or not node_parts[1].strip():
            return "❌ Missing prompt body."
        node_key, new_prompt = node_parts
        if len(new_prompt) > self._MAX_PROMPT_CHARS:
            return (
                f"❌ Prompt too long: {len(new_prompt):,} chars (limit "
                f"{self._MAX_PROMPT_CHARS:,})."
            )
        return self._post_prompt(job_id, node_key, new_prompt)

    def pipe(self, user_message: str, model_id: str = "", messages: list = None, body: dict = None,
             __user__: dict = None) -> Optional[str]:
        """§17.2960 — every engine call this turn makes carries the OWUI user (X-Scaffold-On-Behalf-Of)."""
        with _valves.acting_for(body, __user__):
            return self._pipe(user_message, model_id, messages, body)

    def _pipe(self, user_message: str, model_id: str = "", messages: list = None, body: dict = None) -> Optional[str]:
        msg = user_message.strip()

        if not msg.startswith("/prompt"):
            return None

        # Only split off the leading /prompt <cmd> for routing; edit/save
        # need the full raw body below so newlines in the prompt body survive.
        parts = msg.split(None, 2)
        cmd = parts[1] if len(parts) > 1 else "help"

        if cmd == "help":
            return self._help()
        elif cmd == "list":
            return self._list(msg.split())
        elif cmd == "view":
            return self._view(msg.split())
        elif cmd == "edit":
            return self._edit(msg)
        elif cmd == "save":
            return self._save(msg)
        else:
            return f"❌ Unknown subcommand: `{cmd}`\n\n" + self._help()
