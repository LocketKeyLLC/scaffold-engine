# Scaffold Engine — User Guide

This guide is organized around **what you're trying to do**, not "every command in alphabetical order." Find the scenario that matches what's in your head, follow it end-to-end, and you'll see the relevant commands in context.

For setup, install, and your literal first run, see [README.md](./README.md). For architecture, internals, and reference docs, see [OVERVIEW.md](./OVERVIEW.md). The glossary at the bottom of OVERVIEW covers every project term.

> **Where you type things.** The engine has three equivalent surfaces:
> 1. **The native operator UI at `http://localhost:8000/ui`** — the front door (see the next section).
> 2. **Open WebUI** at `http://localhost:3000` with the `scaffold_router` model selected — the optional chat front-end (`COMPOSE_PROFILES=owui`). The chat-transcript examples below were written against it; the same slash-commands work in the native UI's Chat view.
> 3. **The `scaffold` CLI + Python SDK** — equivalents listed at the end of each scenario.

---

## The native operator UI (`/ui`)

`http://localhost:8000/ui` is the engine's own zero-dependency web app — sign in with your `SCAFFOLD_API_KEY` (scoped keys work in multi-user mode; the header shows who you're signed in as). Everything the engine can do has a view:

| View | What it's for |
|---|---|
| **New** | Compose an idea (domain picker, quick-mode toggle) and launch it. |
| **Dashboard** | Every job with live status, progress and ETA chips. |
| **Approvals** | Review a refined brief → approve → plan (with an auto-run toggle). |
| **Plan / DAG** | The execution graph: edit, insert, reorder, retry or skip nodes. |
| **Theater** | Watch a run stream node-by-node (SSE) with a progress bar. |
| **Output / Compare / Library** | Compiled deliverables, side-by-side compare, GT corpus + artifacts. |
| **Chat** | The native chat surface (the `/v1` OpenAI-compatible endpoint) — slash-commands included. |
| **Assist** | Hands-on walkthroughs on a job's **Run** tab (the Follow view): the plan as a rail on the left, the conversation on the right. Paste what your terminal printed and the engine judges it — closes the step and walks you into the next, or says what's still missing. **✓ Done → next step** is the one button; everything else (Back, Re-show, Verify state, Fix error, Skip, Park, Add a step, hand-offs, Pause) is under **⋯**, and the **? Help** panel explains each. See [Scenario D](#scenario-d--i-want-to-walk-through-a-project-myself-with-the-system-as-co-pilot). |
| **Research** | Launch and watch research sessions; per-session stats + summary. |
| **Models** | Per-role model table with provenance (override/env/default), set/reset, and live probes. |
| **Knowledge** | RAG search with honesty flags (below-threshold, degraded, keyword fallback). |
| **Settings / Schedules / Traces / Alerts / Costs** | Effective config, scheduled research, LLM traces, system alerts, spend rollups. |

First run lands on the **"Connect your models" wizard**: probe your Ollama daemon, pick Local-only / Ollama Cloud (tuned) / per-role custom, test each role, apply, and check the health board — no file edits.

### Single sign-on (OpenID Connect)

The console can also sign people in through your identity provider — any standards-compliant OpenID Connect
provider (Authentik, Keycloak, Google, Entra ID). It is off by default; API keys keep working exactly as before
whether it is on or off. With it on, the sign-in card shows **Sign in with <provider>**.

**What a login gets.** A person is identified by the provider's subject (`sub`), never by e-mail. Their first login
makes them a `user`: they see and change only their own jobs, sessions and research. Admin comes only from you:
`make sso-map SUB=<sub> ROLE=admin`, or an allow-list you set (`OIDC_ADMIN_CLAIM` + `OIDC_ADMIN_VALUES`, read from the
provider's signed token). A session ends after 30 idle minutes, 12 hours after login, or at **Sign out**.

**1. Register the engine at the provider** (callback: `<engine URL>/auth/oidc/callback`, e.g.
`https://<engine-host>/auth/oidc/callback`; use https whenever the engine is reached over the network).

*Authentik* — Applications → Providers → Create → **OAuth2/OpenID Provider**:
- Client type **Confidential**; Redirect URIs: the callback above (Strict).
- **Signing Key: pick a certificate** (e.g. the self-signed one). Without one Authentik signs with the client secret
  (HS256), which the engine refuses.
- Scopes: `openid`, `profile`, `email` (the defaults). Authentik's `profile` scope carries a `groups` claim.
- Create an Application with this provider; its slug gives the issuer:
  `https://<authentik-host>/application/o/<slug>/` (with the trailing slash — copy it from the provider's
  "OpenID Configuration Issuer" field).

*Keycloak* — your realm → Clients → Create client:
- Client type **OpenID Connect**, a Client ID; **Client authentication ON** (confidential), **Standard flow** on.
- Valid redirect URIs: the callback above. (Advanced → PKCE method **S256** may be set; the engine always sends it.)
- Credentials tab → copy the client secret. Issuer: `https://<keycloak-host>/realms/<realm>`.
- For an admin group: Client scopes → `<client>-dedicated` → Add mapper → **Group Membership**, token claim name
  `groups`, Full group path off, **Add to ID token on**.

**2. Tell the engine** (`.env`, then `make restart` — the engine reads settings at start):

```
OIDC_ENABLED=true
OIDC_ISSUER=https://<keycloak-host>/realms/<realm>
OIDC_CLIENT_ID=scaffold-engine
OIDC_CLIENT_SECRET=<the secret from the provider>
OIDC_REDIRECT_URI=https://<engine-host>/auth/oidc/callback
OIDC_PROVIDER_NAME=Keycloak
# optional: members of this group sign in as admin (read from the signed id_token only)
# OIDC_ADMIN_CLAIM=groups
# OIDC_ADMIN_VALUES=engine-admins
```

All four of issuer, client id, secret and redirect URI are required; if one is missing SSO stays off and the engine
log says `sso_disabled_incomplete_config` with the missing names. Google: issuer `https://accounts.google.com`.
Entra ID: issuer `https://login.microsoftonline.com/<tenant id>/v2.0`.

**3. Sign in once, then make yourself admin:**

```
make sso-users                       # every subject that has signed in, its role and live sessions
make sso-map SUB=<your sub> ROLE=admin [IDENTITY=admin]   # IDENTITY=admin shares the master key's jobs
make sso-revoke SUB=<sub>            # end every session of a person now
```

A mapping applies to sessions already open. If a sign-in fails, the card names the reason and the engine log has a
`sso_login_refused` line with the detail (`bad_state` = started in another browser or expired; `expired` = check the
clock; `discovery` = the issuer URL does not match the provider's own).

---

## Sharing the engine with other people (no files to edit)

Everything in this section is done in the engine's own web app (`/ui`), signed in as the admin. Nothing needs a
terminal, a `.env` edit or a key pasted anywhere.

### Give each Open WebUI user their own private workspace

If people in your household or team chat with the engine through Open WebUI, they all use the engine **as you** at
first: they can see and change every job, setting and research run. To give each of them their own space:

1. Open **Settings › Access › Open WebUI**.
2. Press **Give each Open WebUI user their own private workspace**, then **Turn on**.
3. Wait about half a minute. The page says when Open WebUI has picked up its new connection key. There is nothing
   to paste: the engine makes the key and Open WebUI collects it by itself.
4. Send one message in Open WebUI from **your own** account. It now appears in the list on the same page. Press
   **This is me** next to it, so you keep your admin view (and your own jobs) in Open WebUI.

What each person sees once it is on:

- Only the jobs, research and chats they started themselves. They do not see yours or each other's.
- They cannot change engine settings, models or other people's work.
- Their use counts against the limits under **Quotas** (below).
- The People tab shows each of them by the name Open WebUI gives them.

To undo it, press **Go back to one shared workspace**. Everyone uses the engine as you again. Their workspaces are
kept, so if you switch on again they get the same workspaces back. **Replace the connection key** makes a new key
whenever you want, and Open WebUI picks it up by itself. A reply that is being written at that moment may need to be
sent again.

If the page says Open WebUI **cannot connect**, follow the sentence it shows. Usually that means running the update
once (`make deploy`). Until then, Open WebUI users see a message asking them to contact you. They are never given
your admin rights by mistake.

### Limits for each person (Quotas)

Everyone who is not an admin has limits, so one person cannot use up the whole machine or your cloud budget. The
built-in limits for each person are:

| Limit | Built-in value | Why |
|---|---|---|
| Job runs at once | 1 | A running job keeps the engine busy and makes dozens of model calls |
| New jobs per day | 10 | Enough for real work; stops a runaway loop |
| Research runs per day | 5 | A deep research run can take over an hour of model calls |
| AI model spend per day | $1.00 | Counts only models that have a price set |
| AI model spend per month | $10.00 | The same, per calendar month |

Admins (you) have no limits. To change the limits for everyone, open **Settings › Access › Quotas** and press
**Change defaults**. To give one person more or less, use **Add override** on the same page. 0 means no limit.

When someone reaches a limit, the engine does not start the new job or research run. They see a plain message such
as *"You have used 10 of your 10 new jobs for today. It resets at 00:00 UTC on 19 Dec (in about 3 hours). If you
need more, ask the person who runs this engine to raise your limit."* Work that is already running is never stopped.
Daily limits reset at midnight UTC and monthly ones on the 1st. Each person can see their own use under
**Settings › Usage**.

### The tracing UI is protected

Phoenix, the optional trace viewer (shown under **Settings › Traces**), shows every prompt and answer, so it asks
for a sign-in. A new install sets this up by itself. On an existing install, the next update (`make deploy`) turns it
on. **Settings › Traces** says whether it is protected. Sign in at the address it shows, on the engine's own
computer, as `admin@localhost`. To see the password, press **Show the Phoenix password** there. It is shown once
and is not saved in your browser, and the audit log notes that it was shown.

---

## Guided mode & the core commands

The chat starts in **guided mode**: a small set of core commands is active, and the ~45 power commands are tucked behind a one-line toggle so a new user isn't overwhelmed.

**Core commands** (always available):

| Command | What it does |
|---|---|
| `/go` | Turn the chat into a plan and launch. |
| `/idea <text>` | Skip the chat — send an idea straight to Phase 1. |
| `/confirm <id>` | Approve a refined idea → research + plan. |
| `/execute <id>` / `/assist <id>` | After planning, run the plan autonomously, or walk it yourself with the engine guiding. |
| `/here` | **Where am I?** Everything in progress + the next step for each. |
| `/next` | The single highest-priority next step. |
| `/resume` | Jump back into whatever you were doing — no ID needed. |
| `/results [id]` | Output, live progress, or failure detail. |
| `/cancel [id]` | Stop a running job. |
| `/help` | The core list (the full reference once advanced is on). |

**Unlock everything** with **`/advanced on`** (it persists across restarts): `/research`, `/jobs`, `/model`, `/schedule`, `/rag`, `/config`, `/cost`, `/logs`, and more. `/advanced off` returns to guided. Typing a power command while guided gives a one-line "type `/advanced on`" hint, not an error.

> **You rarely need a job ID.** `/here`, `/next`, `/resume`, `/results`, and `/cancel` all default to your most recent job. IDs are an optional override for when you're juggling several.

> **Multi-part builds.** A big "build me a whole homelab" request can fan out into an *umbrella* job whose components run automatically. `/assist` on an umbrella tells you so and points you at `/results` to watch — the assistable work lives in the component jobs, not the umbrella.

---

## Table of contents

1. [How a project flows through the system](#how-a-project-flows-through-the-system)
2. [Job statuses you'll see](#job-statuses-youll-see)
3. **Scenarios:**
   - [A. I have an idea and want it built](#scenario-a--i-have-an-idea-and-want-it-built)
   - [B. I want the system to research a topic](#scenario-b--i-want-the-system-to-research-a-topic)
   - [C. I want to ingest a specific source (URL, GitHub repo, OpenAPI spec, PDF)](#scenario-c--i-want-to-ingest-a-specific-source)
   - [D. I want to walk through a project myself, with the system as co-pilot](#scenario-d--i-want-to-walk-through-a-project-myself-with-the-system-as-co-pilot)
   - [E. I want a research job to run on a schedule](#scenario-e--i-want-a-research-job-to-run-on-a-schedule)
   - [F. I want to run a finished job again with new values (workflow templates)](#scenario-f--i-want-to-run-a-finished-job-again-with-new-values-workflow-templates)
4. [Using the engine from your phone and other devices](#using-the-engine-from-your-phone-and-other-devices)
4. [Programmatic access — Python SDK + CLI](#programmatic-access--python-sdk--cli)
5. [Configuration — `.env`, model overrides, pipeline valves](#configuration--env-model-overrides-pipeline-valves)
6. [Manage saved work — jobs, research sessions, schedules](#manage-saved-work)
7. [Embedder portability — when (and how) to reindex](#embedder-portability--when-and-how-to-reindex)
8. [Deploying an update — `make deploy`](#deploying-an-update--make-deploy)
9. [Troubleshooting](#troubleshooting)
10. [Where everything lives](#where-everything-lives)

---

## How a project flows through the system

```
You describe an idea  ─▶  Triage assistant asks scoping questions
                         (just chat normally; no slash commands needed)
                                       │
                                       ▼
You type /go             System refines the idea + checks feasibility
                                  (Phase 1; ~2–9 minutes)
                                       │
                                       ▼
                          ⏸  HALT at confirmation gate
                          Read the plan; type /confirm <job_id>
                                       │
                                       ▼
                          System runs Phase 2 + DAG:
                          research → ingest → plan
                                       │
                                       ▼
                          ⏸  HALT — how do you want to run it?
                          /execute (autonomous)  or  /assist (you drive)
                                       │
                                       ▼
                          Execution → compile  (~10–60 minutes total)
                                       │
                                       ▼
                          Final compiled output appears in chat
```

**Two pause points.** (1) The confirmation gate after refining, and (2) the run-mode choice after planning — the system always asks whether to run autonomously (`/execute`) or walk it yourself (`/assist`), with a recommendation based on the plan. Everything else auto-chains.

**`/idea <text>` is a fast path.** If you already know exactly what you want and don't need triage chat, type `/idea Your full description here` instead of just chatting + `/go`.

---

## Job statuses you'll see

Every project (we call them "jobs" internally) moves through this state machine. The chat surfaces the current status in `/status` and `/results <job_id>` responses; the Python SDK exposes it as the `status` field on every job dict.

| Status | What it means | Typical duration | What you can do |
|---|---|---|---|
| `pending` | Just created; refinement hasn't started yet | <5 sec | Wait |
| `refining` | LLM is producing the structured brief | 1–3 min | Wait |
| `awaiting_confirmation` | Brief is done; system is waiting on your `/confirm` | unbounded | `/confirm <job_id>` to proceed, or `/jobs delete <job_id>` to abandon |
| `researching` | Phase 2 — searching, fetching, distilling, ingesting | 10–25 min | Wait. Watch progress with `/results <job_id>` |
| `planning` | Generating the DAG | 7–9 min | Wait |
| `executing`, `running` | Running DAG nodes in dependency order | 10–60+ min | Wait. `/skip <job_id> <node_key>` if a node is stuck |
| `completed` | Final output is in the job record | terminal | `/results <job_id>` to read it |
| `failed`, `blocked` | A node failed verification 3 times, or some other unrecoverable error | terminal | `/results <job_id>` shows next-step retry/skip commands |
| `cancelled` | Job was abandoned (manually or by the reaper) | terminal | `/jobs delete <job_id>` to remove |
| `assisted_executing`, `assisted_running`, `assisted_paused` | Job is being walked through by you in Assist Mode (scenario D) | varies | See scenario D for the assist-mode commands |

The `next_actions` machinery (delivered in audit item 10) means **every status carries its own list of valid next-step commands** — both `/results <job_id>` and the SDK's `client.jobs.status(id)` return them with placeholders pre-filled.

---

## Scenario A — I have an idea and want it built

This is the most common path. You describe what you want; the system builds it.

### A.1 The path you'll take

1. Open `http://localhost:3000` in a browser. Make sure the model selector at the top shows `scaffold_router` (or any name containing "scaffold").
2. Type your idea as a normal chat message. For your first run, keep it small and self-contained — for example:
   > Build a Python script that watches a folder and gzips any file older than 7 days.
3. The triage assistant replies with scoping questions. Answer them in plain English. The triage maintains a 4-section view (scope so far / options / gaps / its recommendation), so you can always tell where the conversation stands.
4. Once scope is locked, type `/go`. The system runs Phase 1 (idea refinement + feasibility) and **halts at the confirmation gate**. You'll see a refined brief and a job ID like `a4f2c891-1234-...`.
5. Read the brief. If it matches what you want, type `/confirm a4f2c891-1234-...`. Optional: append free-text feedback to tweak the plan before continuing — `/confirm a4f2c891-1234-... please use bash instead of python`.
6. The system auto-chains research → DAG → execute. Progress streams to the chat.
7. When the job hits status `completed`, the final output appears in the chat. Re-fetch any time with `/results <job_id>`.

### A.2 Skipping the triage chat

If you already know exactly what you want, use `/idea` instead:

> `/idea Build a Python script that watches a folder and gzips any file older than 7 days.`

This jumps straight to Phase 1 — no triage conversation. Same `/confirm` flow afterward.

### A.3 What can go wrong, and what to do

| Symptom | What's happening | Fix |
|---|---|---|
| `/confirm` command does nothing | The job isn't in `awaiting_confirmation` | Run `/results <job_id>` — it'll tell you the actual state and the right next command |
| A node fails after three retries | Job moves to `blocked`. Common cause: an LLM verifier rejected the output 3× | `/results <job_id>` shows a `/exec retry <job_id> <node_key>` line ready to copy. Or `/skip <job_id> <node_key>` to abandon that node and let downstream proceed |
| Whole job is `failed` and nothing is retryable | An upstream phase (research / planning) hit an unrecoverable error | `/results <job_id>` shows the error summary; the suggested next step is usually `/jobs delete <job_id>` and re-running with a tighter prompt |
| Phase 2 (research) takes a very long time | This is normal — 10–25 min on CPU is the baseline. Use `/results` to confirm work is happening | If it's stalled (no progress in container logs for 30+ min), the reaper will eventually mark it `cancelled`; you'll need to re-run |

### A.4 Equivalents in the CLI and SDK

```bash
# CLI:
scaffold ideate "Build a Python script that watches a folder and gzips files older than 7 days"
# (prints job_id; copy it)
scaffold confirm <job_id>
scaffold jobs status <job_id>     # progress + next_actions list
```

```python
# SDK:
from scaffold_client import Client

with Client("http://localhost:8000", api_key="...") as c:
    job = c.ideate("Build a Python script that watches a folder and gzips files older than 7 days")
    job_id = job["job_id"]
    c.confirm(job_id)
    while True:
        s = c.jobs.status(job_id)
        if s["job_status"] == "completed":
            print(s["compiled_output"])
            break
```

For SSE-streamed execution with live progress events, use `AsyncClient.aiter_execute_all(job_id)` — the SDK README has a full streaming example.

---

## Scenario B — I want the system to research a topic

Sometimes you don't want a project — you just want the knowledge base to learn about something so future projects can ground in that content. Use `/research`.

### B.1 The path

In chat:

> `/research kubernetes pod lifecycle --depth medium`

The system decomposes the topic into queries, runs them through SearXNG, fetches each result page (trafilatura extraction), distills facts via LLM, and ingests them into the Milvus knowledge base.

**Depth flag:**
- `--depth shallow` — 1 iteration. Fastest (~20 min on CPU). Good for narrow topics.
- `--depth medium` — 2 iterations. Default. Most balanced.
- `--depth deep` — 4 iterations. Most thorough; can take 60–90 min.

### B.2 Watching progress

The chat receives SSE events as research happens:

```
🔍 Decomposing "kubernetes pod lifecycle" → 6 queries
🔎 Searching: pod lifecycle phases (12 results)
📄 Fetching 8 of 12 pages…
✨ Extracted 14 facts
💾 Ingested 11 (3 deduplicated)
🔁 Iteration 2 of 2 — gap analysis: needs more on "init containers"
…
✅ Research complete — 27 entries added to the knowledge base
```

If the agent gets stuck on ambiguity (it can't tell if you mean Python's `requests` or the JS `requests` library, say), it pauses and asks:

```
⏸ Research paused — clarification needed
Question: Did you mean kubernetes "pods" or generic Linux processes?
Reply with: /research/reply <session_id> <your answer>
```

Reply with what you meant; the agent resumes from that exact iteration.

### B.3 Querying what was learned

After research finishes, you can interrogate the knowledge base directly:

> `/rag pod lifecycle phases`

Returns the top matches with scores. RAG retrieval also runs automatically during DAG execution — every code-gen or analysis node pulls relevant entries as upstream context.

### B.4 What can go wrong

| Symptom | Fix |
|---|---|
| `Research already in progress` | An orphaned session — the reaper clears it within 30 min, or `/research/list` to find it and `/research/delete` it |
| Agent never converges (keeps gap-analyzing) | Cap with `--depth shallow` next time; or kill the session via `/research/delete <session_id>` |
| SearXNG returns no results | Either `searxng` container is down (`docker ps`), or the query happens to not match anything indexed. Reword |

---

## Scenario C — I want to ingest a specific source

Skip the search step entirely when you already know the source. Four direct-ingest modes:

### C.1 A single web page

> `/research https://en.wikipedia.org/wiki/Transformer_(machine_learning_model)`

Just fetches that one page, runs trafilatura extraction, distills, ingests. ~3–8 min. No search, no decomposition.

### C.2 A GitHub repository

> `/research github:anthropics/anthropic-sdk-python`

Fetches the README, top-level Markdown files, anything in `docs/**/*.md`, and Python module docstrings. Caps at 50 files (configurable via `GITHUB_MAX_FILES` in `.env`). Faster than topic mode (~1–5 min) since there's no LLM distillation step — the docs are already structured.

If you need authenticated access (private repos or higher rate limits), set `GITHUB_TOKEN` in `.env` and `make restart`.

### C.3 An OpenAPI/Swagger specification

> `/research openapi:https://petstore3.swagger.io/api/v3/openapi.json`

Fetches the spec, validates it, flattens to one knowledge base entry per endpoint (with summary, parameters, response schema). Caps at 200 endpoints.

This is particularly useful for grounding code-generation tasks in a target API — every entry has the endpoint URL, method, and full schema, so the LLM gets typed context.

### C.4 A PDF document

PDFs are uploaded via the orchestrator's HTTP endpoint, not chat (the chat path doesn't support file uploads cleanly).

```bash
curl -F file=@spec.pdf -H "X-API-Key: $SCAFFOLD_API_KEY" http://localhost:8000/research/pdf
```

Or use the operator UI: **Knowledge → Research → Ingest PDF** (`http://localhost:8000/research/pdf` redirects there). Either way, the response streams SSE events through to the caller.

The extractor defaults to `auto`: tries `pypdf` first, falls back to `pdfplumber` if pypdf returns empty (scanned PDFs typically need plumber). Pin one explicitly with `?extractor=pypdf` or `?extractor=plumber` in the URL.

### C.5 Routine maintenance — wipe knowledge base entries

Knowledge base entries don't auto-expire by default; they have TTLs by source type (see OVERVIEW §12.3 for the policy). The staleness sweeper (`app/utils/staleness.py`) runs as part of the cleanup loop and removes entries past their TTL. To force-remove a session and its entries:

```
/research/delete <session_id>
```

then to permanently delete:

```
/research/delete <session_id> confirm
```

(within 5 minutes of the preview).

---

## Scenario D — I want to walk through a project myself, with the system as co-pilot

Sometimes you don't want autonomous execution — you want to drive each step yourself with the engine as a smart co-pilot. **Assist Mode** runs the same DAG as autonomous execute, but each node waits on you to provide the output (your text, command output, file diff, screenshot — anything captured as evidence). Subsequent nodes pick up your output as their upstream context, exactly as autonomous nodes would.

### D.1 Promoting a job into Assist Mode

After `/confirm` produces a DAG (job is in `planning` or `executing`), promote it:

> `/assist <job_id>`

The job moves to `assisted_executing`. The system replies with an `assist_session_id` and renders the first step (the prompt the LLM would have used + any upstream context).

### D.2 Working through steps in the web app (the Follow view)

Open the job and its **Run** tab (`#/job/<job_id>/run`). The left rail is the plan, top to bottom: finished steps fold to a count, the step you're on is marked 📍, the next few are listed, and steps the engine inserted (`ADDn`) are indented. Each row is named by its status in words for screen readers (e.g. "T12, done"). The right pane is the conversation; on a phone the rail opens from the **Step n of m ▾** button.

**The loop:**

1. The engine writes the step's walkthrough (it does this on its own when a step has none; **✦ Guide me** asks again).
2. You run the commands and **paste what the terminal printed** into the box, then **Send**. You can also just describe what happened, or ask a question.
3. The engine judges the paste. If the step is done it closes it and streams the next step's walkthrough; if not, it says what is still missing and what to do next; if the paste shows an error it diagnoses it for your machines.
4. **✓ Done → next step** closes the step on your word: with text in the box that text is the evidence; with an empty box the conversation is. Typing `done` or `next` does the same.

**⋯ More** holds everything else: ↩ Back a step (undo the last ✓, its walkthrough comes back unchanged), ↻ Re-show step, 🩺 Verify state (one read-only script compares your machines with what the plan believes, then walks the repairs), 🔧 Fix error (paste the error first), ⏩ Skip, 🤝 Engine does it, ⏭ Engine finishes the rest, ↶ Restore a reopened step, **⏸ Park this step…**, **➕ Add a step…**, and ⏸ Pause/resume. The same step actions are in the **Ctrl/⌘-K** palette while the walkthrough is open.

**Park a step** when it depends on something you can't change (an ISP router, a provider's app): the steps that don't need it carry on, and it stays in the plan marked **⏸** with the reason as its tooltip and an **Unpark** button beside it. The reason kept is the last thing you said on that step about why it can't be done. Unparking brings it back with a fresh walkthrough. The engine offers to park on its own when you say a step can't be done, or repeat yourself.

**Add a step** asks what the new step should do; the engine adds it to the plan and walks you through it.

**Commands you can type** (the server recognises these exactly, before any model reads them):

| Type | What happens |
|---|---|
| `park this` | Parks the step you're on (same as ⋯ → ⏸ Park this step…) |
| `unpark T12` | Brings parked step T12 back with a fresh walkthrough |
| `add a step to <what>` | Adds a step for that to the plan and walks you through it |
| `add a step for this` | Turns the step the engine just proposed (under "Needs its own step") into a real one |

**What each paste has proven.** A step with several goals (a "validate the whole build" step, say) keeps a checklist by the box: ✓ for each goal a paste has shown, ○ for the ones still to show. Open or hover a ✓ to see the exact line of your paste that proved it. Later pastes add up, so you don't have to show everything at once. When the step is re-planned with new text, the old checklist is dropped.

**While the engine works**, a status line above the box shows a spinner, what it's doing, a clock, and how long that kind of turn usually takes (measured from the engine's own recent turns, e.g. "usually about a minute for a paste"). Long turns are normal. The engine reports in at least every 10 seconds; the small dot blinks each time. It turns grey after 3 missed reports (the connection may have dropped) and red after 6. Only press **■ Stop** and resend if it stays red. Stopping only stops *watching*: the turn finishes on the server and its result shows up in the conversation.

**? Help** (rail footer) explains every button, the typed commands and what the engine does on its own; **ⓘ Session** shows your machines, pinned values, notes and the brief.

### D.2b The same loop from chat or the CLI

| Command | What it does |
|---|---|
| `/assist next <session_id>` | Fetches the next pending step (whose deps are met) |
| `/assist submit <session_id> <node_key>` followed by your evidence in a triple-backtick fence | Records your evidence as the node's output and unblocks downstream |
| `/assist skip <session_id> <node_key>` | Marks the node skipped without evidence — downstream still proceeds |
| `/assist handoff <session_id> <node_key> single` | Hands one node back to autonomous execution; control returns on the next step |
| `/assist handoff <session_id> <node_key> all` | Hands the entire remaining DAG to autonomous execution |
| `/assist pause <session_id>` | Pauses the session; resumable across days (sessions persist) |
| `/assist resume <session_id>` | Picks up where you left off |
| `/assist friction <session_id> <node_key> <note>` | Logs a free-text note (e.g. "the docs were misleading") for post-mortem review |
| `/assist done <session_id>` | Once every step is terminal, shows the compiled output |

### D.3 The mirror-to-DAG invariant

When you commit a step, your evidence is **mirrored to `dag_nodes.output_text` in the same database transaction** as the assist-step row. Downstream paths (`_compile_output`, `_fetch_upstream_outputs`, the RAG-grounding code) consume that output exactly as if it had come from autonomous execution. **No part of the system needs to know the difference** — you can mix autonomous and human steps freely via `/assist handoff`.

### D.4 Re-plan policies

If you supply evidence that diverges substantially from what the LLM expected, downstream nodes might no longer fit. Three policies decide what happens:

| Policy | Behavior | LLM cost |
|---|---|---|
| `context_only` (default) | No regeneration; the upstream-last assembly absorbs divergence implicitly | Zero |
| `selective` | A small classifier model checks for divergence; if it flags major drift, the affected subgraph resets so you can re-walk it | Per divergence |
| `full` | All pending nodes regenerate — discouraged | High |
| `disabled` | No detection at all | Zero |

Default is `context_only` — works well for most uses. Set per-session at `/assist start` time, or via the `assist_default_replan_policy` valve on `scaffold_router`.

### D.5 Auto-routing `/confirm` into Assist Mode

If you usually work in Assist Mode rather than autonomous, flip the `assist_after_confirm` valve on `scaffold_router` (Open WebUI admin → pipelines → scaffold_router → valves). After that, every `/confirm` lands directly in Assist Mode without a separate `/assist <job_id>` step.

### D.6 Driving an entire job from the terminal — the U.8.B verb set

After U.8.B every job-control endpoint has a CLI verb so you never have to switch to chat for execution control:

```bash
scaffold ideate "build a markdown linter"        # Phase 1
scaffold confirm <job_id>                        # Phase 2 only (curl-equivalent)
scaffold confirm <job_id> --chain                 # Phase 2 → DAG → execute_all (OWUI auto-chain)
scaffold status                                   # counts + recent + next_actions
scaffold whatnow                                  # actionable jobs only
scaffold dag <job_id>                             # node table
scaffold dag <job_id> --mermaid                   # paste-into-docs diagram
scaffold logs <job_id>                            # per-node state + output preview
scaffold logs <job_id> --include-output           # full output_text per node
scaffold exec retry <job_id> <node_key>           # reset a failed node
scaffold skip <job_id> <node_key>                 # mark skipped, unblock downstream
scaffold jobs cleanup                             # sweep stale jobs (admin)
scaffold rag "your query"                         # KB query (bare form still works)
scaffold rag dedup                                # near-duplicate rejection log
scaffold research reply <sid> "yes, proceed"      # resume a paused research session
scaffold research pdf ./design-spec.pdf           # ingest a local PDF
```

`scaffold confirm` defaults to curl-equivalent (Phase 2 only) for predictability. Add `--chain` to run the full OWUI auto-chain (`/ideate/confirm` → `/dag` → `/execute/all` SSE), often 30+ minutes on CPU. `--chain` and `--json` are mutually exclusive — chain streams SSE progress to stdout.

### D.7 Driving Assist Mode from the terminal or SDK

Every chat verb above has a CLI and SDK equivalent (added in U.8.A). The session is stateless on every surface — paste the `<session_id>` in each call.

```bash
# CLI walkthrough (parallels /assist in chat)
scaffold assist start <job_id>
scaffold assist next  <session_id>
scaffold assist submit <session_id> <node_key> --output "ran ok"
scaffold assist submit <session_id> <node_key> --file diff.patch --evidence-kind file_diff
scaffold assist skip   <session_id> <node_key>
scaffold assist handoff <session_id> <node_key> --mode single        # streams SSE
scaffold assist pause   <session_id>
scaffold assist resume  <session_id>
scaffold assist abandon <session_id> --yes
scaffold assist friction add  <session_id> <node_key> "took 3 tries"
scaffold assist friction list <session_id>
scaffold assist status <session_id>
```

```python
# SDK — sync
from scaffold_client import Client

with Client("http://localhost:8000", api_key="...") as c:
    sess = c.assist.start(job_id, replan_policy="disabled")
    step = c.assist.next(sess["session_id"])
    c.assist.submit(sess["session_id"], step["node_key"],
                    output="ran make test, all green",
                    evidence_kind="command_output")

# SDK — async, with streaming handoff
from scaffold_client import AsyncClient

async with AsyncClient("http://localhost:8000", api_key="...") as ac:
    async for evt in ac.aiter_assist_handoff(session_id, "T2", mode="all_remaining"):
        print(evt["event"], evt["data"])
```

The streaming `/handoff` endpoint is async-only (mirrors `aiter_research` and `aiter_execute_all`). The CLI `assist handoff` runs an asyncio loop internally and prints events as they arrive — Ctrl-C is safe; the orchestrator finalizes any in-flight node.

---

## Scenario E — I want a research job to run on a schedule

Recurring research is run by APScheduler in-process. Schedules persist across restarts (rehydrated from the `scheduled_jobs` table on lifespan startup).

### E.1 Adding a schedule

In chat:

> `/schedule add "0 9 * * 1" latest llm research --depth=medium`

Cron format: `<minute> <hour> <day-of-month> <month> <day-of-week>`. The example fires every Monday at 09:00.

Time zones default to UTC. Override per-schedule:

> `/schedule add "0 9 * * 1" latest llm research --tz=America/New_York`

The `tz` field accepts any IANA zone name.

### E.2 Listing and deleting

> `/schedule list`

Shows every saved schedule with its next-run timestamp, last run status, last run's job ID, and run count.

> `/schedule delete <schedule_id>`

Removes the schedule. Already-completed `research_sessions` from past runs are preserved.

### E.3 What happens when a scheduled run fires

APScheduler invokes the same `run_research` generator that handles interactive `/research`. The session is timeout-bounded by `scheduler_job_timeout` (default 3600s); after that the run is finalized as `last_status='timeout'`. The misfire grace window (`scheduler_misfire_grace_time`, default 300s) covers brief downtime — if the orchestrator is offline when a fire is due but starts within the grace window, the job runs.

### E.4 What can go wrong

| Symptom | Fix |
|---|---|
| Schedule didn't fire | Check `scheduler_enabled` is `true` in `.env`; check `make doctor` reports the scheduler running |
| Two scheduled runs racing for the same topic | The UNIQUE partial index on `research_sessions.status='running'` prevents this — the second run hits a 409 and finalizes as `last_status='failed'` with a clear error |
| `last_status` stuck on `running` after a clean restart | The pre-migration startup sweep (audit item 7, in lifespan) cancels stale `running` rows on every boot. Re-running `make restart` cleans them |

---

## Scenario F — I want to run a finished job again with new values (workflow templates)

A job that **completed** can be saved as a **template**: its plan (every step it kept, after your edits, with the
dependencies between them, each step's tool and notes), its brief and request, and the values it was run with. Run the
template later with new values and the engine skips ideation, research and planning: the new job lands at the
**approval gate** with the plan already in place. Approve it like any job — every run gate, quota and the audit log
apply exactly as for a job planned fresh.

### F.1 Saving a run

- **Web app:** open the completed job → **⋯ › Save as template…** → name it. You land on the template.
- **CLI:** `scaffold template save <job-id> --name "Jellyfin on a container" [--shared]`
- **SDK:** `client.templates.create(job_id, name="…", shared=False)`

Only the job's owner (or an admin) can save it. The first save is **version 1**.

### F.2 What becomes a parameter

The values that belong to *this* run become named, typed **parameters** — `<JELLYFIN_IP>` in the stored text, with the
value the run used as its default. They are found from what the engine already knows, not guessed:

| Source | Example |
|---|---|
| Values you pinned in the job's environment (and values learned on a step) | `JELLYFIN_IP = 10.73.4.21` |
| Your system map: a guest's address, name and id | `MEDIA_VAULT_IP`, `MEDIA_VAULT_HOSTNAME`, `MEDIA_VAULT_VMID` |
| Addresses, URLs, ports and versions **you** stated in the request or brief | `PORT_1 = 8096`, `VERSION_1 = 10.9.11` |
| Placeholders the plan already left open | `<LIBRARY_PATH>` (required, no default) |

A value only the planner wrote (say, a service's default discovery port) is part of the plan and stays as it is.
Types are `ip`, `port`, `vmid`, `hostname`, `url`, `version`, `string` and `secret`; each value you give a run is checked
against its type and for shell metacharacters before it enters the plan.

**Secrets are never stored.** A secret you pinned is replaced by its name (`<MEDIA_PASSWORD>`) wherever it appeared, and
anything else that looks like a credential is redacted. A secret parameter has no default and refuses a value: store it
once in the engine's secret store and the run reads it by name. Running a template tells you which of its secrets the
store does not hold yet.

### F.3 Running it

- **Web app:** **Knowledge › Templates** → open the template → **Run with parameters**: the form is prefilled with the
  defaults; change what differs and press **Run**. You land on the new job at the approval gate.
- **CLI:** `scaffold template run <template-id> -p JELLYFIN_IP=10.73.9.40 [-p …] [--version 2] [--approve --execute]`
- **SDK:** `client.templates.run(template_id, params={"JELLYFIN_IP": "10.73.9.40"})`, then `POST /jobs/{id}/approve`.

The new job is yours, even when the template is someone else's shared one, and it counts against your quotas.

### F.4 Versions, diffs and run history

Versions never change. A new version comes from a later completed job (`scaffold template version <id> --job <job-id>`)
or from an edited plan (`scaffold template version <id> --file edited.json`, where the file holds any of `nodes`,
`brief`, `input_text`, `parameters` as `scaffold template show <id> --json` prints them). An edited plan is checked
before it is kept: known tools, types and domains, dependencies that name real steps, no cycles.

- `scaffold template diff <id> 1 2` (or **Compare versions** in the web app): steps added, removed and changed (with a
  diff of each changed prompt), dependencies added and removed, parameters added, removed and changed, and the brief.
- `scaffold template runs <id>` (or **Run history**): per version, how many runs, how many succeeded of those that
  finished, the mean time of a successful run and the model cost (from the per-call cost record).

### F.5 Who sees what

A template is private to its owner unless shared (`scaffold template share <id>`, or **Share with everyone**). Anyone
can read and run a shared template; only its owner or an admin can rename, share, add versions or delete it. An admin
sees every template. In a template's run history you see your own runs; its owner sees everyone's.

### F.6 What can go wrong

| Symptom | Fix |
|---|---|
| `409 only a completed job can be saved` | Save it once the job has completed |
| `422 invalid_parameters` | The message names each problem: an unknown name, a missing required value, a value of the wrong shape, or a value given for a secret |
| `429 quota_exceeded` on Run | A template run is a new job and counts against `jobs_per_day` and the spend limits; see **Settings › Usage** |
| `missing_secrets` names a secret after Run | Store it under that name in the engine's secret store before you approve the job |

---

## Using the engine from your phone and other devices

You can use the engine from your phone, a tablet or another computer at home — the console works in a phone's
browser, and the engine can send its notifications to your phone. Nothing about it needs a terminal after the
first setup.

### Turning it on (once)

When you install the engine, it asks: **"Let your phone and other devices at home use the engine?"** Answer
**yes** (or just press Enter). It then explains what it is about to install and asks for your computer's
password **one time**. That is the only time you are asked: it installs a small firewall rule set so that only
the devices you allow can reach the engine, and a helper that applies your later changes by itself.

Already installed without it? On the engine's computer, open **Settings › Network** in the console: it shows the
one line to run, and what it does, before you run it.

### Opening it on your phone

1. On the engine's computer, open the console and go to **Settings › Network**.
2. Under **Reachable on your network** there is a QR code. Point your phone's camera at it and tap the link.
3. Sign in with the engine's key, as on the computer.

The address is **http://scaffold.local:8000** — a name, not a number. Your router may give the engine's computer
a different number from time to time; the name follows it, so the link on your phone keeps working and you do not
have to do anything. (When it changes, the engine sends you one short notification saying so.) Android 12 and
later, iPhones and iPads, Macs, Windows 10 and later, and most Linux computers understand names ending in
`.local`. If a device does not, **Settings › Network** and **Settings › About** also show the computer's current
number address (like `http://192.0.2.42:8000`) with a copy button; use that instead.

Machines the engine sets up for you (containers and virtual machines on your Proxmox server) learn the name
automatically: when a step there needs to reach the engine and that machine cannot look up `.local` names, the
engine first adds a step that installs the small name helper (avahi) on it, so it keeps finding the engine after
the number changes. Only a machine that cannot take the helper is given the number, marked as temporary; when the
number changes, the engine's notification names that machine so you can point it at the new number.

### Choosing who may connect

**Settings › Network** has a switch, **Let devices on my network use the engine**, and two choices under it:

- **Any device on my home network** — the simplest. Every device on your Wi-Fi can open the engine's sign-in page;
  each still needs the engine's key to get in.
- **Only the devices listed below** — tighter. Open the console on the phone you want to add, go to
  **Settings › Network** there, and press **Add this device**. Or press **Add a device by its address** and type
  the number shown in that device's Wi-Fi settings. **Remove** takes a device off the list.

Each change applies within a few seconds, with no password. Turning the switch off means only the engine's own
computer can use it.

### Getting notifications on your phone

If the engine's notifications are on, **Settings › Network** shows a second QR code under **Notifications on your
phone**. Install the free **ntfy** app, choose **Subscribe to topic**, and scan it (or paste the address shown).
The engine tells you there when a job needs you.

### When something is not right

**Settings › Network** lists anything that is wrong in plain words: what it means for you, and either a button
(for example **Announce the name again**, when another device took the name) or the one line to run on the
engine's computer. Until a problem with the name is fixed, the page shows the number address to use instead, so
your devices keep working. To stop sharing entirely, turn the switch off; the line to remove everything is
`bash scripts/lan_setup.sh uninstall` (it asks for the password once).

---

## Programmatic access — Python SDK + CLI

Everything you can do in chat, you can do programmatically. Two surfaces:

### Python SDK

Pip-installable typed client at `sdk/`. Pinned to API v1.0.0.

```bash
pip install -e ./sdk        # development install
# or, once published:
pip install scaffold-engine-client
```

**Sync example:**

```python
from scaffold_client import Client

with Client("http://localhost:8000", api_key="...") as c:
    health = c.health()
    job = c.ideate("Build a markdown linter")
    c.confirm(job["job_id"])

    # Pretty-formatted recovery actions are on every status response:
    s = c.jobs.status(job["job_id"])
    for action in s["next_actions"]:
        print(f"  {action['action']:12} {action.get('command') or action['endpoint']}")
```

**Async + streaming example:**

```python
import asyncio
from scaffold_client import AsyncClient

async def main():
    async with AsyncClient("http://localhost:8000", api_key="...") as c:
        async for event in c.aiter_research("kubernetes operators"):
            if event["event"] == "convergence":
                break
            print(event["event"], event["data"])

asyncio.run(main())
```

Breaking out of the `async for` loop closes the SSE stream cleanly; the orchestrator's keepalive watchdog finalizes the session as `cancelled` within ~2s. No explicit cancel call needed.

**Errors.** Every transport failure raises a subclass of `ScaffoldError`. Catch the base class once for "any failure," or branch on `AuthenticationError` / `NotFoundError` / `OrchestratorError` etc. for specific UX.

### `scaffold` CLI

Wraps the SDK with a `click`-based command-line surface. Same authentication; same operations. As of Sprint U.7 the CLI reaches full parity with the OWUI surface.

```bash
# Basics
scaffold version                            # CLI version + config source
scaffold doctor                             # /health probe
scaffold whatnow                            # every job needing attention

# Idea → run
scaffold ideate "build a markdown linter"   # Phase 1
scaffold confirm <job_id>                   # auto-chains research/plan/exec
scaffold project new "..."                  # idea + friendly nickname
scaffold project resume <nickname-or-uuid>  # dispatch the next valid action

# Jobs
scaffold jobs list [--status running]
scaffold jobs status <job_id>
scaffold jobs find "linter"                 # title substring search
scaffold jobs rename <job_id> "new title"
scaffold jobs delete <job_id> [--yes]
scaffold skip <job_id> <node_key>           # unblock a stuck DAG node

# Research + knowledge base
scaffold research topic "kubernetes pods" --depth medium
scaffold research url https://example.com/page
scaffold research github anthropics/anthropic-sdk-python
scaffold research openapi https://petstore3.swagger.io/api/v3/openapi.json
scaffold research list / find / rename / delete
scaffold rag "milvus index"                 # query the KB

# Schedules
scaffold schedule list
scaffold schedule add "0 9 * * 1" "topic" --depth medium --tz America/New_York
scaffold schedule delete <id> [--yes]

# Misc
scaffold optimize "Please could you maybe write a function that..."
scaffold model list                          # current per-role assignments
scaffold model available                     # what Ollama has loaded
scaffold config show [--filter model] [--non-defaults]
scaffold explain <status>                    # local plain-English status lookup
```

Streaming endpoints (`research topic/url/github/openapi`) print one event per line and exit on convergence; Ctrl-C cleanly cancels the orchestrator session.

Config resolution priority: `--api-key` flag > `SCAFFOLD_API_KEY` env > `~/.scaffold/config.toml` > walked-up `.env` > default.

---

## Configuration — `.env`, model overrides, pipeline valves

Everything the system reads at runtime — secrets, API keys, per-role provider routing, timeouts — comes from **`.env`** in the repo root. Containers inherit it via docker-compose; pipelines read it through env-fallback when `SCAFFOLD_VALVES_ENV_OVERRIDE=true` (the bootstrap default).

### Common configuration tasks

| Goal | Command |
|---|---|
| Pick which provider serves which role (Ollama / OpenAI / OpenAI-compatible) | `make init` (interactive wizard) |
| Generate / rotate API keys + secrets from scratch | `make bootstrap --force` |
| Wipe every saved `api_key` from `pipelines/*/valves.json` (the pipelines collect their own engine key; `make deploy` already removes a saved master key) | `make sync-valves` |
| Verify everything matches | `make doctor` |
| Apply a `.env` change to the running stack | `make restart` |

### Model role assignments

Nine valve-switchable roles plus two config-locked singletons. Defaults (§17.819) are **local-safe** — a fresh install makes zero cloud calls. Override via `MODEL_<ROLE>` in `.env`, the `/ui` Models view, `PUT /models/roles/{role}`, or `/model set <role> <model>` in chat. The A/B-tuned Ollama Cloud picks are one click away as the setup wizard's "Ollama Cloud (tuned)" preset (also documented per-role in `.env.example`).

- **General** (`qwen2.5:7b`) — main generation, used by ideation/research
- **Verifier** (`qwen2.5:7b`) — validates LLM outputs
- **Coder** (`qwen2.5-coder:7b`) — CodeGen tool nodes
- **Router** (`qwen3:4b`) — DAG planning, gap analysis (cheap + fast)
- **Triage** (`qwen3:4b`) — native chat triage/synthesis
- **Research extract** (`qwen2.5:7b`) — research entry extraction (tool-calls)
- **Fallback** (`qwen3.5:latest`) — cascade fallback (kept local on purpose for failure-mode diversity)
- **Cloud heavy** (`qwen3.5:latest`) — escalation target for retried nodes
- **Cloud alt** (`qwen3.5:latest`) — alternate heavy tier
- **Embedder** (`nomic-embed-text`) — config-locked, dimension-locked at 512d (see "Embedder portability" below)
- **Reranker** (`cross-encoder/ms-marco-MiniLM-L-12-v2`) — config-locked CrossEncoder singleton

`/model set <role> <model>` works for the nine switchable roles. The embedder and reranker need a config change + restart (and the embedder also needs a corpus reindex — see below).

### Per-role provider routing (Sprint E+)

Each role has a corresponding `MODEL_<ROLE>_PROVIDER` setting. Default is `ollama` everywhere; flip to `openai` to route that role through `OPENAI_API_KEY` + `OPENAI_BASE_URL`. The reranker is exempt — it's outside the provider system.

`OPENAI_BASE_URL` defaults to `https://api.openai.com/v1` but can point at vLLM, LocalAI, Ollama-OpenAI-mode, or any compatible endpoint. One provider implementation, many backends.

When a role-routed call fails, the error is enriched with `[role=<role> provider=<provider>]` and a remediation hint (rotate key, raise timeout, switch provider) — so the message you see in `make doctor`, the orchestrator logs, or an OWUI failure response tells you exactly what to fix.

### Pipeline valves (Open WebUI admin)

Each pipeline (`scaffold_router`, `execution_handler`, `dag_viewer`, `gt_browser`, `prompt_inspector`) has its own `valves.json`. The OWUI admin UI lets you edit them at runtime. Notable valves on `scaffold_router`:

| Valve | Default | What it controls |
|---|---|---|
| `api_key` | `""` | Leave empty: Open WebUI collects its own engine key from the engine (§17.3230). A key typed here overrides it while Open WebUI is one shared workspace. Never the master key. |
| `orchestrator_url` | `http://scaffold-orchestrator:8000` | Where to send chat-driven calls |
| `request_timeout` | 30 | Non-streaming request timeout (seconds) |
| `stream_timeout` | 3600 | SSE streaming timeout (seconds) |
| `assist_after_confirm` | False | If True, `/confirm` routes into Assist Mode automatically |
| `assist_default_handoff_policy` | `manual` | Default for new assist sessions: `manual` or `all` |
| `assist_default_replan_policy` | `context_only` | Default for new assist sessions |

---

## Manage saved work

### `/jobs <sub>` — list, find, rename, delete projects

Same pattern across every "manage saved work" command:

| Subcommand | What it does |
|---|---|
| `/jobs` or `/jobs list` | List 25 most recent (paginate with `--limit` and `--offset`) |
| `/jobs <status>` | Filter by status — e.g. `/jobs failed`, `/jobs running` |
| `/jobs find <text>` | Search by job title |
| `/jobs rename <id> <new title>` | Rename |
| `/jobs delete <id>` | Preview deletion (safe; no actual delete yet) |
| `/jobs delete <id> confirm` | Permanent (within 5 min of preview) |
| `/jobs help` | Show subcommand reference in chat |

Valid status filters: `pending`, `refining`, `awaiting_confirmation`, `researching`, `planning`, `executing`, `running`, `completed`, `failed`, `cancelled`, `blocked`, `assisted_executing`, `assisted_running`, `assisted_paused`.

### `/research/<sub>` — manage research sessions

Same five subcommands as `/jobs`, but each is its own command rather than positional:

- `/research/list`, `/research/find <text>`, `/research/rename <id> <new>`, `/research/delete <id>`, `/research/delete <id> confirm`, `/research/help`.

> Deleting a research session removes only the session metadata. Knowledge base entries already ingested from it are preserved.

### `/schedule <sub>` — manage scheduled research jobs

See scenario E above.

---

## Embedder portability — when (and how) to reindex

The Milvus collection (`toon_v2`) is built around a **512-dim vector geometry**. That dimension is locked at the schema level — it's part of the collection's HNSW_SQ8 index, the orchestrator's `embedding_dim` setting, and the `truncate_and_normalize` helper that every ingest path runs through. You should **not** change it.

What you CAN change is which embedder produces the 512 numbers. `MODEL_EMBEDDER_PIPELINE` (and `MODEL_EMBEDDER_PIPELINE_PROVIDER`) names the model. Any embedder whose native output is ≥ 512 dimensions works — the orchestrator slices to the first 512 and L2-normalizes.

**The catch:** different embedders produce different vector geometries. If you swap `MODEL_EMBEDDER_PIPELINE` from `qwen3-embedding:8b` to `text-embedding-3-small` and don't reindex, every cosine similarity in your existing corpus is now meaningless — old vectors and new query vectors live in different vector spaces. Searches will silently return garbage.

**To switch embedders safely:**

```bash
# 1. See how much data would be re-embedded.
make reindex REINDEX_ARGS="--dry-run --new-embedder text-embedding-3-small --new-provider openai"

# 2. Quiesce ingest (optional but recommended): stop any /research / ingest jobs.

# 3. Run the live reindex.
make reindex REINDEX_ARGS="--new-embedder text-embedding-3-small --new-provider openai"

# 4. Update .env:
#    MODEL_EMBEDDER_PIPELINE=text-embedding-3-small
#    MODEL_EMBEDDER_PIPELINE_PROVIDER=openai

# 5. Pick up the new env in the live stack.
make restart
make doctor
```

**Flags `scripts/reindex.py` accepts** (pass via `REINDEX_ARGS`):

| Flag | Default | Purpose |
|---|---|---|
| `--new-embedder <model>` | current `MODEL_EMBEDDER_PIPELINE` | Embedder tag to re-embed with |
| `--new-provider ollama|openai` | current setting | Provider for the embedder role |
| `--domain eng|llm|rag|spec|prompt` | all five | Restrict to one Milvus partition (incremental migration) |
| `--batch-size <n>` | 32 | Embeddings per provider call |
| `--dry-run` | off | Count entries; make no changes |
| `--yes` | off | Skip the destructive-operation prompt |

The script preserves every entry field except `dense_vector`, `model_id`, and `updated_at`. Concurrent ingests during reindex are safe — each entry is upserted by primary key.

**The reranker is also locked.** `MODEL_RERANKER` is a CrossEncoder singleton outside the provider system. Changing it requires a process restart but does **not** require reindexing — reranking happens at query time, not ingest time.

---

## Deploying an update — `make deploy`

After `git pull`, one command brings the whole stack onto the new code and proves it:

```bash
make deploy
```

It runs, in order (`scripts/deploy.sh`):

1. **Refuses while assist turns are in flight** — a restart would kill them mid-conversation. `FORCE_DEPLOY=1 make deploy` overrides.
2. **Dumps Postgres** to `.backups/predeploy/` (the newest 5 are kept).
3. **Reads which compose profiles you run**: everything in `COMPOSE_PROFILES`, plus the profile of every container the project has, running or stopped. If you started Phoenix by hand (`--profile observability`) it is included without being in `.env`. `DEPLOY_PROFILES=owui,alerts` pins an exact list instead.
4. **Pulls the pinned images** of those services.
5. **Backs up the Open WebUI volume** to `.backups/owui/` when its image is about to change — its database migrations are one-way. The container is stopped for the copy. `SKIP_OWUI_BACKUP=1` skips it.
6. **Builds** the engine images (orchestrator, enginetest) and each sidecar under `docker/` (ngspice, verilator, symbiyosys, coderunner, rehearsal) **only when its build folder changed** — the folder's content hash is stamped on the image as a label and compared on the next deploy. Verilator builds with `VERILATOR_MAKE_JOBS=1` unless you set it.
7. **Recreates every service whose image or settings changed** across those profiles (`docker compose up -d`).
8. **Runs the smoke test** and fails the deploy when any line fails.

`make build` still works and still rebuilds only the orchestrator and its two sandboxes.

### The smoke test — `make deploy-smoke`

`scripts/deploy_smoke.sh` prints one `PASS` or `FAIL` line per check and exits nonzero on any `FAIL`. Run it on its own any time (`make deploy-smoke`, or `make deploy-smoke SINCE=30m` to limit the log checks):

| Check | Passes when |
|---|---|
| Containers | every container of the running profiles is running, and healthy where it has a healthcheck (it waits up to `SMOKE_WAIT_S`, default 240 s, for health checks to settle) |
| Orchestrator `/health` | `healthy` with full detail **with** your key, and liveness-only **without** it. The key is read from the environment or `.env` and never put on a command line |
| Database | `alembic_version` equals the repo's alembic head |
| Web app | the `UI_BUILD` the orchestrator serves equals `app/ui/static/prefs.js` |
| Open WebUI | `/api/version` equals the tag in `docker-compose.yml` |
| Phoenix | no `Failed to export spans … 401` in the orchestrator log since the deploy, and a test span sent to `/v1/traces` is accepted — sent with `PHOENIX_API_KEY` when `.env` has one, as the orchestrator sends its spans |
| ntfy | `/v1/health` is healthy |
| Sidecars | each one answers its `/health` from inside its container |
| Orchestrator log | no `error`/`critical` line since the deploy |

URLs default to the loopback ports in `docker-compose.yml`; override with `API_URL`, `OWUI_URL`, `PHOENIX_URL`, `NTFY_URL`.

### Phoenix with authentication

Phoenix (the `observability` profile, the trace viewer on `http://127.0.0.1:6006`) shows every prompt and answer, so
it is protected by default (§17.3190). Nothing has to be typed:

- **New installs:** `install.sh` (and `scripts/bootstrap.sh`) write `PHOENIX_SECRET` and `PHOENIX_ADMIN_PASSWORD` into
  the first `.env`, so Phoenix starts with its sign-in on whenever the observability profile runs.
- **Existing installs:** `make deploy`, when Phoenix runs, adds whichever of the two is missing (after copying `.env`
  to `.backups/env/`), recreates Phoenix with its sign-in on, logs in as the admin, mints the engine's
  `PHOENIX_API_KEY`, saves it to `.env` and recreates the orchestrator so its spans carry it. If the key cannot be
  minted right after the deploy turned the sign-in on, it puts the `.env` backup back and Phoenix runs as before. Later
  deploys then skip this step until you run `make phoenix-auth`.
- **At once:** `make phoenix-auth` does the same steps now. `python3 scripts/phoenix_auth.py status` prints one line.
- **The console:** **Settings › Traces** says whether Phoenix asks for a sign-in and whether it accepts the engine's
  key. **Show the Phoenix password** shows `admin@localhost`'s password once (never logged; the audit log records
  `phoenix.password_shown`).

No secret is printed by any of these steps. To opt out, put `PHOENIX_ENABLE_AUTH=false` in `.env` (Phoenix stays open).
`PHOENIX_AUTH_AUTO=false` only stops `make deploy` from doing it. `make phoenix-key` still mints a key by hand.
`python3 scripts/phoenix_retention.py` reads with the key, and its `--apply` logs in with `PHOENIX_ADMIN_PASSWORD`. To
replace a lost or leaked key, delete the `PHOENIX_API_KEY` line from `.env` and run `make phoenix-auth`, then delete the
old key in Phoenix (Settings → API Keys). The exporter also keeps any headers you set in `OTEL_EXPORTER_OTLP_HEADERS`.

The manual order, for reference: set `PHOENIX_SECRET` + `PHOENIX_ADMIN_PASSWORD`, run
`docker compose --profile observability up -d scaffold-phoenix`, run `make phoenix-key`, put the printed line in `.env`,
then run `docker compose up -d scaffold-orchestrator`. Phoenix applies the password only while the admin still has the
default `admin` password. If you changed it in Phoenix's UI, set `PHOENIX_ADMIN_PASSWORD` to match first.

---

## Troubleshooting

| Symptom | Most likely cause | Try this |
|---|---|---|
| `open-webui-pipelines` keeps restarting; its log says `refusing to serve` | `OPENWEBUI_PIPELINES_KEY` in `.env` is empty or shorter than 16 characters (§17.3200: the pipelines answer only with that key) | Set it (`openssl rand -hex 24`), put the same value in Open WebUI › Admin Panel › Settings › Connections if you changed it, then `make deploy` |
| `401 Unauthorized` on every command | Pipeline lost its API key | `docker restart open-webui-pipelines`. Confirm `SCAFFOLD_API_KEY` is set in `.env` and `make doctor` reports key sync OK |
| `/help` doesn't render | Open WebUI is caching a stale model | Open a brand-new chat (top-right + sign) |
| File upload not picked up | OWUI session state | Hard-refresh the browser (Ctrl/Cmd-Shift-R) and start a new chat |
| Job stuck in `running` for hours | Either an in-flight LLM call or an orphaned node | `/results <job_id>` to check; the reaper auto-recovers orphans after 60 min (`NODE_ORPHAN_THRESHOLD_MINUTES`) |
| `/research` returns "Research already in progress" | Orphaned session at `status='running'` | Reaper clears it within 30 min, or `/research/list` to find it and delete manually |
| Triage feels stuck on the same question | The triage prompt forces gap-tracking | Answer the gap directly; the triage will mark it `✓ covered` once you do |
| `make doctor` says key sync is drifting | `.env`, `~/.bashrc` and the orchestrator container env disagree | `make sync-api-key`, then `docker compose up -d scaffold-orchestrator`, re-run `make doctor` |
| `make doctor` says the pipelines still hold the master key | an older install saved it in `pipelines/*/valves.json`, or the pipelines container predates §17.3230 | `make deploy` (removes it, keeping a backup, and recreates the pipelines container) |
| Open WebUI chat says the engine did not accept its connection | the pipelines could not collect their key (engine restarting, or no `OPENWEBUI_PIPELINES_KEY`) | wait a minute and send again; otherwise Settings › Access › Open WebUI in the engine console, or `make doctor` |
| Container restart causes loss of in-flight work | The lifespan startup sweep cancels stuck `running` rows older than 30 min on every boot. Anything in flight at the time of restart will be cancelled cleanly | If you need to preserve in-flight research, `/research/pause <session_id>` before restarting |

For deeper debugging, the orchestrator logs are at:

```bash
docker logs --tail 200 -f scaffold-orchestrator
```

Logs are JSON-formatted; pipe to `jq` for readability:

```bash
docker logs --tail 200 -f scaffold-orchestrator | jq -r '"\(.timestamp) [\(.level)] \(.event)"'
```

---

## Where everything lives

| What | Where |
|---|---|
| Chat UI | <http://localhost:3000> |
| PDF upload (operator UI, Knowledge → Research) | <http://localhost:8000/ui/#/research> |
| Health check (verdict with no key; per-service detail with `X-API-Key`) | <http://localhost:8000/health> |
| OpenAPI contract | `~/scaffold-engine/docs/openapi.json` |
| Pipeline code | `~/scaffold-engine/pipelines/scaffold_router.py` |
| Orchestrator code | `~/scaffold-engine/app/` |
| Python SDK | `~/scaffold-engine/sdk/` |
| Terminal CLI | `~/scaffold-engine/cli/` |
| Comprehensive technical reference | `~/scaffold-engine/OVERVIEW.md` (incl. glossary) |

---

*This guide covers user-facing scenarios and commands. For architecture, every module's public function, the database schema, configuration reference, the TOON data format, the logging event catalog, known issues, and a glossary, see [OVERVIEW.md](./OVERVIEW.md).*
