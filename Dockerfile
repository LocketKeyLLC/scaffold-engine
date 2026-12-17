# syntax=docker/dockerfile:1.7
# ────────────────────────────────────────────────────────────────────────────
# Stage 1: builder — installs ALL deps (prod + dev), pre-downloads HF weights.
# Discarded once runtime/dev are built.
# ────────────────────────────────────────────────────────────────────────────
FROM python:3.14.11-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS builder

WORKDIR /code

# Build-time only: compilers/headers if any wheel needs them.
# §17.1141 — apt packages are deliberately unpinned: the base image is pinned by digest, so the
# apt index it ships with is reproducible per digest, and Debian drops superseded versions from
# the index, which makes `pkg=version` pins the thing that breaks rebuilds.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
    && rm -rf /var/lib/apt/lists/*

# Use a dedicated venv so we can copy site-packages cleanly into runtime.
ENV VIRTUAL_ENV=/opt/venv
RUN python -m venv "$VIRTUAL_ENV"
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

# §17.2840 — every install is the WHOLE graph from a hash-locked file (`make lock`, scripts/lock_requirements.sh):
# --require-hashes --no-deps, so no transitive dep floats at build time and a swapped wheel fails the build.
# setuptools comes from the lock too (it was a separate inline pin that drifted from requirements.txt).
# hadolint DL3059 (info): the three pip installs stay separate RUNs on purpose — torch (~200 MB) gets
# its own cache layer so a requirements change does not re-download it (§17.1141).
COPY requirements-torch.lock ./
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements-torch.lock \
        --index-url https://download.pytorch.org/whl/cpu
COPY requirements.lock requirements-dev.lock ./
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements.lock \
        --extra-index-url https://download.pytorch.org/whl/cpu \
    && pip check
# §17.1939 — the engine's type gate runs offline: the pyright wheel carries its npm package and
# nodejs-wheel-binaries its Node. IGNORE_WARNINGS: no version check over the network. The RUN proves both.
ENV PYRIGHT_PYTHON_IGNORE_WARNINGS=1
RUN pyright --version
# Dev deps live in the same venv but only the runtime stage prunes them.
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements-dev.lock \
        --extra-index-url https://download.pytorch.org/whl/cpu \
    && pip check
# §17.2846 — nodejs-wheel-binaries ships a whole npm (and corepack) tree; pyright needs only `node`. That tree
# carried the image's one CRITICAL (npm's bundled tar) and several HIGHs (undici, ip-address, brace-expansion).
# Removed here, so neither the dev nor the runtime image (both copy this venv) carries it; pyright is re-proved.
RUN rm -rf "$VIRTUAL_ENV"/lib/python3.*/site-packages/nodejs_wheel/lib/node_modules/npm \
           "$VIRTUAL_ENV"/lib/python3.*/site-packages/nodejs_wheel/lib/node_modules/corepack \
    && pyright --version

# §17.243 — pre-download reranker weights into the HF cache at the
# layout sentence-transformers actually reads from at runtime.
#
# HF_HOME is the standard env var; HF's snapshot_download then writes
# to ``$HF_HOME/hub/models--<org>--<repo>/...`` — which is exactly
# where sentence-transformers' CrossEncoder load looks. Without
# setting HF_HOME here, the old layout was ``cache_dir/models--*/``
# (no /hub) and the production code path (which uses
# HF_HOME=/code/.cache/huggingface from compose) silently bypassed
# the baked cache and re-downloaded on every fresh deployment.
#
# §17.244 — model name is now a build ARG (default matches
# settings.model_reranker in app/config.py:173). Compose forwards
# the .env value via build.args so a `MODEL_RERANKER=…` swap in
# .env + `docker compose build scaffold-orchestrator` bakes the
# new model into the image — keeping the Dockerfile, .env, and
# app/config.py defaults aligned at deploy time.
#
# Net image size unchanged — same ~600 MB of weights, just at the
# right path. Fresh deployments now run the orchestrator + harness
# sidecars in HF_HUB_OFFLINE mode from the image's pre-baked cache
# (no rate-limited HF Hub round-trip; see §17.239).
ARG MODEL_RERANKER=cross-encoder/ms-marco-MiniLM-L-12-v2
ENV HF_HOME=/code/.cache/huggingface
# §17.423 — retry with backoff. The bare snapshot_download failed the WHOLE
# image build whenever the HF Hub returned "429 Too Many Requests" on the
# model-info call — a recurring CI flake (broke the §17.419 + §17.421 full-suite
# runs). 5 attempts with increasing backoff (15/30/45/60 s) ride out a transient
# rate-limit; a genuinely persistent failure still fails the build (exit 1)
# rather than baking an image with no reranker weights.
RUN for i in 1 2 3 4 5; do \
      if python -c "from huggingface_hub import snapshot_download; snapshot_download('${MODEL_RERANKER}')"; then \
        echo "snapshot_download: ${MODEL_RERANKER} cached (attempt $i)"; \
        break; \
      fi; \
      if [ "$i" = "5" ]; then \
        echo "snapshot_download: failed after 5 attempts" >&2; \
        exit 1; \
      fi; \
      echo "snapshot_download attempt $i failed (likely HF 429); backing off $((i * 15))s..." >&2; \
      sleep $((i * 15)); \
    done


# ────────────────────────────────────────────────────────────────────────────
# Stage 2: runtime — production image. No dev deps, no tests but the labs' (§17.1998), no Makefile.
# Runs as non-root user `scaffold` (UID/GID 10001). The named-volume mount
# points (/code/.cache/huggingface, /var/log/scaffold) are pre-created and
# chowned so first-creation of the volumes inherits the non-root ownership.
# Existing volumes from a root-era build need a one-time chown — see
# scripts/chown_named_volumes.sh.
# ────────────────────────────────────────────────────────────────────────────
FROM python:3.14.11-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS runtime

WORKDIR /code

# Runtime-only system deps. (curl + jq retained for healthchecks/debug;
# 'make' dropped — runtime never invokes Make.)
# §17.1141 — apt packages are deliberately unpinned: the base image is pinned by digest, so the
# apt index it ships with is reproducible per digest, and Debian drops superseded versions from
# the index, which makes `pkg=version` pins the thing that breaks rebuilds.
# §17.2882 — passwd + login.defs named so the fresh index upgrades them: the pinned base (2026-12-08) ships
# shadow 1:4.17.4-2 (CVE-2026-150246, HIGH; fixed 1:4.17.5-0+deb13u1). Drop them once a rebuilt base carries the fix.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
        jq \
        login.defs \
        passwd \
    && rm -rf /var/lib/apt/lists/*

# Non-root runtime user. Fixed UID/GID 10001 so volume ownership is
# stable across rebuilds and reproducible across hosts.
RUN groupadd --system --gid 10001 scaffold \
    && useradd  --system --uid 10001 --gid 10001 \
                --home-dir /code --shell /usr/sbin/nologin scaffold

# Copy the populated venv from builder. Ownership stays root:root —
# the venv is read-only at runtime, scaffold only needs +rx.
ENV VIRTUAL_ENV=/opt/venv
COPY --from=builder /opt/venv /opt/venv
ENV PATH="$VIRTUAL_ENV/bin:$PATH"
# Image-intrinsic so `from scaffold_client import ...` (cli/scaffold_cli)
# and `cd /code/cli && python -m scaffold_cli ...` work without compose
# having to re-declare them on every service.
ENV PYTHONPATH="/code:/code/sdk"
# §17.1939 — pyright never checks for a newer version over the network (see the builder stage)
ENV PYRIGHT_PYTHON_IGNORE_WARNINGS=1
# §17.243 — image-intrinsic HF_HOME (matches the builder pre-bake path
# above). Compose still sets this for clarity, but the image is now
# self-contained — a fresh `docker run scaffold-engine:dev` will find
# the cached reranker without any external configuration.
ENV HF_HOME="/code/.cache/huggingface"

# Prune dev-only packages so this stage carries prod deps only.
COPY requirements-dev.txt /tmp/requirements-dev.txt
COPY scripts/_prune_dev_deps.py /tmp/_prune_dev_deps.py
# §17.2846 — and pip itself goes last, the venv's and the base image's: nothing in the runtime installs packages,
# and pip's vendored copies (urllib3, msgpack, setuptools' pkg_resources) were most of the image's HIGH findings.
RUN python /tmp/_prune_dev_deps.py /tmp/requirements-dev.txt \
    && rm /tmp/requirements-dev.txt /tmp/_prune_dev_deps.py \
    && python -m pip uninstall -y pip \
    && /usr/local/bin/python3 -m pip uninstall -y pip \
    && ! python -m pip --version 2>/dev/null \
    && ! /usr/local/bin/python3 -m pip --version 2>/dev/null

# Copy pre-downloaded HF cache, owned by scaffold so the named volume
# mounted at this path inherits 10001:10001 on first creation.
COPY --from=builder --chown=scaffold:scaffold /code/.cache /code/.cache

# Application code — owned by root, world-readable. scaffold reads via
# the world-rx bits; no write needed (code is shipped, not mutated).
COPY --chown=root:root app/                       /code/app/
COPY --chown=root:root scripts/                   /code/scripts/
COPY --chown=root:root db/                        /code/db/
# §17.1075 — Alembic revisions + config (run at startup after the SQL runner)
COPY --chown=root:root alembic/                   /code/alembic/
COPY --chown=root:root alembic.ini                /code/alembic.ini
# sdk/scaffold_client is imported at runtime by cli/scaffold_cli (the
# host-side make targets shell into the container and drive the API with it).
COPY --chown=root:root sdk/scaffold_client/       /code/sdk/scaffold_client/
# cli/scaffold_cli backs the host-side make targets that shell into the
# running container.
COPY --chown=root:root cli/scaffold_cli/          /code/cli/scaffold_cli/
# §17.1998 — the delivered labs' tests (no other tests): a step that fixes a lab module in place keeps the tests its
# file holds (§17.1992 `engine_source.module_tests` reads them here). Without them a follow-up job, whose own steps
# never wrote the file, was told of none, and its fix step dropped all 8 (69fe61c4 T8, 2026-11-22).
COPY --chown=root:root tests/labs/                /code/tests/labs/
# §17.2204 — the golden sets role→model learning (§17.803) scores candidates on (scripts/model_ab.py TASKS). The
# runtime image had no tests/, so every role's cycle failed "No such file" (first run 2026-12-05 22:08, 8 of 8).
COPY --chown=root:root tests/fixtures/*_goldens.json /code/tests/fixtures/
# §17.3132 — the published eval scorecard (§17.3040) and its schema, and nothing else of docs/: GET /scorecard
# (app/routers/scorecard.py) serves the file after validating it, and answers 404 / 503 when either is absent.
COPY --chown=root:root docs/scorecard.json docs/scorecard.schema.json /code/docs/

# Pre-create the log mount point with scaffold ownership so a fresh
# scaffold-logs named volume is created writable for UID 10001. /code
# itself stays root-owned: the app does not write under /code.
RUN mkdir -p /var/log/scaffold && chown scaffold:scaffold /var/log/scaffold

# §17.3060 — the image knows which engine it is. scripts/deploy.sh / `make build` pass the checked-out commit (suffix
# -dirty) and `git describe`; the release workflow passes the tag. Declared LAST in the stage so a new commit
# invalidates only these metadata layers, never the venv or code layers above. settings.engine_commit /
# engine_version read the ENV; /health (keyed) and /auth/whoami report them; deploy_smoke.sh compares the commit.
ARG ENGINE_COMMIT=""
ARG ENGINE_VERSION=""
ENV ENGINE_COMMIT="${ENGINE_COMMIT}" \
    ENGINE_VERSION="${ENGINE_VERSION}"
LABEL org.opencontainers.image.title="scaffold-engine" \
      org.opencontainers.image.source="https://github.com/LocketKeyLLC/scaffold-engine" \
      org.opencontainers.image.revision="${ENGINE_COMMIT}" \
      org.opencontainers.image.version="${ENGINE_VERSION}"

# scaffold:scaffold — numeric so the host can resolve it (hadolint DL3066, §17.1141).
# NOT an inline comment: Docker keeps `# …` on a USER line as part of the value.
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "app.run_server"]


# ────────────────────────────────────────────────────────────────────────────
# Stage 3: dev — runtime + dev deps + tests + Makefile. Used by make test/CI.
# Selected via `target: dev` in docker-compose.dev.yml.
# Runs as the same scaffold UID/GID (10001) as runtime so test artifacts
# created via the writable bench mount land at predictable ownership.
# ────────────────────────────────────────────────────────────────────────────
FROM python:3.14.11-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS dev

WORKDIR /code

# §17.1141 — apt packages are deliberately unpinned: the base image is pinned by digest, so the
# apt index it ships with is reproducible per digest, and Debian drops superseded versions from
# the index, which makes `pkg=version` pins the thing that breaks rebuilds.
# §17.2882 — passwd + login.defs named so the fresh index upgrades them: the pinned base (2026-12-08) ships
# shadow 1:4.17.4-2 (CVE-2026-150246, HIGH; fixed 1:4.17.5-0+deb13u1). Drop them once a rebuilt base carries the fix.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
        jq \
        login.defs \
        make \
        passwd \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --system --gid 10001 scaffold \
    && useradd  --system --uid 10001 --gid 10001 \
                --home-dir /code --shell /bin/bash scaffold

# X.28: docker-compose.dev.yml's `user: "1000:1000"` override needs a
# matching /etc/passwd entry — huggingface_hub calls pwd.getpwuid(1000)
# during reranker load and aborts with KeyError when the UID is unknown.
# Runtime stage doesn't need this user (always runs as scaffold:10001).
RUN groupadd --gid 1000 dev \
    && useradd  --uid 1000 --gid 1000 --home-dir /tmp --shell /bin/bash --no-create-home dev

ENV VIRTUAL_ENV=/opt/venv
COPY --from=builder /opt/venv /opt/venv
ENV PATH="$VIRTUAL_ENV/bin:$PATH"
ENV PYTHONPATH="/code:/code/sdk"
# §17.1939 — pyright never checks for a newer version over the network (see the builder stage)
ENV PYRIGHT_PYTHON_IGNORE_WARNINGS=1
# §17.243 — same HF_HOME as runtime stage. Dev image is also a sidecar
# substrate; harness sidecars need to find the cached reranker.
ENV HF_HOME="/code/.cache/huggingface"

COPY --from=builder --chown=scaffold:scaffold /code/.cache /code/.cache

COPY --chown=root:root app/           /code/app/
COPY --chown=root:root tests/         /code/tests/
COPY --chown=root:root scripts/       /code/scripts/
COPY --chown=root:root db/            /code/db/
COPY --chown=root:root alembic/       /code/alembic/
COPY --chown=root:root alembic.ini    /code/alembic.ini
COPY --chown=root:root sdk/           /code/sdk/
COPY --chown=root:root cli/           /code/cli/
# §17.400/§17.401 — pipelines/ into the DEV/test stage only (the prod
# `runtime` stage deliberately omits it; pipelines live in the OWUI
# container). The suite has vendor-parity tests (test_status_icons_vendor.py
# etc.) that READ pipelines/_vendor/*, AND pipeline-bootstrap fixtures that
# WRITE pipelines/<name>/valves.json — so this must be owned by the runtime
# `scaffold` user (§17.401: root:root made ~526 tests error with
# PermissionError on the valves.json write). Mirrors local dev, where
# docker-compose.dev.yml bind-mounts ./pipelines writable.
COPY --chown=scaffold:scaffold pipelines/ /code/pipelines/
# §17.1002 — presets/ and .env.example are READ by the suite: the
# preset<->config sync check is what stops a recorded model pick going stale
# (it caught a fourth one on its first run). Without them in the image the
# test errors in CI while passing locally behind docker-compose.dev.yml's bind
# mount — which is exactly what happened on the v1.6.0 PR.
COPY --chown=root:root presets/       /code/presets/
# §17.1057 — ast-grep rule set + config (tests/test_ast_grep_rules.py)
COPY --chown=root:root rules/         /code/rules/
COPY --chown=root:root sgconfig.yml   /code/sgconfig.yml
COPY --chown=root:root .env.example   /code/.env.example
COPY --chown=root:root Makefile       /code/Makefile
COPY --chown=root:root pyproject.toml /code/pyproject.toml

RUN mkdir -p /var/log/scaffold && chown scaffold:scaffold /var/log/scaffold

# scaffold:scaffold — numeric so the host can resolve it (hadolint DL3066, §17.1141).
# NOT an inline comment: Docker keeps `# …` on a USER line as part of the value.
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "app.run_server"]

# ────────────────────────────────────────────────────────────────────────────
# Stage 4: enginetest — §17.1765 the engine-test sandbox. The dev image (the engine's packages, its test tooling,
# its app/ as built) plus a small HTTP runner: a job's files are written over a temp copy of app/ and its tests run
# there. Compose puts it on the internal `rehearsal` network (no route out), read-only, all capabilities dropped.
# ────────────────────────────────────────────────────────────────────────────
FROM dev AS enginetest
COPY --chown=root:root docker/enginetest/server.py docker/enginetest/build_base.py /srv/enginetest/
# scaffold:scaffold — numeric so the host can resolve it (hadolint DL3066, §17.1141).
# NOT an inline comment: Docker keeps `# …` on a USER line as part of the value.
USER 10001:10001
EXPOSE 8020
CMD ["uvicorn", "server:app", "--app-dir", "/srv/enginetest", "--host", "0.0.0.0", "--port", "8020", "--log-level", "info"]
