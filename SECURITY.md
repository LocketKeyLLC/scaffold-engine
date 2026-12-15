# Security Policy

## Supported versions

Only the latest tagged release line and the current `main` branch receive security fixes.

| Version | Supported |
|---|---|
| main | ✅ |
| v1.6.x | ✅ |
| < v1.6 | ❌ |

(`tests/test_security_policy_is_current_17_2845.py` fails when the supported row falls behind the latest tag.)

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Report privately via GitHub: **Security → Report a vulnerability** on this repository (private vulnerability reporting), or email **smokie92188@gmail.com** with `[scaffold-engine security]` in the subject line.

Include what you can: affected endpoint/module, reproduction steps, and impact. You should receive an acknowledgment within 7 days.

## Scope notes

scaffold-engine is designed to run self-hosted on a trusted machine. The orchestrator binds to `127.0.0.1:8000`
by default; every route requires the API key (or a signed-in console credential) except these, by design
(`app/auth.py`):

- `GET /health`, `/`, and the Prometheus metrics path (`/metrics` by default) — read-only, no PII. Without a key,
  `/health` answers only the verdict (`status`, `auth_enabled`, `timestamp`, `detail: "liveness"`); the
  per-dependency `checks` and `warnings` need a valid `X-API-Key` (§17.2940).
- `/ui/*` — the operator console's static assets only; every API call the console makes is authenticated.
- `GET /research/pdf` — a redirect to the requested PDF, key-less so a browser can open it.
- `/auth/login` and `/auth/account/status` — the sign-in flow itself (throttled).
- `GET /setup/runner/local_runner_mcp.py` — the runner helper a target machine fetches with plain `curl`.

### Who can do what, per surface

Every keyed surface resolves its caller through the same check (`app/auth.py` `principal_for_key`): the master key
(`SCAFFOLD_API_KEY`) is the admin principal; with `MULTI_USER_ENABLED=true` a scoped key (`make key-add`) is its
owner with the key's role (`admin` or `user`); a service key (`SERVICE=1`) that sends `X-Scaffold-On-Behalf-Of`
acts as that front-door user (role `user` unless the operator mapped it, §17.2960). A `user` principal sees and
changes only rows it owns (jobs, sessions, decisions, research); admin-only operations answer 403 (§17.810).

| Surface | Credential | Principal | Ownership and admin-only operations |
|---|---|---|---|
| HTTP API (every route not exempt above) | `X-API-Key` | as above | each route owner-scopes its rows (404 for another user's); key management, model roles/connections/undo, engine config and log level, observability, the shared runner and GitHub pushes are admin-only (403) |
| `/v1/*` OpenAI surface (`NATIVE_OPENAI_ENABLED`) | `Authorization: Bearer` or `X-API-Key` | as above (§17.3010) | the chat reaches the engine in-process **as the caller** (its key and On-Behalf-Of user are forwarded), so it gets exactly the HTTP API's answers: a user key lists only its own jobs and is told 403 for admin-only reads such as the engine config |
| `/mcp` Streamable HTTP (`MCP_SERVER_ENABLED`) | `Authorization: Bearer` or `X-API-Key` | as above (§17.3011) | `ideate`, `run_job`, `job_status`, `job_results`, `list_jobs`, `research`, `research_sessions`: owner-scoped (another user's job answers "job not found"; new jobs and sessions are owned by the caller); `rag_query`: the shared corpus, any key; `model_changes`: admin only (MCP tool error for a user key). A tool the server does not list in `app/mcp_server.py` `TOOL_ACCESS` is admin-only |
| stdio MCP (`docker exec -i scaffold-orchestrator python -m app.mcp_server`) | container exec; optional `SCAFFOLD_MCP_KEY` (+ `SCAFFOLD_MCP_ON_BEHALF_OF`) | admin without a key (exec already holds every container credential); with a key, that key's principal — a key that does not authenticate stops the server | same tool rules as `/mcp` |

Surfaces an operator can choose to publish beyond loopback:

- **LAN overlay** (`docker-compose.lan.yml`, and `docker-compose.lan-ui.yml` for Open WebUI): binds the engine
  (and optionally the chat UI) on one LAN address. Docker-published ports bypass ufw, so access is limited to the
  `SCAFFOLD_LAN_ALLOW` clients by the `DOCKER-USER` rules `scripts/scaffold_lan_gate.sh` installs — install the gate
  before enabling the overlay. The exemptions above apply on that address too.
- **ntfy alert receiver** (`scaffold-ntfy`, compose profile `alerts`): published on the LAN (default
  `0.0.0.0:8095`) so a phone can subscribe. It has no login; the topic name is the only access control, so use a
  long random topic. Bind it narrower with `NTFY_BIND` when the phone does not need the whole LAN.
- Simulation and sandbox sidecars (ngspice, Verilator, SymbiYosys, coderunner, rehearsal) are not published; they
  sit on internal Docker networks and exist to isolate untrusted simulator input and drafted code.

Reports that these surfaces are reachable when an operator deliberately exposes them further are configuration
issues, not vulnerabilities. Reports of container escape, SSRF via the research/fetch pipeline, prompt-injection
paths that reach the shell or filesystem, SQL injection, a bypass of the LAN gate, or auth bypass on any route not
listed above are very much in scope.
