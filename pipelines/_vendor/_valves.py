"""§17.2808 — valve bootstrap for the four small pipelines (execution_handler,
gt_browser, dag_viewer, prompt_inspector), one copy instead of four.
§17.2960 — also THE engine-call header set (key + the OWUI user the call is for)
for all five pipelines, scaffold_router included; see the On-Behalf-Of section.

Each pipeline carried its own ``_apply_env_fallbacks``, which at ``__init__``
(when ``self.valves`` still held the class defaults, so ``api_key`` was always
empty) filled the key from ``SCAFFOLD_API_KEY`` and then PERSISTED every field —
the code defaults plus the env key — over ``valves.json``. The pipelines server
reads ``valves.json`` only after ``__init__``, so any value the operator had
set in Admin → Pipelines (a longer ``request_timeout``, ``per_page``, a custom
``orchestrator_url`` or ``api_key``) was silently reset on every restart.

Now nothing here writes ``valves.json`` except seeding a missing or ``{}`` file
from the committed template. The string valves are resolved at CALL time
(``auth_headers`` / ``base_url``) the way ``scaffold_router._auth_headers``
does — valve, else env; env first when ``SCAFFOLD_VALVES_ENV_OVERRIDE`` is on —
so an empty saved key still reaches the engine with the env key and a saved
one is never overwritten. Int env fallbacks are applied in memory only, and
only for keys the operator has not saved.

Lives in ``pipelines/_vendor/`` (not ``pipelines/``) because the pipelines
loader treats every top-level ``pipelines/*.py`` as a pipeline (§17.212).
"""
from __future__ import annotations

import contextlib as _contextlib
import contextvars as _contextvars
import json
import os
import threading as _threading

ENV_MAP = {
    "api_key": "SCAFFOLD_API_KEY",
    "orchestrator_url": "SCAFFOLD_ORCHESTRATOR_URL",
}
ENV_INT_MAP = {
    "request_timeout": "SCAFFOLD_REQUEST_TIMEOUT",
}


def _env_override() -> bool:
    return os.getenv("SCAFFOLD_VALVES_ENV_OVERRIDE", "").strip().lower() in ("1", "true", "yes", "on")


def _paths(pipelines_dir: str, pipeline_id: str) -> tuple[str, str]:
    sub = os.path.join(pipelines_dir, pipeline_id)
    return os.path.join(sub, "valves.json"), os.path.join(sub, "valves.template.json")


def bootstrap_valves(pipelines_dir: str, pipeline_id: str) -> None:
    """Seed ``<id>/valves.json`` from the committed template when it is missing
    or ``{}`` — the only write this module ever makes."""
    live, tmpl = _paths(pipelines_dir, pipeline_id)
    if not os.path.exists(tmpl):
        raise RuntimeError(
            f"[{pipeline_id}] valves.template.json missing at {tmpl!r}; "
            f"the pipeline cannot bootstrap. Verify the ./pipelines volume "
            f"mount in docker-compose.yml is present."
        )
    if os.path.exists(live):
        try:
            with open(live, "r") as f:
                content = f.read().strip()
        except OSError as e:
            raise RuntimeError(f"[{pipeline_id}] cannot read valves.json: {e}")
        if content not in ("", "{}"):
            return
    with open(tmpl, "r") as f:
        tmpl_data = f.read()
    with open(live, "w") as f:
        f.write(tmpl_data)
    print(f"[{pipeline_id}] Seeded valves.json from template.", flush=True)  # noqa: T201


def saved_valves(pipelines_dir: str, pipeline_id: str) -> dict:
    live, _ = _paths(pipelines_dir, pipeline_id)
    try:
        with open(live, "r") as fh:
            saved = json.load(fh)
        return saved if isinstance(saved, dict) else {}
    except Exception:
        return {}


def apply_int_env_fallbacks(pipelines_dir: str, pipeline_id: str, valves) -> None:
    """In memory only: an int valve the operator has NOT saved takes its env value.
    (The server's later merge of valves.json keeps it, since the key is absent.)"""
    saved = saved_valves(pipelines_dir, pipeline_id)
    for valve_name, env_name in ENV_INT_MAP.items():
        if valve_name in saved or not hasattr(valves, valve_name):
            continue
        env_val = os.getenv(env_name, "")
        if not env_val:
            continue
        try:
            setattr(valves, valve_name, int(env_val))
            print(f"[{pipeline_id}] Valve {valve_name!r} from {env_name} (in memory).", flush=True)  # noqa: T201
        except (ValueError, TypeError):
            print(f"[{pipeline_id}] {env_name}={env_val!r} is not an int; ignoring.", flush=True)  # noqa: T201


def api_key_drift(pipelines_dir: str, pipeline_id: str) -> bool:
    """True when the saved api_key and SCAFFOLD_API_KEY are both set and differ
    (and env does not win) — 401 replies then carry a drift hint."""
    saved_key = saved_valves(pipelines_dir, pipeline_id).get("api_key", "")
    env_key = os.getenv("SCAFFOLD_API_KEY", "")
    drift = bool(saved_key and env_key and saved_key != env_key) and not _env_override()
    if drift:
        print(f"[{pipeline_id}] WARNING: api_key in valves.json differs from SCAFFOLD_API_KEY env. "  # noqa: T201
              "Using valves.json value. (Set SCAFFOLD_VALVES_ENV_OVERRIDE=true to make env win.)", flush=True)
    return drift


def resolved(valves, name: str) -> str:
    """A string valve at call time: valve, else env (env first under ENV_OVERRIDE)."""
    current = getattr(valves, name, "") or ""
    env_val = os.getenv(ENV_MAP.get(name, ""), "") if name in ENV_MAP else ""
    if _env_override() and env_val:
        return env_val
    return current or env_val


# ---------------------------------------------------------------------------
# §17.2960 — On-Behalf-Of: every engine call names the OWUI user it is for.
#
# OWUI hands each pipe() call its user (``body["user"]`` = {id, email, name, role} for a pipelines-server pipe;
# ``__user__`` for an OWUI function). Every ``pipe()`` binds that user's id for the duration of the call —
# ``acting_for`` around a returned reply, ``stream_for`` around every step of a streamed one (the server resumes a
# generator on whatever worker thread is free) — and ``engine_headers`` adds it to the key as
# ``X-Scaffold-On-Behalf-Of``. The engine honours it only for a service key (app/modules/on_behalf_of.py).
# Threads a pipe starts get the binding through ``context_thread`` (a plain ``threading.Thread`` would run without
# it, i.e. as the service key itself); a gate test refuses any other thread start under pipelines/.
# ---------------------------------------------------------------------------
ON_BEHALF_OF_HEADER = "X-Scaffold-On-Behalf-Of"

_ACTING_FOR: _contextvars.ContextVar = _contextvars.ContextVar("scaffold_on_behalf_of", default=None)


def owui_user_id(body=None, user=None):
    """The OWUI user's id from ``__user__`` or ``body["user"]`` (stripped), else None. The role claim is not read:
    the engine decides the role (a user is never made admin by what OWUI says)."""
    candidates = [user]
    if isinstance(body, dict):
        candidates.append(body.get("user"))
    for src in candidates:
        if isinstance(src, dict):
            uid = src.get("id")
            if isinstance(uid, str) and uid.strip():
                return uid.strip()
    return None


def engine_headers(api_key: str) -> dict:
    """THE header set for an engine call: the key, plus the OWUI user the call is for (when one is bound)."""
    headers = {"X-API-Key": api_key}
    uid = _ACTING_FOR.get()
    if uid:
        headers[ON_BEHALF_OF_HEADER] = uid
    return headers


@_contextlib.contextmanager
def acting_for(body=None, user=None):
    """For a pipe that returns its reply: every engine call inside the block carries the OWUI user. Binds even when
    there is no user (None), so no earlier binding leaks into this call."""
    token = _ACTING_FOR.set(owui_user_id(body, user))
    try:
        yield
    finally:
        _ACTING_FOR.reset(token)


def stream_for(body, user, gen):
    """For a pipe that streams its reply: re-bind the OWUI user around every resume of ``gen`` — the pipelines
    server may resume it on another worker thread, where a binding made at call time is not visible."""
    uid = owui_user_id(body, user)
    try:
        while True:
            token = _ACTING_FOR.set(uid)
            try:
                item = next(gen)
            except StopIteration:
                return
            finally:
                _ACTING_FOR.reset(token)
            yield item
    finally:
        token = _ACTING_FOR.set(uid)
        try:
            gen.close()   # a client disconnect reaches the pipe's own cleanup, still as this user
        finally:
            _ACTING_FOR.reset(token)


def context_thread(target, *, args=(), kwargs=None, daemon=True):
    """A thread that runs ``target`` with the caller's bindings (the OWUI user among them)."""
    ctx = _contextvars.copy_context()
    return _threading.Thread(target=ctx.run, args=(target, *args), kwargs=kwargs or {}, daemon=daemon)


def auth_headers(valves) -> dict:
    return engine_headers(resolved(valves, "api_key"))


def base_url(valves) -> str:
    return resolved(valves, "orchestrator_url").rstrip("/")
