# Security Policy

## Supported versions

Only the latest tagged release line and the current `main` branch receive security fixes.

| Version | Supported |
|---|---|
| main | ✅ |
| v1.8.x | ✅ |
| < v1.8 | ❌ |

(`tests/test_security_policy_is_current_17_2845.py` fails when the supported row falls behind the latest tag or the version being released, and `scripts/release.py check` refuses a tag this row does not name.)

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
- `/auth/oidc/login`, `/auth/oidc/callback` and `/auth/logout` — the single sign-on flow itself (§17.3020). The two
  OIDC routes answer 404 unless `OIDC_ENABLED=true` and fully configured; logout revokes a session only when the
  request carries that session's `X-CSRF-Token`.
- `GET /setup/runner/local_runner_mcp.py` — the runner helper a target machine fetches with plain `curl`.
- `/frontdoor/owui/credential` — not key-less but outside the `X-API-Key` gate: the Open WebUI pipelines collect
  their engine key here with their OWN key (`OPENWEBUI_PIPELINES_KEY`, as `Authorization: Bearer`, compared in
  constant time; a wrong one is an `auth.failure` audit event). Answers 404 when no such key is configured; otherwise
  the engine-managed per-user key while per-person Open WebUI workspaces are on (§17.3180) and, while they are off,
  the pipelines' own engine-managed shared key (§17.3230) — never the master key. `Cache-Control: no-store`.

### Who can do what, per surface

Every keyed surface resolves its caller through the same check (`app/auth.py` `principal_for_key`): the master key
(`SCAFFOLD_API_KEY`) is the admin principal; with `MULTI_USER_ENABLED=true` a scoped key (`make key-add`) is its
owner with the key's role (`admin` or `user`); a service key (`SERVICE=1`) that sends `X-Scaffold-On-Behalf-Of`
acts as that front-door user (role `user` unless the operator mapped it, §17.2960). A `user` principal sees and
changes only rows it owns (jobs, sessions, decisions, research); admin-only operations answer 403 (§17.810).
§17.3181 — while per-person Open WebUI workspaces are on (console: Settings › Access › Open WebUI), the
engine-managed Open WebUI service key is accepted even with `MULTI_USER_ENABLED=false`, and a request that names a
front-door user with any key that may not act for users (the master key included) is refused with 403 instead of
being served as that key: the pipelines falling back to the master key can never make an Open WebUI user the admin.
§17.3230 — while per-person workspaces are off, the pipelines use their own engine-managed key
(`api_keys.managed = 'owui-shared'`, role admin because shared mode means every Open WebUI user is the operator, never
`acts_for_users`, which the database also refuses). It is accepted with `MULTI_USER_ENABLED=false`, revocable on its
own (Settings › Access › Keys, or *Replace Open WebUI's key* in Settings › Access › Open WebUI), revoked when
per-person workspaces go on, and like the master key it is refused with 403 when it names a user while they are on.

| Surface | Credential | Principal | Ownership and admin-only operations |
|---|---|---|---|
| HTTP API (every route not exempt above) | `X-API-Key`, or an SSO session cookie (below) | as above | each route owner-scopes its rows (404 for another user's); key management, model roles/connections/undo, engine config and log level, observability, the shared runner and GitHub pushes are admin-only (403) |
| `/v1/*` OpenAI surface (`NATIVE_OPENAI_ENABLED`) | `Authorization: Bearer` or `X-API-Key` | as above (§17.3010) | the chat reaches the engine in-process **as the caller** (its key and On-Behalf-Of user are forwarded), so it gets exactly the HTTP API's answers: a user key lists only its own jobs and is told 403 for admin-only reads such as the engine config |
| `/mcp` Streamable HTTP (`MCP_SERVER_ENABLED`) | `Authorization: Bearer` or `X-API-Key` | as above (§17.3011) | `ideate`, `run_job`, `job_status`, `job_results`, `list_jobs`, `research`, `research_sessions`: owner-scoped (another user's job answers "job not found"; new jobs and sessions are owned by the caller); `rag_query`: the shared corpus, any key; `model_changes`: admin only (MCP tool error for a user key). A tool the server does not list in `app/mcp_server.py` `TOOL_ACCESS` is admin-only |
| stdio MCP (`docker exec -i scaffold-orchestrator python -m app.mcp_server`) | container exec; optional `SCAFFOLD_MCP_KEY` (+ `SCAFFOLD_MCP_ON_BEHALF_OF`) | admin without a key (exec already holds every container credential); with a key, that key's principal — a key that does not authenticate stops the server | same tool rules as `/mcp` |

### Phoenix trace viewer (§17.3070)

Phoenix (`observability` profile) is published on `127.0.0.1:6006` and reached by the orchestrator over the
internal `ai-network`. Its authentication is off unless `.env` sets `PHOENIX_SECRET` (or `PHOENIX_ENABLE_AUTH=true`);
with it off, anything that can reach the port (a local process, any container on `ai-network`) can read every trace,
which includes prompts and model answers. With it on, the viewer needs a login, and span export needs a SYSTEM API
key (`make phoenix-key`) that the orchestrator sends as `Authorization: Bearer` from `PHOENIX_API_KEY` (a secret
setting: masked in `/config` and never logged). `PHOENIX_SECRET` signs Phoenix's tokens and encrypts the credentials
it stores; `PHOENIX_ADMIN_PASSWORD` is only the admin's bootstrap password. Host scripts read these values from the
environment or `.env` as text and send them as request headers or bodies, never on a command line.

### Open WebUI pipelines server (§17.3200)

The pipelines container (`owui` profile, `open-webui-pipelines`) is published on `127.0.0.1:9099` and reachable from
every container on `ai-network`. The pinned upstream server checks its key only on some routes; its valves read,
valves spec, valves update, filter inlet/outlet and chat-completions routes (and their `/v1/` twins) answered without
one, so anything on the network could read the valves (including an engine `api_key` stored there), point the
pipelines at another engine, or chat as the pipelines' engine key. The container's entrypoint is now
`scripts/pipelines_launch.py` (mounted read-only, outside the writable `pipelines/` tree): it serves the unchanged
upstream app behind a gate that requires `Authorization: Bearer <OPENWEBUI_PIPELINES_KEY>` (constant-time compare) on
every HTTP and websocket request except `GET /` (a static `{"status": true}`, the container health check), and it
refuses to start when the key is empty, shorter than 16 characters or upstream's public default. Open WebUI already
sends the key on every call it makes to the pipelines. `make doctor` and the deploy smoke test check that a valves
read without the key, or with a wrong one, is refused and that one with the key works
(`scripts/pipelines_auth_check.sh`; the key goes to curl on stdin and is never printed).

**No master key in the pipelines (§17.3230–3233).** The pipelines container used to hold the engine's master key
twice: as `SCAFFOLD_API_KEY` in its environment and as `api_key` in every `pipelines/<name>/valves.json` (readable by
anyone holding the pipelines key and by every Open WebUI admin in Admin › Pipelines). A compromise of either was full
engine admin, revocable only by rotating the master key everywhere. Now compose gives the pipelines no
`SCAFFOLD_API_KEY` (a test refuses it), the pipelines never read it from their environment (an AST gate over
`pipelines/`), and they send only the key they collect from `/frontdoor/owui/credential`: their own revocable
engine-managed key, or the per-user key. A valve `api_key` the operator typed by hand still overrides it in shared
mode. Nothing collected means no key at all, so the engine answers 401 and the chat says what to do (fail closed).
`make deploy` and `make sync-api-key` blank a saved `api_key` equal to the master key on the host
(`scripts/pipelines_valves_scrub.py`: SHA-256 compare, a 0600 backup first, a different key kept); rotating the master
key no longer touches the pipelines. `make doctor` and the deploy smoke test (`scripts/pipelines_key_check.sh`) fail
when the pipelines' environment has `SCAFFOLD_API_KEY` or a valves file still holds the master key, and check that
the engine holds the pipelines' own key; the smoke test also collects it from inside the container and asks the
engine who it is. No key, digest or fingerprint is printed.

### Single sign-on (OpenID Connect, §17.3020)

Off by default; with SSO off no cookie is read and the behaviour above is unchanged. With `OIDC_ENABLED=true` the
console offers "Sign in with <provider>" (any standards-compliant provider: Authentik, Keycloak, Google, Entra):

- **Flow.** Authorization Code with PKCE (S256) as a confidential client; endpoints and signing keys come from the
  issuer's `/.well-known/openid-configuration`, whose `issuer` must equal `OIDC_ISSUER` exactly. `state` is bound to
  the browser by a short-lived HttpOnly cookie and is single-use (a replayed callback is refused); the `nonce` is
  checked in the id_token.
- **id_token.** Asymmetric signatures only (RS*/PS*/ES* — never `none`, never an HMAC keyed with the client secret),
  verified against the provider's JWKS with one refetch for an unknown `kid` (key rotation, rate-limited); `iss`,
  `aud` (and `azp` for a multi-audience token), `exp`/`iat` with 60 s leeway and `nonce` must all match.
- **Who the login is.** The (issuer, subject) pair — never the e-mail — maps to a principal in `sso_principals`. A
  first login is role `user` with its own derived identity (`sso:<issuer tag>/<sub>`): it sees only its own rows.
  Admin comes only from the operator (`make sso-map SUB=<sub> ROLE=admin`, which always wins) or from the optional
  allow-list `OIDC_ADMIN_CLAIM`/`OIDC_ADMIN_VALUES`, read from the signed id_token only. Roles are resolved on every
  request, so a mapping change or `make sso-revoke` applies to live sessions at once.
- **Session.** A random token in an HttpOnly, `SameSite=Lax` cookie (`Secure` when `OIDC_REDIRECT_URI` is https);
  the database keeps only its SHA-256. It ends after `OIDC_SESSION_IDLE_MINUTES` without a request (default 30),
  `OIDC_SESSION_MAX_HOURS` after login (default 12), at logout, or at `make sso-revoke`.
- **CSRF.** A cookie-authenticated unsafe request (anything but GET/HEAD/OPTIONS) must carry `X-CSRF-Token` equal to
  the session's CSRF token (handed to the console in the readable `scaffold_csrf` cookie) or it is refused with 403.
  A presented API key always decides on its own: a key-authenticated request is never cookie-authenticated.
- **Every surface.** The session resolves through the same `app/auth.py` `authenticate_request` as a key, so the HTTP
  API, `/v1/*` (whose in-process loopback forwards the caller's session) and the `/mcp` guard all accept it with the
  same owner scoping and admin gates.

Surfaces an operator can choose to publish beyond loopback:

- **LAN overlay** (`docker-compose.lan.yml`, and `docker-compose.lan-ui.yml` for Open WebUI): publishes the engine
  (and optionally the chat UI) on the host's network interfaces (`SCAFFOLD_LAN_BIND`, default `0.0.0.0`; §17.3160 —
  no single address, so a DHCP change cannot break the bind). Docker-published ports bypass ufw, so access is
  limited by the `DOCKER-USER` rules `scripts/scaffold_lan_gate.sh` installs (root, before `docker.service`): they
  match the published PORT of a Docker-DNATed connection, RETURN Docker's own bridges and the allowed devices, and
  DROP everyone else. Who is allowed comes from `access.json` (Settings › Network, admin-only and audited; the
  legacy `SCAFFOLD_LAN_ALLOW` is migrated into it), validated strictly by `app/modules/lan_access.py` before the
  engine writes it AND before root builds a rule from it (private IPv4 only, at most a /16, no unknown keys; an
  invalid file keeps the previous rules, or closes the gate at boot). `scaffold-lan-gate.path` re-applies on change.
  `scripts/lan_setup.sh on` installs all of it with one explained password prompt. The exemptions above apply on
  that port too.
- **ntfy alert receiver** (`scaffold-ntfy`, compose profile `alerts`): published on the LAN (default
  `0.0.0.0:8095`) so a phone can subscribe. It has no login; the topic name is the only access control, so use a
  long random topic. Bind it narrower with `NTFY_BIND` when the phone does not need the whole LAN.
- Simulation and sandbox sidecars (ngspice, Verilator, SymbiYosys, coderunner, rehearsal) are not published; they
  sit on internal Docker networks and exist to isolate untrusted simulator input and drafted code.

Reports that these surfaces are reachable when an operator deliberately exposes them further are configuration
issues, not vulnerabilities. Reports of container escape, SSRF via the research/fetch pipeline, prompt-injection
paths that reach the shell or filesystem, SQL injection, a bypass of the LAN gate, or auth bypass on any route not
listed above are very much in scope.
