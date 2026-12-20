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
and a saved value is never overwritten. Int env fallbacks are applied in memory
only, and only for keys the operator has not saved.

§17.3230 — the engine KEY is no longer one of those env fallbacks: the
pipelines container has no SCAFFOLD_API_KEY (the engine's master key) any more.
Every engine call sends the key the pipelines collect from the engine itself
(``engine_key`` below); a valve ``api_key`` the operator typed by hand is an
explicit override while Open WebUI is one shared workspace.

Lives in ``pipelines/_vendor/`` (not ``pipelines/``) because the pipelines
loader treats every top-level ``pipelines/*.py`` as a pipeline (§17.212).
"""
from __future__ import annotations

import contextlib as _contextlib
import contextvars as _contextvars
import json
import os
import threading as _threading
import time as _time
import urllib.error as _urlerror
import urllib.parse as _urlparse
import urllib.request as _urlrequest

#: §17.3230 — the engine key is deliberately absent: it is collected from the engine (``engine_key``), never read
#: from the environment (the pipelines container has no master key)
ENV_MAP = {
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
            raise RuntimeError(f"[{pipeline_id}] cannot read valves.json: {e}") from e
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


#: §17.3230 — what a refused engine call adds in the chat (every pipeline's 401 sites): plain words, no key
UNAUTHORIZED_HINT = (
    "\n\nThe engine did not accept this Open WebUI connection. Open WebUI collects its own key from the engine by "
    "itself and tries again within 30 seconds, so sending the message again in a minute usually works. If it keeps "
    "happening, the person who runs the engine can open the engine console (Settings, Access, Open WebUI) or run "
    "make doctor to see why."
)


def unauthorized_hint() -> str:
    """The engine answered 401: drop the collected key so the next call collects again at once, and say so in plain
    words."""
    note_unauthorized()
    return UNAUTHORIZED_HINT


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
#: §17.3182 — the OWUI user's display name ("Name <email>", percent-encoded): the engine shows it in its console's
#: People list so the operator can tell accounts apart. Display only — the engine never decides anything from it.
ON_BEHALF_OF_NAME_HEADER = "X-Scaffold-On-Behalf-Of-Name"

_ACTING_FOR: _contextvars.ContextVar = _contextvars.ContextVar("scaffold_on_behalf_of", default=None)
_ACTING_NAME: _contextvars.ContextVar = _contextvars.ContextVar("scaffold_on_behalf_of_name", default=None)


def _owui_user(body=None, user=None):
    candidates = [user]
    if isinstance(body, dict):
        candidates.append(body.get("user"))
    for src in candidates:
        if isinstance(src, dict):
            uid = src.get("id")
            if isinstance(uid, str) and uid.strip():
                return src
    return None


def owui_user_id(body=None, user=None):
    """The OWUI user's id from ``__user__`` or ``body["user"]`` (stripped), else None. The role claim is not read:
    the engine decides the role (a user is never made admin by what OWUI says)."""
    src = _owui_user(body, user)
    return src["id"].strip() if src else None


def owui_user_name(body=None, user=None):
    """§17.3182 — "Name <email>" (or whichever of the two OWUI sent) for the user, percent-encoded so a name in any
    language fits an HTTP header; None when OWUI sent neither."""
    src = _owui_user(body, user) or {}
    name = src.get("name") if isinstance(src.get("name"), str) else ""
    email = src.get("email") if isinstance(src.get("email"), str) else ""
    name, email = name.strip(), email.strip()
    label = f"{name} <{email}>" if name and email and name != email else (name or email)
    if not label:
        return None
    return _urlparse.quote(label[:200], safe=" <>@.-_")


def _bind(uid, name):
    return _ACTING_FOR.set(uid), _ACTING_NAME.set(name if uid else None)


def _unbind(tokens):
    _ACTING_NAME.reset(tokens[1])
    _ACTING_FOR.reset(tokens[0])


def engine_headers(api_key: str) -> dict:
    """THE header set for an engine call: the key, plus the OWUI user the call is for (when one is bound) and, for
    the engine console, that user's display name."""
    headers = {"X-API-Key": api_key}
    uid = _ACTING_FOR.get()
    if uid:
        headers[ON_BEHALF_OF_HEADER] = uid
        name = _ACTING_NAME.get()
        if name:
            headers[ON_BEHALF_OF_NAME_HEADER] = name
    return headers


@_contextlib.contextmanager
def acting_for(body=None, user=None):
    """For a pipe that returns its reply: every engine call inside the block carries the OWUI user. Binds even when
    there is no user (None), so no earlier binding leaks into this call."""
    tokens = _bind(owui_user_id(body, user), owui_user_name(body, user))
    try:
        yield
    finally:
        _unbind(tokens)


def stream_for(body, user, gen):
    """For a pipe that streams its reply: re-bind the OWUI user around every resume of ``gen`` — the pipelines
    server may resume it on another worker thread, where a binding made at call time is not visible."""
    uid, name = owui_user_id(body, user), owui_user_name(body, user)
    try:
        while True:
            tokens = _bind(uid, name)
            try:
                item = next(gen)
            except StopIteration:
                return
            finally:
                _unbind(tokens)
            yield item
    finally:
        tokens = _bind(uid, name)
        try:
            gen.close()   # a client disconnect reaches the pipe's own cleanup, still as this user
        finally:
            _unbind(tokens)


# ---------------------------------------------------------------------------
# §17.3180 — the engine-managed keys. The pipelines COLLECT the key they send from the engine — nobody pastes a key
# into a valve. While Open WebUI is one shared workspace that is the pipelines' OWN engine-managed key (§17.3230 — it
# replaced the engine's master key, which the pipelines no longer hold); when the operator turns on per-person
# workspaces in the engine console, it is the per-user service key. The pipelines authenticate with their own server
# key (PIPELINES_API_KEY, which compose sets from OPENWEBUI_PIPELINES_KEY), never with the engine's master key. The
# answer is cached FRONTDOOR_TTL_S; a 401 from the engine (the key was replaced, revoked or switched) drops the cache
# so the next call collects again at once.
# Fail closed: when nothing can be collected (engine without the route or without a pipelines key, a wrong token, a
# 503) the pipelines send a valve key the operator typed by hand, else no key at all, and the engine refuses them with
# a 401 the chat shows in plain words (UNAUTHORIZED_HINT). A key lives only in this process's memory: never in
# valves.json (a plain file on disk that every Open WebUI admin can read through the valves API) and never printed.
# ---------------------------------------------------------------------------
FRONTDOOR_PATH = "/frontdoor/owui/credential"
FRONTDOOR_TTL_S = 30.0
#: after a failed collection, try again this soon (the last key is kept meanwhile)
FRONTDOOR_RETRY_S = 5.0
_FD_LOCK = _threading.Lock()
_FD = {"at": float("-inf"), "key": "", "mode": ""}


def _fetch_credential(url: str, token: str, timeout: float = 3.0) -> dict:
    """GET the credential route; the decoded answer, or {} when the engine offers none (404: an engine without the
    route, or without a pipelines key; 401: the two pipelines keys differ). Raises on a network error or a 5xx."""
    req = _urlrequest.Request(url, headers={"Authorization": f"Bearer {token}",  # noqa: S310 — the engine URL (http/s)
                                             "Accept": "application/json"})
    try:
        with _urlrequest.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — the configured engine URL (http/s)
            data = json.loads(resp.read().decode() or "{}")
    except _urlerror.HTTPError as exc:
        if exc.code in (401, 403, 404):
            return {}
        raise
    return data if isinstance(data, dict) else {}


def collected(base: str) -> tuple:
    """``(mode, key)`` the engine hands these pipelines: ``("shared", <their own key>)``, ``("per_user", <the per-user
    key>)``, or ``("", "")`` when nothing could be collected. Cached FRONTDOOR_TTL_S."""
    token = os.getenv("PIPELINES_API_KEY", "").strip()
    base = (base or "").rstrip("/")
    if not token or not base.startswith(("http://", "https://")):
        return "", ""
    now = _time.monotonic()
    with _FD_LOCK:
        if now - _FD["at"] < FRONTDOOR_TTL_S:
            return _FD["mode"], _FD["key"]
        try:
            data = _fetch_credential(base + FRONTDOOR_PATH, token)
        except Exception as exc:     # engine unreachable / 5xx: keep what we had, retry soon
            _FD["at"] = now - FRONTDOOR_TTL_S + FRONTDOOR_RETRY_S
            print(f"[scaffold] could not collect the Open WebUI key from the engine ({type(exc).__name__}); "  # noqa: T201
                  "retrying shortly", flush=True)
            return _FD["mode"], _FD["key"]
        mode, key = data.get("mode"), data.get("key")
        if mode not in ("shared", "per_user") or not isinstance(key, str) or not key.strip():
            mode, key = "", ""
        if mode != _FD["mode"]:
            state = {"per_user": "per-person workspaces are ON: using the engine-managed per-user key",
                     "shared": "one shared workspace: using this server's own engine-managed key",
                     "": "NO engine key could be collected: requests go without one until the engine hands one out"}
            print(f"[scaffold] Open WebUI: {state[mode]}", flush=True)  # noqa: T201
        _FD["at"], _FD["mode"], _FD["key"] = now, mode, key.strip()
        return _FD["mode"], _FD["key"]


def frontdoor_key(base: str) -> str:
    """The engine-managed per-user key while per-person workspaces are on, else ""."""
    mode, key = collected(base)
    return key if mode == "per_user" else ""


def key_for(base: str, valve_key: str = "") -> str:
    """THE key an engine call sends (§17.3230). Per-person workspaces on: the per-user key, always (any other key
    naming a user is refused by the engine). One shared workspace: a valve key the operator typed by hand, else the
    pipelines' own collected key. Nothing collected and no valve key: "" (the engine refuses: fail closed). Never the
    environment — the pipelines container has no master key."""
    mode, key = collected(base)
    if mode == "per_user":
        return key
    return (valve_key or "").strip() or key


def note_unauthorized() -> None:
    """The engine answered 401: the collected key may have been replaced or switched off — collect again on the next
    call instead of waiting out the cache."""
    with _FD_LOCK:
        _FD["at"] = float("-inf")


def engine_key(valves) -> str:
    """The key every engine call sends (``key_for``): collected from the engine; a hand-typed valve ``api_key``
    overrides it only while Open WebUI is one shared workspace."""
    return key_for(base_url(valves), getattr(valves, "api_key", "") or "")


def context_thread(target, *, args=(), kwargs=None, daemon=True):
    """A thread that runs ``target`` with the caller's bindings (the OWUI user among them)."""
    ctx = _contextvars.copy_context()
    return _threading.Thread(target=ctx.run, args=(target, *args), kwargs=kwargs or {}, daemon=daemon)


def auth_headers(valves) -> dict:
    return engine_headers(engine_key(valves))


def base_url(valves) -> str:
    return resolved(valves, "orchestrator_url").rstrip("/")
