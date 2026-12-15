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
