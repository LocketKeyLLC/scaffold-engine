# Scaffold Engine — Developer Makefile
# Run targets from project root: ~/scaffold-engine/

# §17.762 — recipes use bash-isms (`set -o pipefail`, `[[ … ]]`); pin bash so they
# don't break on hosts where /bin/sh is dash (e.g. Pop!_OS/Ubuntu). CI's /bin/sh is
# already bash, so this only fixes local runs.
SHELL := /bin/bash

CONTAINER := scaffold-orchestrator
COMPOSE   := docker compose
API_KEY   ?= $(SCAFFOLD_API_KEY)
# §17.554 — coverage floor for `make coverage`. 77 = ~5 pts under the §17.553
# 82% unit baseline (headroom for normal churn; catches a real drop). Override:
# `COVERAGE_MIN=0 make coverage` for pure reporting, or raise as coverage grows.
COVERAGE_MIN ?= 77
API_URL   ?= http://localhost:8000

# §17.854 (audit H7) — completed the phony list: coverage/backup/restore/rebaseline/ci-smoke/
# test-ui/lint-migrations/check-env-example/check-version/clean-pyc/bench-check-rag-* were real
# targets missing here, so a same-named file at repo root would make them silently no-op.
.PHONY: audit-gate _ensure_dev _ensure_dev_image test-db test-db-reset test-integration test-integration-lane test-runner-loop test test-pipelines test-all test-cli test-sdk agent eval bench bench-rag bench-embed bench-check bench-check-rag bench-check-rag-embed bench-check-rag-search bench-check-rag-rerank bench-check-embed bench-check-pipeline coverage backup restore rebaseline ci-smoke test-ui lint-migrations check-env-example check-pipe-exit check-version build build-dev deploy deploy-smoke phoenix-auth phoenix-key logs logs-follow logs-errors logs-jobs logs-research logs-since restart dev-up migrate clean clean-pyc status status-raw health ci help bootstrap bootstrap-host bootstrap-host-check network-on network-off network-uninstall network-status lan-name-install lan-name-uninstall doctor doctor-explain apply-preset model-portability init sync-valves sync-api-key signin-link costs reindex openapi-snapshot openapi-check sync-schemas check-schemas sync-sse-events check-sse-events sync-next-actions check-next-actions sync-run-outcome check-run-outcome check-rerank-drift check-tuned-picks ci-tier-0 lock ci-tier-2 retrieval-golden retrieval-golden-v2 nightly-evalsscorecard scorecard-check hooks-install idea resume explain whatnow confirm retry skip node-logs config audit key-add key-list key-revoke key-delegates key-delegate-map sso-users sso-map sso-revoke quotas quota-set quota-clear

## ──────────────────────────────────────────────
## Testing
## ──────────────────────────────────────────────

# Audit B5 — `make test` (and siblings that exec pytest) must run in the
# dev image. The prod runtime image strips tests/, pytest, and the
# pipelines/ tree (§17.62 hermetic compose), so running pytest there
# silently skips ~22 cases and emits PytestCacheWarning against the
# read-only rootfs. This guard auto-switches the orchestrator container
# to scaffold-engine:dev (via the dev compose overlay) when needed; it's
# a no-op when dev is already loaded. After the test run the user can
# flip back to prod via `make build` (or `docker compose up -d`).
# §17.1007c — this guard checked the IMAGE TAG only, and the tag is not what
# the suite depends on. A container can run scaffold-engine:dev while having
# been created WITHOUT the dev overlay, so it carries none of the overlay's
# bind mounts. That is exactly the state this box was in: the overlay declares
# ./presets:/code/presets:ro (docker-compose.dev.yml) and the running container
# had zero presets mounts, so `make test` reported 13 test_preset_sync failures
# on a missing directory while this guard printed "✓ dev image already loaded".
#
# The check now requires BOTH the dev image AND a mount only the overlay
# provides. /code/presets is the probe because it is the mount whose absence
# actually broke the suite; any overlay-only path would do.
_ensure_dev:
	@if docker inspect $(CONTAINER) --format '{{.Config.Image}}' 2>/dev/null | grep -q ':dev$$' \
	   && docker inspect $(CONTAINER) --format '{{range .Mounts}}{{.Destination}}{{"\n"}}{{end}}' 2>/dev/null | grep -qx '/code/presets'; then \
		printf '\033[2m✓ dev image + overlay mounts already loaded\033[0m\n'; \
	else \
		printf '\033[1;36m→ (re)creating scaffold-orchestrator with the dev image + overlay (B5, §17.1007c)\033[0m\n'; \
		$(COMPOSE) -f docker-compose.yml -f docker-compose.dev.yml up -d $(CONTAINER); \
		until docker ps --filter name=^$(CONTAINER)$$ --format '{{.Status}}' | grep -qE 'healthy|Up'; do sleep 2; done; \
	fi

# §17.1108 (Phase 1 ledger L-2) — every test lane runs in a THROWAWAY dev
# container against a DEDICATED database. Before this, `make test` swapped the
# LIVE orchestrator to the dev image and ran the suite inside it against the
# production database: in 14 days that left 8 test jobs, 3,042 fake-model
# llm_call_logs rows and 59 false CRITICAL `migration.failed` alerts in the
# operator's data, and every real alert was buried under them. The §17.934
# guard blocked the HTTP client, not the DB session.
#
# The test database mirrors CI exactly (db/init.sql baseline → SQL runner →
# alembic head → queue schema) and lives on the composed scaffold-postgres.
# tests/conftest.py REFUSES to start against any database whose name does not
# end in `_test` (SCAFFOLD_ALLOW_LIVE_TEST_WRITES=1 overrides, deliberately).
# The production runtime is never touched; nothing to "restore" afterwards.
TEST_DB_NAME ?= scaffold_engine_test
RUNNER_LOOP_LOG_DIR ?= /tmp/scaffold-runner-loop
AUTO_MODE_LOG_DIR ?= /tmp/scaffold-auto-mode
# §17.1153 — lanes that share $(TEST_DB_NAME) run one at a time: a unit test that starts the app lifespan
# sweeps EVERY 'running' turn row in that DB (the §17.875 zombie sweep), which killed an end-to-end run in flight.
TEST_DB_LOCK ?= /tmp/scaffold-test-db.lock
# §17.2189 — make fuzz-api's own database, created fresh and dropped after every run.
FUZZ_DB_NAME ?= scaffold_engine_fuzz_test
# Same credentials/host as the composed engine, database name swapped — the
# URL stays single-sourced in compose. Needs scaffold-orchestrator up (every
# other DB-touching target here reads the URL the same way).
TEST_DB_URL = $$(docker exec $(CONTAINER) printenv DATABASE_URL | sed 's|/scaffold_engine$$|/$(TEST_DB_NAME)|')
# Mount set mirrors .github/workflows/test.yml (the image keeps /opt/venv and
# /code/.cache; pipelines/ is read-write for the valve bootstrap).
_TEST_MOUNTS = -v $(CURDIR)/app:/code/app:ro -v $(CURDIR)/tests:/code/tests:ro -v $(CURDIR)/cli:/code/cli:ro \
	-v $(CURDIR)/sdk:/code/sdk:ro -v $(CURDIR)/scripts:/code/scripts:ro -v $(CURDIR)/db:/code/db:ro \
	-v $(CURDIR)/alembic:/code/alembic:ro -v $(CURDIR)/alembic.ini:/code/alembic.ini:ro -v $(CURDIR)/pipelines:/code/pipelines \
	-v $(CURDIR)/docs:/code/docs:ro -v $(CURDIR)/pyproject.toml:/code/pyproject.toml:ro -v $(CURDIR)/presets:/code/presets:ro \
	-v $(CURDIR)/rules:/code/rules:ro -v $(CURDIR)/sgconfig.yml:/code/sgconfig.yml:ro -v $(CURDIR)/.env.example:/code/.env.example:ro \
	-v $(CURDIR)/.github:/code/.github:ro \
	-v $(CURDIR)/docker-compose.yml:/code/docker-compose.yml:ro -v $(CURDIR)/docker-compose.lan.yml:/code/docker-compose.lan.yml:ro -v $(CURDIR)/docker-compose.lan-ui.yml:/code/docker-compose.lan-ui.yml:ro \
	-v $(CURDIR)/Makefile:/code/Makefile:ro \
	-v $(CURDIR)/docker:/code/docker:ro -v $(CURDIR)/Dockerfile:/code/Dockerfile:ro -v $(CURDIR)/pyrightconfig.json:/code/pyrightconfig.json:ro \
	-v $(CURDIR)/requirements.txt:/code/requirements.txt:ro -v $(CURDIR)/requirements-dev.txt:/code/requirements-dev.txt:ro \
	-v $(CURDIR)/requirements-ci.txt:/code/requirements-ci.txt:ro -v $(CURDIR)/requirements-torch.txt:/code/requirements-torch.txt:ro \
	-v $(CURDIR)/requirements.lock:/code/requirements.lock:ro -v $(CURDIR)/requirements-torch.lock:/code/requirements-torch.lock:ro \
	-v $(CURDIR)/requirements-dev.lock:/code/requirements-dev.lock:ro -v $(CURDIR)/requirements-ci.lock:/code/requirements-ci.lock:ro \
	-v $(CURDIR)/.dockerignore:/code/.dockerignore:ro -v $(CURDIR)/.trivyignore:/code/.trivyignore:ro \
	-v $(CURDIR)/.pre-commit-config.yaml:/code/.pre-commit-config.yaml:ro
_TEST_RUN_PRE = docker run --rm --network ai-network --env-file .env -e LOG_FILE= -e DATABASE_URL="$(TEST_DB_URL)" \
	-e ALERT_WEBHOOK_URL= -e ALERT_FILE_PATH= \
	-e SCAFFOLD_RUN_MIGRATIONS_ON_STARTUP=false -e HOME=/tmp -e COVERAGE_FILE=/tmp/.coverage \
	-e SCAFFOLD_PREWARM_RERANKER=false -e HF_HUB_OFFLINE=1 \
	--user $$(id -u):$$(id -g) $(_TEST_MOUNTS) -w /code
# §17.2180d — the unit lanes point at a DEAD Milvus: on 2026-12-04 a test-module import dropped the live toon_v2
# through the live .env's Milvus. tests/conftest.py refuses a live MILVUS_URI unless SCAFFOLD_ALLOW_LIVE_MILVUS=1,
# which only the integration lanes (they READ the live corpus; writes stay blocked) set.
DEAD_MILVUS_URI := http://127.0.0.1:9
# §17.2188 — and a DEAD Redis: run_broker mirrors every frame to settings.redis_url, whose default is the live
# scaffold-redis, so the run-broker tests wrote `runframes:job-1…` into production Redis (found 2026-12-05).
# tests/conftest.py also re-points a live REDIS_URL at this address, so a lane that forgets is still safe.
DEAD_REDIS_URL := redis://127.0.0.1:9/0
_TEST_RUN = $(_TEST_RUN_PRE) -e MILVUS_URI=$(DEAD_MILVUS_URI) -e REDIS_URL=$(DEAD_REDIS_URL) scaffold-engine:dev
# §17.2249 — an EVAL process (goldens, the retrieval golden) runs against the live models and READS the live
# corpus, so it cannot take the dead Milvus; instead every pymilvus write method raises (tests/_corpus_guard_site/
# sitecustomize.py installs the §17.2082 corpus guard at interpreter start, before `app`), and Redis is dead (its
# users are fail-soft; nothing an eval does belongs in the live caches). The nightly runs only these.
# §17.2834 — every lane blanks the alert sinks: the live .env points ALERT_WEBHOOK_URL at the LAN ntfy, and the
# unit tests sent 14 fixture pushes to the operator's phone in 72 h (tests/conftest.py blanks them too).
_EVAL_GUARD_ENV = -e ALERT_WEBHOOK_URL= -e ALERT_FILE_PATH= -e SCAFFOLD_CORPUS_WRITE_GUARD=1 -e PYTHONPATH=/code/tests/_corpus_guard_site:/code:/code/sdk -e REDIS_URL=$(DEAD_REDIS_URL)

_ensure_dev_image:
	@docker image inspect scaffold-engine:dev >/dev/null 2>&1 \
	  || { printf '\033[1;36m→ building scaffold-engine:dev\033[0m\n'; docker build --target dev -t scaffold-engine:dev . ; }

test-db: _ensure_dev_image ## §17.1108 — create/upgrade the dedicated TEST database ($(TEST_DB_NAME)) on scaffold-postgres: init.sql baseline + SQL runner + alembic head + queue schema. Idempotent.
	@if ! docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -tAc "SELECT 1 FROM pg_database WHERE datname='$(TEST_DB_NAME)'" | grep -q 1; then \
		printf '\033[1;36m→ creating %s from db/init.sql\033[0m\n' '$(TEST_DB_NAME)'; \
		docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -q -c 'CREATE DATABASE $(TEST_DB_NAME)'; \
		docker exec -i scaffold-postgres psql -U scaffold -d $(TEST_DB_NAME) -q -v ON_ERROR_STOP=1 < db/init.sql; \
	fi
	@# §17.2180c — the migration's exit is read BEFORE the output is filtered: `… | grep -v … || true` printed "ready" after a failed migration
	@out=$$($(_TEST_RUN) sh -c 'python -m app.migrations && alembic upgrade head && python -c "import asyncio; from app.queue import apply_schema; asyncio.run(apply_schema())"' 2>&1); rc=$$?; \
	printf '%s\n' "$$out" | grep -vE '^\{"event"' || true; \
	if [ "$$rc" != 0 ]; then printf '\033[1;31m✗ test database %s: migrations failed (exit %s)\033[0m\n' '$(TEST_DB_NAME)' "$$rc"; exit "$$rc"; fi
	@printf '\033[1;32m✓ test database %s ready\033[0m\n' '$(TEST_DB_NAME)'

test-db-reset: ## §17.1108 — drop and recreate the TEST database (never touches scaffold_engine)
	docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -c 'DROP DATABASE IF EXISTS $(TEST_DB_NAME)'
	$(MAKE) test-db

test: test-db ## Core suite in a THROWAWAY dev container against $(TEST_DB_NAME) (§17.1108), MINUS the pipeline lane (see test-pipelines) and MINUS integration-marked tests (see test-integration). Run test-all for both unit lanes.
	flock -w 7200 $(TEST_DB_LOCK) $(_TEST_RUN) pytest tests/ --timeout=30 -v -m "not integration" --ignore-glob='*/test_scaffold_router_*'

test-integration: _ensure_dev ## §17.1108 — the integration-marked lane. Runs INSIDE the LIVE orchestrator (tests/integration and tests/test_integration.py call engines on their own database; §17.2085 blocks the live one); swaps the live container to the dev image. Restore with `make build`.
	@printf '\033[1;33m⚠ integration lane: runs INSIDE the live orchestrator and writes real jobs to scaffold_engine. Ctrl-C now if that is not intended.\033[0m\n'; sleep 3
	docker exec -e SCAFFOLD_ALLOW_LIVE_MILVUS=1 $(CONTAINER) pytest tests/ --timeout=900 -v -m integration --ignore-glob='*/test_scaffold_router_*'

test-runner-loop: test-db ## §17.1153 — the local-runner loop END TO END (probe → repair step → re-point → look-ups → batched state check), in a THROWAWAY dev container against $(TEST_DB_NAME): starts its OWN engine (:8001) + helper (:8791); never touches the live engine or the operator's runner. ~4 min; needs Postgres + Ollama. Logs: $(RUNNER_LOOP_LOG_DIR)
	@mkdir -p $(RUNNER_LOOP_LOG_DIR) && chmod 777 $(RUNNER_LOOP_LOG_DIR)
	flock -w 7200 $(TEST_DB_LOCK) $(_TEST_RUN_PRE) -e SCAFFOLD_ALLOW_LIVE_MILVUS=1 -e ITEST_LOG_DIR=/itest -v $(RUNNER_LOOP_LOG_DIR):/itest scaffold-engine:dev pytest tests/integration/test_runner_loop_live.py --timeout=900 -q -p no:warnings

test-auto-mode: test-db ## §17.1189 — AUTO MODE's own loop END TO END (decision pause → decide → run pause → approved block runs ON a runner → verify → the honest 'myself' fallback), in a THROWAWAY dev container against $(TEST_DB_NAME): its OWN engine (:8002) + helper (:8792, --write-allow confined to /tmp/scaffold-auto-itest/); never the live engine, never the operator's runner. ~3-6 min; needs Postgres + Ollama. Logs: $(AUTO_MODE_LOG_DIR)
	@mkdir -p $(AUTO_MODE_LOG_DIR) && chmod 777 $(AUTO_MODE_LOG_DIR)
	flock -w 7200 $(TEST_DB_LOCK) $(_TEST_RUN_PRE) -e SCAFFOLD_ALLOW_LIVE_MILVUS=1 -e ITEST_LOG_DIR=/itest -v $(AUTO_MODE_LOG_DIR):/itest scaffold-engine:dev pytest tests/integration/test_auto_mode_live.py --timeout=900 -q -p no:warnings

test-diagnosis: test-db ## §17.1203 — DIAGNOSIS ACCURACY against a Proxmox-SHAPED machine (tests/integration/fixtures/fake_pve): its own helper (:8794, --write-allow ANY) over the real MCP transport. Measures whether a diagnosis names storage that exists ONLY on the machine — i.e. whether it looked. Needs Ollama + SearXNG. ~3-6 min.
	@mkdir -p $(AUTO_MODE_LOG_DIR) && chmod 777 $(AUTO_MODE_LOG_DIR)
	flock -w 7200 $(TEST_DB_LOCK) $(_TEST_RUN_PRE) -e SCAFFOLD_ALLOW_LIVE_MILVUS=1 -e ITEST_LOG_DIR=/itest -v $(AUTO_MODE_LOG_DIR):/itest scaffold-engine:dev pytest tests/integration/test_diagnosis_accuracy_live.py --timeout=900 -q -p no:warnings -s

# §17.2062 — the WHOLE tests/integration directory, the way it can actually run
# here. Tier 2 (integration.yml) is gated off — it needs a self-hosted runner
# registered on the engine host plus a repo variable, and its first step
# rebuilds the LIVE orchestrator — and `test-integration` above execs into the
# live container, whose production DATABASE_URL the §17.1108 guard refuses. So
# nothing ran the live-model files at all, and the Postgres-only CI lane
# skipped the ones named *_live*. This lane runs every file in a THROWAWAY dev
# container against $(TEST_DB_NAME); the live tests start their OWN engines
# (:8001/:8002/:8003) and helpers (:8791/:8792/:8794) inside that container and
# call the composed Ollama/SearXNG read-only; Milvus is only read. Never the
# live engine. Run it before each deploy. Engine/helper logs and junit.xml land
# in $(INTEGRATION_LANE_LOG_DIR); a failing live test also prints its logs' tail.
# §17.2082 — "Milvus is only read" is ENFORCED, not hoped: it is the LIVE corpus
# (the live .env's milvus_uri), and test_assist_flow's completions once ingested
# fixture exemplars into it. Every non-read MilvusClient method raises
# LiveCorpusWriteBlocked in the test process and, via tests/_corpus_guard_site/
# sitecustomize.py, in the engines/helpers it starts; exemplar ingest + the
# orphan sweep are off (tests/integration/conftest.py).
INTEGRATION_LANE_LOG_DIR ?= /tmp/scaffold-integration-lane
test-integration-lane: test-db ## §17.2062 — ALL of tests/integration in a THROWAWAY dev container against $(TEST_DB_NAME) (own engines/helpers inside the container; never the live engine). Run before each deploy. ~10-15 min; needs Postgres + Ollama (+ SearXNG, Milvus read-only). Logs + junit: $(INTEGRATION_LANE_LOG_DIR)
	@mkdir -p $(INTEGRATION_LANE_LOG_DIR) && chmod 777 $(INTEGRATION_LANE_LOG_DIR)
	flock -w 7200 $(TEST_DB_LOCK) $(_TEST_RUN_PRE) -e SCAFFOLD_ALLOW_LIVE_MILVUS=1 -e ITEST_LOG_DIR=/itest -v $(INTEGRATION_LANE_LOG_DIR):/itest scaffold-engine:dev \
		pytest tests/integration --timeout=900 -q -p no:warnings -l \
		--junitxml=/itest/junit.xml

test-pipelines: _ensure_dev_image ## §17.807 — OWUI pipeline tests (test_scaffold_router_*) with --noconftest (tests/conftest.py eager-loads app, shadowing the pipeline mocks); throwaway container (§17.1108)
	$(_TEST_RUN) sh -c 'cd /code && pytest tests/test_scaffold_router_*.py --noconftest --timeout=30 -v'

test-all: test test-pipelines ## §17.807 — run BOTH unit lanes: core suite + pipeline --noconftest lane (the full picture)

coverage: test-db ## §17.553/554 — app/ unit coverage (throwaway dev container, test DB); gates at COVERAGE_MIN% (default 77). Excludes validate/integration, so I/O-heavy modules under-report.
	$(_TEST_RUN) pytest tests/ -m "not validate and not integration" --timeout=30 -q \
		--cov=app --cov-branch \
		--cov-report=term-missing:skip-covered \
		--cov-report=xml:/tmp/coverage.xml \
		--cov-fail-under=$(COVERAGE_MIN)

test-cli: _ensure_dev_image ## Run scaffold CLI tests (cli/tests/) in a throwaway dev container
	$(_TEST_RUN) sh -c "cd /code/cli && python -m pytest tests/ --timeout=10 -v"

test-sdk: _ensure_dev_image ## Run scaffold SDK tests (sdk/tests/) in a throwaway dev container
	$(_TEST_RUN) sh -c "cd /code/sdk && python -m pytest tests/ --timeout=10 -v"

agent: test-db ## Run execution agent tests only (throwaway dev container)
	$(_TEST_RUN) pytest tests/test_execution_agent.py -m smoke --timeout=30 -v

# §17.358 — `make eval` removed. tests/eval_retrieval.py + tests/ground_truth.json
# were retired (Tier-2 #15 from §17.29). The canonical retrieval eval is now
# `scripts/score_retrieval.py` against `tests/fixtures/golden_set.json`,
# wired into `make ci-tier-2` step 4/5 and the §17.354 quarterly cron.

bench: ## Run full e2e performance benchmark (~43 min)
	docker exec $(CONTAINER) python3 tests/benchmarks/bench_pipeline.py

bench-rag: ## Run RAG retrieval micro-bench (no LLM, ~30s)
	docker exec $(CONTAINER) python3 tests/benchmarks/bench_rag.py

bench-embed: ## Run embedder + cache micro-bench (~30s)
	docker exec $(CONTAINER) python3 tests/benchmarks/bench_embed.py

bench-check-rag: _ensure_dev ## Gate: fail if bench_rag warm_mean_ms regressed >1.5x median of last 3
	docker exec $(CONTAINER) python3 tests/benchmarks/bench_check.py \
		--file tests/benchmarks/bench_rag_results.jsonl \
		--metric summary.warm_mean_ms --threshold 1.5 --direction up

# §17.352 — per-stage gates. summary.stage.* keys land on schema_version
# 1.1 (bench_rag.py post-§17.352); pre-1.1 runs lack the keys so
# bench_check.py's "insufficient history" skip kicks in until two
# post-§17.352 runs accumulate.
bench-check-rag-embed: _ensure_dev ## Gate: bench_rag embed-stage warm mean regressed >1.5x median
	docker exec $(CONTAINER) python3 tests/benchmarks/bench_check.py \
		--file tests/benchmarks/bench_rag_results.jsonl \
		--metric summary.stage.embed_warm_mean_ms --threshold 1.5 --direction up

bench-check-rag-search: _ensure_dev ## Gate: bench_rag Milvus parallel-search warm mean regressed >1.5x median
	docker exec $(CONTAINER) python3 tests/benchmarks/bench_check.py \
		--file tests/benchmarks/bench_rag_results.jsonl \
		--metric summary.stage.search_parallel_warm_mean_ms --threshold 1.5 --direction up

bench-check-rag-rerank: _ensure_dev ## Gate: bench_rag reranker per-pair warm mean regressed >1.5x median
	docker exec $(CONTAINER) python3 tests/benchmarks/bench_check.py \
		--file tests/benchmarks/bench_rag_results.jsonl \
		--metric summary.stage.rerank_per_pair_warm_mean_ms --threshold 1.5 --direction up

bench-check-embed: _ensure_dev ## Gate: fail if bench_embed cold_mean_ms regressed >1.5x median of last 3
	docker exec $(CONTAINER) python3 tests/benchmarks/bench_check.py \
		--file tests/benchmarks/bench_embed_results.jsonl \
		--metric summary.cold_mean_ms --threshold 1.5 --direction up

bench-check-pipeline: _ensure_dev ## Gate: fail if bench_pipeline total_pipeline_s regressed >1.5x median of last 3
	docker exec $(CONTAINER) python3 tests/benchmarks/bench_check.py \
		--file tests/benchmarks/results.jsonl \
		--metric pipeline.total_pipeline_s --threshold 1.5 --direction up

# Audit I4 — aggregate gate. Runs all three core regression checks; fails
# on the first regression. Each sub-gate skips gracefully (exit 0) when
# its JSONL file is missing or has fewer than 2 prior runs, so this
# target is safe to wire into `make ci` / `make ci-tier-2` even on a
# fresh repo with no bench history yet.
#
# §17.352 — per-stage rag gates (embed / search / rerank-per-pair) are
# included so stage-level drift catches before the aggregate moves. They
# skip on schema_version 1.0 rows; activate once two 1.1+ runs land.
bench-check: bench-check-rag bench-check-rag-embed bench-check-rag-search bench-check-rag-rerank bench-check-embed bench-check-pipeline ## Gate: run every bench-check; skips gates whose JSONL file is missing or sparse

rebaseline: _ensure_dev ## §17.354 — Quarterly perf re-baseline. Runs bench-rag + bench-embed + bench-pipeline + bench-check in sequence. ~20-45 min wall-clock depending on hardware. See internal/rebaseline-runbook.md.
	@set -euo pipefail; \
	printf '\033[1;36m== §17.354 quarterly perf re-baseline ==\033[0m\n'; \
	printf '\033[2m(see internal/rebaseline-runbook.md for what to do on regression)\033[0m\n'; \
	t_start=$$(date +%s); \
	printf '\n\033[1;36m-- step 1/4: bench-rag (component, ~10 min) --\033[0m\n'; \
	$(MAKE) bench-rag; \
	printf '\n\033[1;36m-- step 2/4: bench-embed (embedder + cache, ~30 s) --\033[0m\n'; \
	$(MAKE) bench-embed; \
	printf '\n\033[1;36m-- step 3/4: bench-pipeline (e2e, ~5 min) --\033[0m\n'; \
	$(MAKE) bench; \
	printf '\n\033[1;36m-- step 4/4: bench-check (regression gate) --\033[0m\n'; \
	$(MAKE) bench-check; \
	t_end=$$(date +%s); \
	printf '\n\033[1;32m✓ rebaseline complete in %d min %d s\033[0m\n' $$(( (t_end - t_start) / 60 )) $$(( (t_end - t_start) % 60 )); \
	printf '\033[2mNext steps: review the new rows in tests/benchmarks/{results,bench_rag_results,bench_embed_results}.jsonl;\033[0m\n'; \
	printf '\033[2mif bench-check flagged a regression, see internal/rebaseline-runbook.md \"On regression\".\033[0m\n'

ci-smoke: ## Cloud-CI smoke tests — host pytest on `-m smoke`, no docker, no live services. Used by .github/workflows/ci.yml.
	# §17.177 — SCAFFOLD_PREWARM_RERANKER=false skips the lifespan
	# CrossEncoder prewarm. Tests that use `with TestClient(app) as c:`
	# trigger the lifespan; in cloud CI without sentence_transformers
	# (not in requirements-ci.txt) + no pre-warmed HF cache, the prewarm
	# can stall past pytest-timeout (30 s). Reranker has no role in
	# smoke tests, so prewarm is pure waste.
	SCAFFOLD_CI_SMOKE_MODE=1 SCAFFOLD_PREWARM_RERANKER=false pytest tests/ -m smoke --timeout=30 -v

ci: _ensure_dev ## Run CI-safe tests (no live services; dev image): core lane + pipeline lane (--noconftest) + bench regression gates. Mirrors what GitHub's test.yml runs.
	docker exec $(CONTAINER) pytest tests/ --timeout=30 -v \
		-m "not validate" --ignore-glob='*/test_scaffold_router_*'
	@printf '\n--- pipeline lane (--noconftest, §17.807) ---\n'
	# §17.854 (audit H6) — `make ci` previously skipped the 1,100+ pipeline tests
	# that GitHub's test.yml runs, so it over-sold itself as a local gate. Run
	# them here too (they need --noconftest: tests/conftest.py eager-loads app).
	docker exec $(CONTAINER) sh -c 'cd /code && pytest tests/test_scaffold_router_*.py --noconftest --timeout=30 -q'
	@printf '\n--- Audit I4: bench regression gates ---\n'
	$(MAKE) bench-check

test-ui: ## §17.814 — SPA JS unit tests (node --test; dev-only, zero runtime deps). Uses host node when present, else a digest-pinned node container.
	@if command -v node >/dev/null 2>&1; then \
		node --test 'tests/ui/**/*.test.mjs'; \
	else \
		docker run --rm -v $$(pwd):/code -w /code \
			node:22-slim@sha256:83f487e0a63425e5b4d146fb5e5be574bcbe1b7b843d3ebafdd95eaf7767a7e5 \
			node --test 'tests/ui/**/*.test.mjs'; \
	fi

check-env-example: ## §17.823 (M15) — every compose ${VAR} must be documented in .env.example. Static, no docker. Part of ci-tier-0.
	@python3 scripts/check_env_example.py

check-pipe-exit: ## §17.2180c — no recipe pipes a gating command (docker run / python / pytest) into grep/tail/head without pipefail: the filter's exit would decide. Static, no docker. Part of ci-tier-0.
	@python3 scripts/check_pipe_exit.py Makefile && printf '  ✓ no gating command piped into a filter without pipefail\n'

ci-tier-0: check-schemas check-sse-events check-next-actions check-run-outcome check-rerank-drift check-tuned-picks check-version lint-migrations check-env-example check-pipe-exit check-ast-grep lint-imports check-openapi-breaking ## §17.393 — Fast static-parity gates (NO docker, NO live services, ~2s). Pre-push hook target. The prereqs are byte-equal/grep/lint gates; the recipe adds the host static-scan inventory tests. Bypass a one-off push with `git push --no-verify`.
	@printf '\033[1m▶ static-scan inventory tests (host pytest, --noconftest)\033[0m\n'
	@if command -v pytest >/dev/null 2>&1; then \
		SCAFFOLD_REQUIRE_AST_GREP=1 PYTHONPATH=$(CURDIR):$(CURDIR)/sdk pytest \
			tests/test_sse_event_inventory.py \
			tests/test_runtime_image_ships_goldens_17_2204.py \
			tests/test_sdk_schema_parity.py \
			tests/test_settings_patch_scan.py \
			tests/test_compose_code_default_parity.py \
			tests/test_spa_route_inventory.py \
			tests/test_openapi_route_inventory.py \
			tests/test_operator_field_inventory.py \
			tests/test_ci_mount_parity.py \
			tests/test_retrieval_grounding_inventory.py \
			tests/test_no_hardcoded_domain_answers.py \
			tests/test_answer_verification_inventory.py \
			tests/test_assist_gates_registry.py \
			tests/test_spa_poll_modal_wiring.py \
			tests/test_assist_help_wiring.py \
			tests/test_assist_fix_no_double_capture.py \
			tests/test_ast_grep_rules.py \
			tests/test_test_db_isolation.py tests/test_route_id_params.py tests/test_session_reuse_after_error.py tests/test_next_actions_parity.py \
			tests/test_spa_status_pill_wiring.py \
			tests/test_spa_job_store_wiring.py \
			tests/test_spa_silent_catch_ratchet.py \
			tests/test_shell_backtick_substitution.py \
			tests/test_spa_a11y_wiring.py \
			tests/test_research_feed_wiring.py \
			tests/test_the_runtime_image_carries_the_labs_tests_17_1998.py \
			tests/test_integration_tests_ask_the_engine_on_their_own_db_17_2053.py \
			tests/test_route_ownership_inventory.py tests/test_no_public_ipv4_literals.py \
			tests/test_client_contract_parity_17_2183.py tests/test_ci_shard_17_2248.py \
			tests/test_dependabot_covers_every_image_17_2836.py tests/test_ci_supply_chain_is_pinned_17_2839.py \
			tests/test_requirements_lock_is_fresh_17_2840.py tests/test_ci_tool_versions_match_the_image_17_2843.py \
			tests/test_dockerignore_keeps_secrets_out_17_2844.py tests/test_security_policy_is_current_17_2845.py \
			tests/test_required_checks_run_on_every_pr_17_3154.py \
			tests/test_trivyignore_entries_expire_17_2846.py tests/test_scorecard_17_3040.py \
			tests/test_engine_version_plumbing_17_3060.py tests/test_release_workflow_17_3061.py tests/test_install_script_17_3062.py \
			tests/test_no_host_specific_config_17_3063.py tests/test_milvus_26_compose_17_3100.py tests/test_postgres_18_compose_17_3110.py \
			--noconftest -o addopts="" -p no:cacheprovider -q || exit 1; \
	else \
		printf '\033[1;33m⚠ host pytest not found — skipped the inventory scans (byte-equal gates above still ran). Full coverage: make test\033[0m\n'; \
	fi
	@printf '\033[1;32m✓ ci-tier-0 passed (static parity gates green)\033[0m\n'

lock: ## §17.2840 — re-compile the hash-locked graphs (requirements{,-torch,-dev,-ci}.lock) after any requirements*.txt change. Needs uv.
	@bash scripts/lock_requirements.sh

lint-migrations: ## §17.534 — enforce the single-statement migration rule (§17.140) on every new migration (>033). Pure-Python static gate; no docker, no DB. Part of ci-tier-0.
	@python3 scripts/lint_migrations.py

audit: _ensure_dev ## §17.97 — CVE scan against pinned deps via pip-audit (dev image). Scans requirements.txt + requirements-ci.txt + requirements-dev.txt. Non-zero exit on a known vulnerability; pass a tag through ARGS to ignore one (e.g. ARGS="--ignore-vuln GHSA-xxxx").
	@for f in requirements.txt requirements-ci.txt requirements-dev.txt; do \
		printf '\n\033[1;36m== pip-audit -r %s ==\033[0m\n' "$$f"; \
		docker exec $(CONTAINER) pip-audit --strict --disable-pip -r "/code/$$f" $(ARGS) || exit $$?; \
	done

## ──────────────────────────────────────────────
## Setup
## ──────────────────────────────────────────────

bootstrap: ## First-time setup: generate .env, create network/volumes, build + start stack
	@bash scripts/bootstrap.sh $(BOOTSTRAP_ARGS)

bootstrap-host: ## Audit I1: host-level setup audit (repo at ~/scaffold-engine, Docker data-root, ai-network pin, volume chown; layout per §17.214). Run BEFORE `make bootstrap` on a fresh host.
	@bash scripts/bootstrap-host.sh

bootstrap-host-check: ## Same as bootstrap-host, but read-only — no changes applied.
	@bash scripts/bootstrap-host.sh check

network-on: ## §17.3164 — let your phone and other devices at home use the engine (asks for your password ONCE, says why first)
	@bash scripts/lan_setup.sh on

network-off: ## §17.3164 — stop sharing the engine on your network (no password)
	@bash scripts/lan_setup.sh off

network-uninstall: ## §17.3164 — stop sharing and remove the firewall protection (one password prompt)
	@bash scripts/lan_setup.sh uninstall

network-status: ## §17.3164 — is the engine shared on your network, and is scaffold.local pointing here?
	@bash scripts/lan_setup.sh status

lan-name-install: ## §17.3163 — start the scaffold-lan-name user service (scaffold.local follows this computer's address; no sudo)
	@bash scripts/scaffold_lan_name.sh install

lan-name-uninstall: ## §17.3163 — stop and remove the scaffold-lan-name user service
	@bash scripts/scaffold_lan_name.sh uninstall

backup: ## §17.822 (C11) — full-state backup: pg_dump + Milvus toon_v2 export + manifest → .backups/<ts>/
	@bash scripts/backup.sh

restore: ## §17.822 (C11) — restore newest backup (or BACKUP=<ts>); pass YES=1 to skip the confirm
	@bash scripts/restore.sh $(BACKUP) $(if $(YES),--yes)

doctor: ## Health audit: probe every dep + verify key sync + cold-backup mount guard (read-only, 11 sections)
	@bash scripts/doctor.sh

doctor-explain: ## Same as doctor, but with a one-liner per check explaining what it verifies
	@bash scripts/doctor.sh --explain

apply-preset: ## §17.1002 — apply a tracked preset's keys into .env (idempotent, backs up). PRESET=tuned-cloud
	@bash scripts/apply_preset.sh $(PRESET)

model-portability: ## §17.1000 — how many models could serve each role? Fails when a role is down to one. Live model calls; run when the catalog moves.
	@printf '\033[1m▶ per-role model portability (live calls — see --dry-run for the trial count)\033[0m\n'
	@docker exec scaffold-orchestrator python scripts/model_portability.py $(ARGS)

init: ## Provider/model wizard: user-mode + compute profile + per-role provider + keys, update .env
	@bash scripts/init.sh

key-add: ## §17.807/810/2960 Mint a scoped API key (multi-user). Usage: make key-add LABEL="alice laptop" [OWNER=alice] [ROLE=user|admin] [SERVICE=1]
	@if [ -z "$(LABEL)" ]; then echo 'usage: make key-add LABEL="..." [OWNER=...] [ROLE=user|admin] [SERVICE=1]'; exit 2; fi
	@docker exec $(CONTAINER) python scripts/keyctl.py add --label "$(LABEL)" $(if $(OWNER),--owner "$(OWNER)") $(if $(ROLE),--role "$(ROLE)") $(if $(SERVICE),--service)

key-delegates: ## §17.2960 List the front-door (OWUI) users a service key has acted for
	@docker exec $(CONTAINER) python scripts/keyctl.py delegates

key-delegate-map: ## §17.2960 Give a front-door user an identity/role. Usage: make key-delegate-map SERVICE=owui USER_ID=<id> [ROLE=user|admin] [IDENTITY=...]
	@if [ -z "$(SERVICE)" ] || [ -z "$(USER_ID)" ]; then echo 'usage: make key-delegate-map SERVICE=<owner tag> USER_ID=<user id> [ROLE=user|admin] [IDENTITY=...]'; exit 2; fi
	@docker exec $(CONTAINER) python scripts/keyctl.py delegate-map --service "$(SERVICE)" --user "$(USER_ID)" $(if $(ROLE),--role "$(ROLE)") $(if $(IDENTITY),--identity "$(IDENTITY)")

sso-users: ## §17.3020 List the single sign-on (OIDC) subjects that have logged in, their role and live sessions
	@docker exec $(CONTAINER) python scripts/keyctl.py sso-users

sso-map: ## §17.3020 Give an SSO subject a role (admin only this way or via OIDC_ADMIN_*). Usage: make sso-map SUB=<sub> [ROLE=user|admin] [IDENTITY=...]
	@if [ -z "$(SUB)" ]; then echo 'usage: make sso-map SUB=<sub from make sso-users> [ROLE=user|admin] [IDENTITY=...]'; exit 2; fi
	@docker exec $(CONTAINER) python scripts/keyctl.py sso-map --subject "$(SUB)" $(if $(ROLE),--role "$(ROLE)") $(if $(IDENTITY),--identity "$(IDENTITY)")

sso-revoke: ## §17.3020 End every live SSO session of a subject. Usage: make sso-revoke SUB=<sub>
	@if [ -z "$(SUB)" ]; then echo 'usage: make sso-revoke SUB=<sub from make sso-users>'; exit 2; fi
	@docker exec $(CONTAINER) python scripts/keyctl.py sso-revoke --subject "$(SUB)"

quotas: ## §17.3033 Show the default per-principal quotas and every override
	@docker exec $(CONTAINER) python scripts/keyctl.py quotas

quota-set: ## §17.3033 Override one principal's quotas (0 = unlimited, none = default). Usage: make quota-set WHO=alice [CONCURRENT=2] [JOBS_PER_DAY=20] [USD_DAY=5] [USD_MONTH=50] [RESEARCH_PER_DAY=10]
	@if [ -z "$(WHO)" ]; then echo 'usage: make quota-set WHO=<identity> [CONCURRENT=n] [JOBS_PER_DAY=n] [USD_DAY=x] [USD_MONTH=x] [RESEARCH_PER_DAY=n]'; exit 2; fi
	@docker exec $(CONTAINER) python scripts/keyctl.py quota-set --identity "$(WHO)" $(if $(CONCURRENT),--concurrent "$(CONCURRENT)") $(if $(JOBS_PER_DAY),--jobs-per-day "$(JOBS_PER_DAY)") $(if $(USD_DAY),--usd-day "$(USD_DAY)") $(if $(USD_MONTH),--usd-month "$(USD_MONTH)") $(if $(RESEARCH_PER_DAY),--research-per-day "$(RESEARCH_PER_DAY)")

quota-clear: ## §17.3033 Put one principal back on the default quotas. Usage: make quota-clear WHO=alice
	@if [ -z "$(WHO)" ]; then echo 'usage: make quota-clear WHO=<identity>'; exit 2; fi
	@docker exec $(CONTAINER) python scripts/keyctl.py quota-clear --identity "$(WHO)"

key-list: ## §17.807 List scoped API keys. Usage: make key-list [ALL=1]
	@docker exec $(CONTAINER) python scripts/keyctl.py list $(if $(ALL),--all)

key-revoke: ## §17.807 Revoke a scoped API key. Usage: make key-revoke ID=3  (or LABEL="alice laptop")
	@docker exec $(CONTAINER) python scripts/keyctl.py revoke $(if $(ID),--id $(ID)) $(if $(LABEL),--label "$(LABEL)")

hooks-install: ## §17.393 — Activate repo git hooks (sets core.hooksPath=.githooks). Run once per clone. Pre-push then runs `make ci-tier-0`.
	@git config core.hooksPath .githooks
	@printf '\033[1;32m✓ git hooks activated\033[0m (core.hooksPath=.githooks). Pre-push now runs `make ci-tier-0`. Bypass a one-off with `git push --no-verify`.\n'

sync-valves: ## Wipe every saved api_key from pipelines/*/valves.json (the pipelines collect their own engine key, §17.3230)
	@bash scripts/sync_valves.sh

sync-api-key: ## Strict-sync SCAFFOLD_API_KEY across .env + ~/.bashrc (never the pipelines' valves; use: make sync-api-key [KEY=sk-...])
	@bash scripts/sync_api_key.sh $(KEY)

signin-link: ## §17.840 — print the one-click operator sign-in link for /ui (reads SCAFFOLD_API_KEY from .env)
	@key=$$(grep '^SCAFFOLD_API_KEY=' .env 2>/dev/null | head -1 | cut -d= -f2-); \
	if [ -n "$$key" ]; then \
		echo "http://localhost:8000/ui/#key=$$key"; \
	else \
		echo "No SCAFFOLD_API_KEY in .env — run 'make bootstrap' first." >&2; exit 1; \
	fi

costs: ## Top-N most-expensive jobs from llm_call_logs (J.3) — defaults to 10 (use: make costs [N=20])
	@bash scripts/costs_rollup.sh

reindex: ## Re-embed the toon_v2 corpus (after switching MODEL_EMBEDDER_PIPELINE)
	docker exec -it $(CONTAINER) python scripts/reindex.py $(REINDEX_ARGS)

## ──────────────────────────────────────────────
## Project convenience (Sprint U.4)
## ──────────────────────────────────────────────

idea: ## Submit an idea via scaffold project new (use: make idea TEXT="...")
	@if [ -z "$(TEXT)" ]; then \
		echo "Usage: make idea TEXT=\"your idea here\""; \
		exit 2; \
	fi
	docker exec $(CONTAINER) sh -c "cd /code/cli && python -m scaffold_cli.main project new \"$(TEXT)\""

resume: ## Resume a project via scaffold project resume (use: make resume ID=<nickname-or-uuid>)
	@if [ -z "$(ID)" ]; then \
		echo "Usage: make resume ID=<nickname-or-uuid>"; \
		exit 2; \
	fi
	docker exec $(CONTAINER) sh -c "cd /code/cli && python -m scaffold_cli.main project resume $(ID)"

explain: ## Explain a job status (use: make explain STATUS=<name>; omit for the list)
	@if [ -z "$(STATUS)" ]; then \
		docker exec $(CONTAINER) sh -c "cd /code/cli && python -m scaffold_cli.main explain"; \
	else \
		docker exec $(CONTAINER) sh -c "cd /code/cli && python -m scaffold_cli.main explain $(STATUS)"; \
	fi

whatnow: ## Show every job that needs attention + its recommended next step
	docker exec $(CONTAINER) sh -c "cd /code/cli && python -m scaffold_cli.main whatnow"

confirm: ## Confirm a job (use: make confirm ID=<nickname-or-uuid> [CHAIN=1])
	@if [ -z "$(ID)" ]; then \
		echo "Usage: make confirm ID=<nickname-or-uuid> [CHAIN=1]"; \
		exit 2; \
	fi
	docker exec $(CONTAINER) sh -c "cd /code/cli && python -m scaffold_cli.main confirm $(ID) $(if $(CHAIN),--chain,)"

retry: ## Retry a failed/blocked node (use: make retry ID=<id> NODE=<key>)
	@if [ -z "$(ID)" ] || [ -z "$(NODE)" ]; then \
		echo "Usage: make retry ID=<job_id> NODE=<node_key>"; \
		exit 2; \
	fi
	docker exec $(CONTAINER) sh -c "cd /code/cli && python -m scaffold_cli.main exec retry $(ID) $(NODE)"

skip: ## Mark a node as skipped (use: make skip ID=<id> NODE=<key>)
	@if [ -z "$(ID)" ] || [ -z "$(NODE)" ]; then \
		echo "Usage: make skip ID=<job_id> NODE=<node_key>"; \
		exit 2; \
	fi
	docker exec $(CONTAINER) sh -c "cd /code/cli && python -m scaffold_cli.main skip $(ID) $(NODE)"

node-logs: ## Show per-node DAG state for a job (vs `make logs` which tails the container)
	@if [ -z "$(ID)" ]; then \
		echo "Usage: make node-logs ID=<job_id>"; \
		echo "(For container-wide logs use 'make logs' / 'make logs-jobs'.)"; \
		exit 2; \
	fi
	docker exec $(CONTAINER) sh -c "cd /code/cli && python -m scaffold_cli.main logs $(ID)"

config: ## Show orchestrator config (use: make config; or make config FILTER=model)
	@if [ -z "$(FILTER)" ]; then \
		docker exec $(CONTAINER) sh -c "cd /code/cli && python -m scaffold_cli.main config show"; \
	else \
		docker exec $(CONTAINER) sh -c "cd /code/cli && python -m scaffold_cli.main config show --filter $(FILTER)"; \
	fi

openapi-snapshot: ## Regenerate docs/openapi.json from the WORKING TREE (a throwaway dev container — the live container may be the prod image and would snapshot the old routes, §17.1081)
	@docker run --rm --network ai-network --env-file .env -e LOG_FILE= -e DATABASE_URL="$$(docker exec $(CONTAINER) printenv DATABASE_URL)" \
		--user $$(id -u):$$(id -g) -e HOME=/tmp -v $(CURDIR):/code -w /code scaffold-engine:dev \
		sh -c 'python scripts/openapi_snapshot.py' 2>/dev/null > docs/openapi.json.tmp && \
		python3 -c "import json,sys; json.load(open('docs/openapi.json.tmp'))" && \
		mv docs/openapi.json.tmp docs/openapi.json && \
		echo "Wrote docs/openapi.json ($$(wc -c < docs/openapi.json) bytes)."

# §17.2063 — this used to `docker exec` into the LIVE orchestrator, whose /code is
# the main checkout (or the prod image), not the tree being checked: from a
# worktree it reported "docs/openapi.json is missing", and from the main checkout
# it compared the RUNNING app's routes rather than the branch's. It now checks
# the WORKING TREE the way CI's §17.175 step does (no .env, no services, no
# network) in a throwaway dev container — the sibling of openapi-snapshot.
openapi-check: _ensure_dev_image ## Verify docs/openapi.json matches the WORKING TREE's spec, SHAPES included (throwaway dev container, no .env, no network — what CI's §17.175 step runs; §17.2063). The route-path half is static and runs in ci-tier-0 (§17.942).
	@docker run --rm --network none -e SCAFFOLD_API_KEY=openapi-check -e LOG_FILE= -e HOME=/tmp \
		-e PYTHONDONTWRITEBYTECODE=1 --user $$(id -u):$$(id -g) -v $(CURDIR):/code:ro -w /code \
		scaffold-engine:dev python scripts/openapi_snapshot.py --check

sync-schemas: ## Refresh sdk/scaffold_client/schemas.py from app/schemas.py (byte-equal vendor)
	cp app/schemas.py sdk/scaffold_client/schemas.py
	@echo "Vendored sdk/scaffold_client/schemas.py from app/schemas.py."

check-schemas: ## §17.186 — Verify sdk/scaffold_client/schemas.py is byte-equal to app/schemas.py (CI gate)
	@if ! diff -q app/schemas.py sdk/scaffold_client/schemas.py >/dev/null 2>&1; then \
		printf '\033[1;31m✗ sdk/scaffold_client/schemas.py has drifted from app/schemas.py.\033[0m\n'; \
		printf '\033[2m  Diff (first 40 lines):\033[0m\n'; \
		diff -u app/schemas.py sdk/scaffold_client/schemas.py | head -40 || true; \
		printf '\033[1;33m  Fix: `make sync-schemas` then commit the regenerated file.\033[0m\n'; \
		exit 1; \
	fi
	@echo "✓ sdk/scaffold_client/schemas.py is in sync with app/schemas.py."

sync-sse-events: ## §17.190 — Refresh pipelines/_vendor/_sse_events.py from app/sse_events.py (byte-equal vendor)
	cp app/sse_events.py pipelines/_vendor/_sse_events.py
	@echo "Vendored pipelines/_vendor/_sse_events.py from app/sse_events.py."

check-sse-events: ## §17.190 — Verify pipelines/_vendor/_sse_events.py is byte-equal to app/sse_events.py (CI gate)
	@if ! diff -q app/sse_events.py pipelines/_vendor/_sse_events.py >/dev/null 2>&1; then \
		printf '\033[1;31m✗ pipelines/_vendor/_sse_events.py has drifted from app/sse_events.py.\033[0m\n'; \
		printf '\033[2m  Diff (first 40 lines):\033[0m\n'; \
		diff -u app/sse_events.py pipelines/_vendor/_sse_events.py | head -40 || true; \
		printf '\033[1;33m  Fix: `make sync-sse-events` then commit the regenerated file.\033[0m\n'; \
		exit 1; \
	fi
	@echo "✓ pipelines/_vendor/_sse_events.py is in sync with app/sse_events.py."

sync-next-actions: ## §17.195 — Refresh pipelines/_vendor/_next_actions.py from sdk/scaffold_client/next_actions.py (byte-equal vendor)
	cp sdk/scaffold_client/next_actions.py pipelines/_vendor/_next_actions.py
	@echo "Vendored pipelines/_vendor/_next_actions.py from sdk/scaffold_client/next_actions.py."

check-next-actions: ## §17.195 — Verify pipelines/_vendor/_next_actions.py is byte-equal to sdk/scaffold_client/next_actions.py (CI gate)
	@if ! diff -q sdk/scaffold_client/next_actions.py pipelines/_vendor/_next_actions.py >/dev/null 2>&1; then \
		printf '\033[1;31m✗ pipelines/_vendor/_next_actions.py has drifted from sdk/scaffold_client/next_actions.py.\033[0m\n'; \
		printf '\033[2m  Diff (first 40 lines):\033[0m\n'; \
		diff -u sdk/scaffold_client/next_actions.py pipelines/_vendor/_next_actions.py | head -40 || true; \
		printf '\033[1;33m  Fix: `make sync-next-actions` then commit the regenerated file.\033[0m\n'; \
		exit 1; \
	fi
	@echo "✓ pipelines/_vendor/_next_actions.py is in sync with sdk/scaffold_client/next_actions.py."

sync-run-outcome: ## §17.2796 — Refresh pipelines/_vendor/_run_outcome.py from sdk/scaffold_client/run_outcome.py (byte-equal vendor)
	cp sdk/scaffold_client/run_outcome.py pipelines/_vendor/_run_outcome.py
	@echo "Vendored pipelines/_vendor/_run_outcome.py from sdk/scaffold_client/run_outcome.py."

check-run-outcome: ## §17.2796 — Verify pipelines/_vendor/_run_outcome.py is byte-equal to sdk/scaffold_client/run_outcome.py (CI gate)
	@if ! diff -q sdk/scaffold_client/run_outcome.py pipelines/_vendor/_run_outcome.py >/dev/null 2>&1; then \
		printf '\033[1;31m✗ pipelines/_vendor/_run_outcome.py has drifted from sdk/scaffold_client/run_outcome.py.\033[0m\n'; \
		diff -u sdk/scaffold_client/run_outcome.py pipelines/_vendor/_run_outcome.py | head -40 || true; \
		printf '\033[1;33m  Fix: `make sync-run-outcome` then commit the regenerated file.\033[0m\n'; \
		exit 1; \
	fi
	@echo "✓ pipelines/_vendor/_run_outcome.py is in sync with sdk/scaffold_client/run_outcome.py."

ci-tier-2: ## §17.247 — Integration check: full-stack doctor + drift gate + golden retrieval gate (§17.550 corpus set, floors cov5>=70%/mrr>=0.55) + bench regression gates (§17.352). Runs locally OR via self-hosted CI; requires the orchestrator + Milvus + Postgres + Redis + Ollama stack to be live.
	@set -euo pipefail; \
	printf '\033[1;36m== §17.247 tier 2 — full-stack integration ==\033[0m\n'; \
	printf '\033[1;36m-- step 1/6: orchestrator /health --\033[0m\n'; \
	if ! curl -sf --max-time 5 http://localhost:8000/health >/dev/null; then \
		printf '\033[1;31m✗ orchestrator /health unreachable\033[0m  Fix: docker compose up -d scaffold-orchestrator\n'; \
		exit 1; \
	fi; \
	echo "  ✓ orchestrator healthy"; \
	printf '\033[1;36m-- step 2/6: make doctor (whole-cloth) --\033[0m\n'; \
	$(MAKE) doctor; \
	printf '\033[1;36m-- step 3/6: make check-rerank-drift --\033[0m\n'; \
	$(MAKE) check-rerank-drift; \
	printf '\033[1;36m-- step 4/6: golden retrieval sidecar --\033[0m\n'; \
	$(MAKE) retrieval-golden; \
	printf '\033[1;36m-- step 5/6: bench regression gates (§17.352) --\033[0m\n'; \
	$(MAKE) bench-check; \
	printf '\033[1;36m-- step 6/6: local-runner loop end to end (§17.1153) --\033[0m\n'; \
	$(MAKE) test-runner-loop; \
	printf '\033[1;32mAll tier 2 checks passed.\033[0m\n'

retrieval-golden: ## §17.2249 — the golden retrieval gate (§17.550 corpus set, floors cov5>=70%/mrr>=0.55) on the LIVE corpus, read-only: corpus write guard on, Redis dead. ci-tier-2 step 4 and the nightly run it.
	@set -euo pipefail; \
	mkdir -p /tmp/ci-tier-2; rm -f /tmp/ci-tier-2/retrieval_report_ci_tier_2.json; \
	docker run --rm \
		--network ai-network \
		--env-file .env \
		--memory 6g \
		--user 1000:1000 \
		-e HF_HUB_OFFLINE=1 $(_EVAL_GUARD_ENV) \
		-e HF_HOME=/sidecar-hf \
		-v "$$PWD:/code:ro" \
		-v /tmp/ci-tier-2:/host-tmp \
		-v scaffold-engine_hf-cache:/sidecar-hf:ro \
		-w /code \
		scaffold-engine:dev \
		python3 scripts/score_retrieval.py \
			--golden tests/fixtures/golden_set_corpus.json \
			--output /host-tmp/retrieval_report_ci_tier_2.json \
		2>&1 | grep -vE "reranker_decision|provenance_fetch_failed|Loading weights" | tail -15; \
	python3 -c "import json,sys,os; \
	d=json.load(open('/tmp/ci-tier-2/retrieval_report_ci_tier_2.json')); \
	c5=d['coverage_at_5']; c10=d['coverage_at_10']; mrr=d['mean_title_mrr']; \
	min5=float(os.environ.get('RETRIEVAL_MIN_COV5','0.70')); \
	minmrr=float(os.environ.get('RETRIEVAL_MIN_MRR','0.55')); \
	print('  coverage_at_5=%.1f%%  coverage_at_10=%.1f%%  mean_mrr=%.3f  (§17.550 corpus set; floors cov5>=%.0f%% mrr>=%.2f)' % (c5*100,c10*100,mrr,min5*100,minmrr)); \
	sys.exit(0 if (c5>=min5 and mrr>=minmrr) else 1)" \
	|| { printf '\033[1;31m✗ retrieval quality below floor — corpus golden set §17.550 (override: RETRIEVAL_MIN_COV5 / RETRIEVAL_MIN_MRR)\033[0m\n'; exit 1; };

# §17.3053 — where make retrieval-golden-v2 leaves its report (scripts/nightly_evals.sh keeps it from there).
RETRIEVAL_V2_REPORT_DIR ?= /tmp/ci-tier-2
retrieval-golden-v2: ## §17.3053 — the harder v2 retrieval set (tests/fixtures/golden_set.json) on the LIVE corpus, read-only like retrieval-golden. REPORT-ONLY: exits 0 below a floor unless RETRIEVAL_V2_MIN_COV5 / RETRIEVAL_V2_MIN_MRR are set. The nightly runs it.
	@set -euo pipefail; \
	mkdir -p "$(RETRIEVAL_V2_REPORT_DIR)"; rm -f "$(RETRIEVAL_V2_REPORT_DIR)/retrieval_report_v2.json"; \
	docker run --rm \
		--network ai-network \
		--env-file .env \
		--memory 6g \
		--user 1000:1000 \
		-e HF_HUB_OFFLINE=1 $(_EVAL_GUARD_ENV) \
		-e HF_HOME=/sidecar-hf \
		-v "$$PWD:/code:ro" \
		-v "$(RETRIEVAL_V2_REPORT_DIR):/host-tmp" \
		-v scaffold-engine_hf-cache:/sidecar-hf:ro \
		-w /code \
		scaffold-engine:dev \
		python3 scripts/score_retrieval.py \
			--golden tests/fixtures/golden_set.json \
			--output /host-tmp/retrieval_report_v2.json \
		2>&1 | grep -vE "reranker_decision|provenance_fetch_failed|Loading weights" | tail -15; \
	python3 -c "import json,sys,os; \
	d=json.load(open('$(RETRIEVAL_V2_REPORT_DIR)/retrieval_report_v2.json')); \
	c5=d['coverage_at_5']; c10=d['coverage_at_10']; mrr=d['mean_title_mrr']; \
	f5=os.environ.get('RETRIEVAL_V2_MIN_COV5','').strip(); fm=os.environ.get('RETRIEVAL_V2_MIN_MRR','').strip(); \
	low=[n for n,v,f in (('cov5',c5,f5),('mrr',mrr,fm)) if f and v<float(f)]; \
	floors=', '.join(n+'>='+f for n,f in (('cov5',f5),('mrr',fm)) if f) or 'none set, report-only'; \
	print('  coverage_at_5=%.1f%%  coverage_at_10=%.1f%%  mean_mrr=%.3f  (§17.3053 v2 set; floors: %s)' % (c5*100,c10*100,mrr,floors)); \
	sys.exit(1 if low else 0)" \
	|| { printf '\033[1;31m✗ v2 retrieval below a floor you set, or no report — golden_set.json §17.3053 (RETRIEVAL_V2_MIN_COV5 / RETRIEVAL_V2_MIN_MRR)\033[0m\n'; exit 1; };

check-tuned-picks: ## §17.1174 — Verify the tuned cloud picks agree across presets/tuned-cloud.env ↔ the SPA wizard's CLOUD_PICKS ↔ the docker-compose opt-in comment (CI gate; they had drifted on 4 of 9 roles)
	@python3 scripts/check_tuned_picks.py

check-rerank-drift: ## §17.245 — Verify MODEL_RERANKER default matches across Dockerfile ARG ↔ app/config.py ↔ .env.example (CI gate; mirrors doctor section 12)
	@DKR=$$(grep -E '^ARG MODEL_RERANKER=' Dockerfile | head -1 | sed 's/^ARG MODEL_RERANKER=//'); \
	CFG=$$(grep -E '^    model_reranker: str = ' app/config.py | head -1 | sed 's/^    model_reranker: str = "\(.*\)"$$/\1/'); \
	ENV=$$(grep -E '^# MODEL_RERANKER=' .env.example | head -1 | sed 's/^# MODEL_RERANKER=//'); \
	if [ -z "$$DKR" ] || [ -z "$$CFG" ] || [ -z "$$ENV" ]; then \
		printf '\033[1;31m✗ failed to extract MODEL_RERANKER from one of the 3 sites:\033[0m\n'; \
		printf '  Dockerfile  : [%s]\n' "$$DKR"; \
		printf '  config.py   : [%s]\n' "$$CFG"; \
		printf '  .env.example: [%s]\n' "$$ENV"; \
		printf '\033[1;33m  Fix: a grep regex has drifted; restore the canonical line shape or update this make target.\033[0m\n'; \
		exit 1; \
	fi; \
	if [ "$$DKR" = "$$CFG" ] && [ "$$CFG" = "$$ENV" ]; then \
		printf '✓ MODEL_RERANKER default agrees across 3 sites: %s\n' "$$DKR"; \
	else \
		printf '\033[1;31m✗ MODEL_RERANKER default drift across 3 sites:\033[0m\n'; \
		printf '  Dockerfile  : %s\n' "$$DKR"; \
		printf '  config.py   : %s\n' "$$CFG"; \
		printf '  .env.example: %s\n' "$$ENV"; \
		printf '\033[1;33m  Fix: pick the canonical value (typically settings.model_reranker in app/config.py:173) and update the other 2.\033[0m\n'; \
		exit 1; \
	fi

check-version: ## §17.854/§17.2794 — Verify the version agrees across pyproject.toml ↔ app/main.py ↔ sdk/scaffold_client/_version.py (the SDK's single source; sdk+cli pyproject must stay dynamic). It had read sdk/pyproject.toml and was blind to _version.py lagging at 1.4.0.
	@PP=$$(grep -E '^version = ' pyproject.toml | head -1 | sed 's/^version = "\(.*\)"$$/\1/'); \
	APP=$$(grep -E '^    version="' app/main.py | head -1 | sed 's/^    version="\(.*\)",$$/\1/'); \
	SDK=$$(grep -E '^__version__ = ' sdk/scaffold_client/_version.py | head -1 | sed 's/^__version__ = "\(.*\)"$$/\1/'); \
	CLI=$$(grep -E '^__version__ = ' cli/scaffold_cli/__init__.py | head -1 | sed 's/^__version__ = "\(.*\)"$$/\1/'); \
	if [ -z "$$PP" ] || [ -z "$$APP" ] || [ -z "$$SDK" ] || [ -z "$$CLI" ]; then \
		printf '\033[1;31m✗ failed to extract version from one of the sites:\033[0m\n'; \
		printf '  pyproject.toml                  : [%s]\n' "$$PP"; \
		printf '  app/main.py                     : [%s]\n' "$$APP"; \
		printf '  sdk/scaffold_client/_version.py : [%s]\n' "$$SDK"; \
		printf '  cli/scaffold_cli/__init__.py    : [%s]\n' "$$CLI"; \
		printf '\033[1;33m  Fix: a grep regex has drifted; restore the canonical line shape or update this make target.\033[0m\n'; \
		exit 1; \
	fi; \
	for P in sdk/pyproject.toml cli/pyproject.toml; do \
		if grep -qE '^version = "' $$P || ! grep -qE '^dynamic = \["version"\]' $$P; then \
			printf '\033[1;31m✗ %s must take its version from the package (dynamic = ["version"]), not a second literal\033[0m\n' "$$P"; \
			exit 1; \
		fi; \
	done; \
	if [ "$$PP" = "$$APP" ] && [ "$$APP" = "$$SDK" ]; then \
		printf '✓ version agrees across 3 sites: %s (cli %s, single-sourced)\n' "$$PP" "$$CLI"; \
	else \
		printf '\033[1;31m✗ version drift across 3 sites:\033[0m\n'; \
		printf '  pyproject.toml                  : %s\n' "$$PP"; \
		printf '  app/main.py                     : %s\n' "$$APP"; \
		printf '  sdk/scaffold_client/_version.py : %s\n' "$$SDK"; \
		printf '\033[1;33m  Fix: pick the release version (typically the latest git tag) and update all 3.\033[0m\n'; \
		exit 1; \
	fi

## ──────────────────────────────────────────────
## Build & Ops
## ──────────────────────────────────────────────

#: §17.3060 — ENGINE_COMMIT / ENGINE_VERSION for a build, read from the checkout when the recipe runs (not at parse).
ENGINE_VERSION_ENV = ENGINE_COMMIT="$$(bash scripts/engine_version.sh commit)" ENGINE_VERSION="$$(bash scripts/engine_version.sh version)"

build: ## Rebuild scaffold-engine:${SCAFFOLD_IMAGE_TAG:-local} (prod) and restart orchestrator. §17.2198: dumps Postgres to .backups/predeploy/ first. Explicit rebuild gate — `compose up` no longer auto-rebuilds. §17.875: refuses while assist turns are IN FLIGHT (a restart kills their background drivers mid-conversation); override with FORCE_BUILD=1.
	@# §17.3000 — the in-flight refusal lives in one script, shared with `make deploy`
	@bash scripts/assist_inflight_check.sh
	@# §17.2198 — a copy of the database before the new orchestrator migrates it in place
	@bash scripts/predeploy_dump.sh
	@# §17.1409 — the rehearsal sandbox the engine runs settings drafts in; up FIRST, so a
	@# deploy never leaves the orchestrator pointing at a sandbox that is not there
	$(COMPOSE) up -d --build scaffold-rehearsal
	@# §17.1765 — and the engine-test sandbox, built from the same source as the orchestrator it tests for
	$(COMPOSE) up -d --build scaffold-enginetest
	@# §17.3060 — the image carries the commit it was built from (scripts/engine_version.sh → build args)
	$(ENGINE_VERSION_ENV) $(COMPOSE) up -d --build $(CONTAINER)
	@$(MAKE) --no-print-directory prune-images

# §17.3000 — ONE command for a deploy. `make build` above names three services; `make deploy` brings every service of
# every compose profile the stack runs onto this checkout (pulls pinned images, backs up the open-webui volume when
# its image changes, rebuilds a sidecar only when docker/<sidecar>/ changed, recreates whatever changed) and then
# runs the post-deploy smoke test, failing when any line FAILs. Details: scripts/deploy.sh, scripts/deploy_smoke.sh.
deploy: ## One-command deploy of the whole running stack + automatic post-deploy smoke test (§17.3000). FORCE_DEPLOY=1 overrides the in-flight refusal; DEPLOY_PROFILES=a,b pins the profiles.
	@bash scripts/deploy.sh
	@$(MAKE) --no-print-directory prune-images

deploy-smoke: ## Post-deploy smoke test only: PASS/FAIL per check, nonzero on any FAIL (§17.3000). SINCE=<time> limits the log checks.
	@bash scripts/deploy_smoke.sh $(if $(SINCE),--since "$(SINCE)")

phoenix-auth: ## §17.3190 — protect Phoenix in one step: generate its sign-in secrets into .env (backed up first), restart it, mint and save the engine's key (make deploy does this by itself). Prints no secret.
	@bash -c '. scripts/deploy_lib.sh && dl_resolve && dl_phoenix_auth_now'

phoenix-key: ## Mint the Phoenix SYSTEM API key the span exporter sends (auth on: PHOENIX_SECRET + PHOENIX_ADMIN_PASSWORD in .env) (§17.3071). NAME=<key name>
	@python3 scripts/phoenix_key.py $(if $(NAME),--name "$(NAME)")

#: §17.1180e — every `make build` and every dev-image rebuild leaves the
#: PREVIOUS image untagged. Nothing removed them, so they accumulated: 96
#: dangling images had piled up before anyone looked, and removing them
#: together returned 33 GB — three times what `UniqueSize` predicted, because
#: layers shared between siblings stop being shared once the siblings go.
#: `until=` is the safety: only dangling images OLDER than the window go, so a
#: build running concurrently in another shell cannot have its just-written
#: layers pulled out from under it. Today's builds are cleaned by tomorrow's.
#: Tagged images are NEVER touched, and neither is anything backing a container
#: (even a stopped one) — `docker image prune` refuses both by design.
PRUNE_UNTIL ?= 24h
#: §17.2841 — and the BUILD CACHE: 910 entries / 15.6 GB, all reclaimable, on 2026-12-12 (it filled / once, the
#: filesystem Postgres, Milvus and the backups live on). Entries unused for BUILDER_PRUNE_UNTIL go; a build in
#: flight keeps its fresh layers. Belt-and-braces: the durable control is the daemon's builder GC (operator step).
BUILDER_PRUNE_UNTIL ?= 72h

prune-images: ## Remove DANGLING images older than $(PRUNE_UNTIL) (never tagged ones) and build cache unused for $(BUILDER_PRUNE_UNTIL). Runs automatically after `make build`; SKIP_PRUNE=1 to opt out.
	@if [ -n "$$SKIP_PRUNE" ]; then \
		printf '  (image prune skipped: SKIP_PRUNE set)\n'; \
	else \
		out=$$(docker image prune -f --filter "until=$(PRUNE_UNTIL)" 2>/dev/null | tail -1); \
		case "$$out" in \
			*"0B"|"") printf '  no dangling images older than $(PRUNE_UNTIL)\n' ;; \
			*) printf '\033[1;32m  ✓ pruned dangling images — %s\033[0m\n' "$$out" ;; \
		esac; \
		bout=$$(docker builder prune -f --filter "until=$(BUILDER_PRUNE_UNTIL)" 2>/dev/null | tail -1); \
		case "$$bout" in \
			*[!0-9.]0B|"") printf '  no build cache older than $(BUILDER_PRUNE_UNTIL)\n' ;; \
			*) printf '\033[1;32m  ✓ pruned build cache — %s\033[0m\n' "$$bout" ;; \
		esac; \
	fi

build-dev: ## Rebuild scaffold-engine:dev and restart orchestrator under the dev overlay.
	$(COMPOSE) -f docker-compose.yml -f docker-compose.dev.yml up -d --build $(CONTAINER)

logs: ## Tail orchestrator logs (last 50 lines)
	docker logs $(CONTAINER) --tail=50

logs-follow: ## Follow orchestrator logs in real time
	docker logs $(CONTAINER) -f

logs-errors: ## Show only ERROR + WARNING lines from the last 500
	@docker logs $(CONTAINER) --tail=500 2>&1 | python3 -c "import json,sys; [print(l) for l in sys.stdin if any(t in l for t in ['\"error\"','\"warning\"','ERROR','WARNING','Traceback'])]"

logs-jobs: ## Show job-lifecycle events from the last 500 lines
	@docker logs $(CONTAINER) --tail=500 2>&1 | python3 -c "import sys; [print(l) for l in sys.stdin if any(t in l for t in ['job_created','job_failed','job_autocompleted','job_refined','dag_generated','pipeline_completed','node_execution','stale_job_cleaned'])]"

logs-research: ## Show research-agent events from the last 500 lines
	@docker logs $(CONTAINER) --tail=500 2>&1 | python3 -c "import sys; [print(l) for l in sys.stdin if any(t in l for t in ['research_started','research_complete','research_resumed','iteration_','search_complete','extraction_complete','ingestion_complete','convergence','awaiting_reply','contradictions_detected'])]"

logs-since: ## Show logs since a given timestamp (use: make logs-since SINCE=1h, or SINCE='2026-05-07T16:00:00')
	@if [ -z "$(SINCE)" ]; then \
		echo "Usage: make logs-since SINCE=<duration-or-iso-timestamp>"; \
		echo "Examples: make logs-since SINCE=1h    make logs-since SINCE=10m"; \
		exit 2; \
	fi
	docker logs $(CONTAINER) --since=$(SINCE)

restart: ## Restart the orchestrator (no rebuild)
	$(COMPOSE) restart $(CONTAINER)

dev-up: ## Bring up orchestrator with the dev image (mounts pipelines/, Dockerfile, .github/)
	$(COMPOSE) -f docker-compose.yml -f docker-compose.dev.yml up -d $(CONTAINER)

clean-pyc: ## Drop stale .pyc / __pycache__ in repo and inside the dev container
	find . -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
	find . -name '*.pyc' -delete 2>/dev/null || true
	-docker exec $(CONTAINER) find /code -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null
	@echo "Removed .pyc / __pycache__ from host and container."

## ──────────────────────────────────────────────
## API Operations
## ──────────────────────────────────────────────

clean: ## Cleanup stale jobs via API
	@if [ -z "$(API_KEY)" ]; then \
		echo "ERROR: Set SCAFFOLD_API_KEY env var first"; \
		exit 1; \
	fi
	curl -s -X POST $(API_URL)/jobs/cleanup \
		-H "X-API-Key: $(API_KEY)" | python3 -m json.tool

status: ## Query /status: status counts table + recent jobs + next-step hint
	@if [ -z "$(API_KEY)" ]; then \
		echo "ERROR: Set SCAFFOLD_API_KEY env var first"; \
		exit 1; \
	fi
	@curl -s $(API_URL)/status -H "X-API-Key: $(API_KEY)" | python3 scripts/render_status.py

status-raw: ## Query /status and dump raw JSON (machine-readable form of `make status`)
	@if [ -z "$(API_KEY)" ]; then \
		echo "ERROR: Set SCAFFOLD_API_KEY env var first"; \
		exit 1; \
	fi
	@curl -s $(API_URL)/status -H "X-API-Key: $(API_KEY)" | python3 -m json.tool

health: ## Query /health (key-less = liveness only; the per-dependency detail needs the key, sent via scripts/engine_key.sh — §17.2940)
	@. scripts/engine_key.sh && scaffold_curl -s $(API_URL)/health | python3 -m json.tool

## ──────────────────────────────────────────────
## Help
## ──────────────────────────────────────────────

help: ## Show this help
	@# §17.247 — added 0-9 to the target-name character class so digit-bearing
	@# names (ci-tier-2, etc.) surface in `make help`.
	@grep -E '^[a-zA-Z0-9_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

.DEFAULT_GOAL := help


# ── §17.1057 — developer tooling (host binaries in ~/.local/bin, Python tools in
# ~/.local/share/scaffold-devtools; dev-image tools pinned in requirements-dev.txt).
DEVTOOLS_VENV ?= $(HOME)/.local/share/scaffold-devtools
THROWAWAY_DEV = docker run --rm --network ai-network --env-file .env --user $$(id -u):$$(id -g) \
	-v $(CURDIR)/app:/code/app:ro -v $(CURDIR)/tests:/code/tests:ro -v $(CURDIR)/pipelines:/code/pipelines:ro \
	-v $(CURDIR)/presets:/code/presets:ro -v $(CURDIR)/pyproject.toml:/code/pyproject.toml:ro -v $(CURDIR)/db:/code/db:ro \
	-v $(CURDIR)/sdk:/code/sdk:ro -v $(CURDIR)/cli:/code/cli:ro -v $(CURDIR)/scripts:/code/scripts:ro -v $(CURDIR)/docs:/code/docs:ro \
	-v $(CURDIR)/.env.example:/code/.env.example:ro -e MILVUS_URI=$(DEAD_MILVUS_URI) -w /code

check-ast-grep: ## §17.1057 — structural rules in rules/ast-grep (errors fail; warnings advisory). Part of ci-tier-0. Needs `ast-grep` (pip: ast-grep-cli) on PATH.
	@python3 scripts/ast_grep_gate.py

lint-imports: ## §17.1057 — module-boundary contracts (.importlinter); grimp parses source, no app deps. Part of ci-tier-0.
	@command -v lint-imports >/dev/null 2>&1 || { printf '\033[1;31m✗ import-linter not installed — pip install import-linter==2.17\033[0m\n'; exit 1; }
	@PYTHONPATH=$(CURDIR) lint-imports >/tmp/lint-imports.out 2>&1 && printf '\033[1;32m✓ import contracts kept\033[0m\n' || { cat /tmp/lint-imports.out; exit 1; }

check-openapi-breaking: ## §17.1057 — breaking-change diff of docs/openapi.json against origin/main (oasdiff). Part of ci-tier-0; skips when origin/main is unavailable.
	@command -v oasdiff >/dev/null 2>&1 || { printf '\033[1;31m✗ oasdiff not installed — release binary from github.com/oasdiff/oasdiff\033[0m\n'; exit 1; }
	@if git show origin/main:docs/openapi.json >/tmp/openapi.main.json 2>/dev/null; then \
		if python3 scripts/openapi_breaking_gate.py /tmp/openapi.main.json docs/openapi.json >/tmp/oasdiff.out 2>&1; then \
			cat /tmp/oasdiff.out; \
		else cat /tmp/oasdiff.out; exit 1; fi; \
	else printf '\033[2m  openapi breaking-change check skipped (no origin/main)\033[0m\n'; fi

typecheck: ## §17.1057 — pyright basic mode over the assist gate modules (pyrightconfig.json)
	pyright

mutate: ## §17.1057 — mutation testing over the gate modules (pyproject [tool.mutmut]) in the dev image. Slow; writes mutants/ (gitignored).
	docker run --rm --network ai-network --env-file .env --user $$(id -u):$$(id -g) -e HOME=/tmp -e PYTHONPATH= -v $(CURDIR):/work -w /work scaffold-engine:dev \
		sh -c 'mutmut run --max-children $(or $(MUTATE_WORKERS),1) $(ARGS) ; mutmut results'  # PYTHONPATH= : the image pins /code, which would shadow mutants/. One worker: parallel workers reported 100% survival (§17.1057b)

dead-code: ## §17.1057 — vulture report (min confidence 80) with scripts/vulture_whitelist.py
	vulture app scripts/vulture_whitelist.py --min-confidence 80 $(ARGS)

profile-mem: ## §17.1057 — memray a test selection in the dev image: make profile-mem TEST=tests/test_x.py
	$(THROWAWAY_DEV) -v $(CURDIR)/.profiles:/code/.profiles scaffold-engine:dev sh -c \
		'python -m memray run -o /code/.profiles/memray-$$(date +%s).bin -m pytest -q --timeout=120 -o cache_dir=/tmp/pc $(TEST) && ls -la /code/.profiles | tail -2'

profile-cpu: ## §17.1057 — pyinstrument a test selection in the dev image: make profile-cpu TEST=tests/test_x.py
	$(THROWAWAY_DEV) -v $(CURDIR)/.profiles:/code/.profiles scaffold-engine:dev sh -c \
		'pyinstrument -r html -o /code/.profiles/pyinstrument-$$(date +%s).html -m pytest -q --timeout=120 -o cache_dir=/tmp/pc $(TEST) >/dev/null; ls -la /code/.profiles | tail -1'

spy: ## §17.1057 — py-spy dump of the live orchestrator's stacks (needs ptrace: run `docker exec` path if the host refuses)
	@pid=$$(docker inspect $(CONTAINER) --format '{{.State.Pid}}'); py-spy dump --pid $$pid $(ARGS) || printf '\033[2m  host ptrace refused — try: docker exec $(CONTAINER) pip install py-spy && docker exec --cap-add SYS_PTRACE $(CONTAINER) py-spy dump --pid 1\033[0m\n'

ci-local: ## §17.1057 — run the GitHub unit-test job locally with act (first run pulls the runner image): make ci-local JOB=unit-tests
	act -j $(or $(JOB),unit-tests) -W .github/workflows/test.yml $(ARGS)

ci-local-list: ## §17.1057 — list the workflow jobs act can run
	act -l

scan-image: ## §17.1057 — trivy CVE scan of the prod image (OS packages + Python), HIGH/CRITICAL only
	trivy image --severity HIGH,CRITICAL --scanners vuln scaffold-engine:$${SCAFFOLD_IMAGE_TAG:-local} $(ARGS)

lint-dockerfile: ## §17.1057 — hadolint over the Dockerfile
	hadolint Dockerfile $(ARGS)

image-layers: ## §17.1057 — dive efficiency report for the prod image (CI mode, no TUI)
	CI=true dive scaffold-engine:$${SCAFFOLD_IMAGE_TAG:-local} $(ARGS)

sast: ## §17.1057 — semgrep with the community Python + security rulesets over app/ (network: downloads the rules). §17.1496: needs mcp<2 in the devtools venv (semgrep 1.177 imports mcp.server.fastmcp).
	semgrep scan --config p/python --config p/security-audit $(SEMGREP_EXCLUDES) --error --metrics=off app $(ARGS)

# §17.1496 — rules reviewed and excluded with the reason on record:
#  - avoid-sqlalchemy-text: every text() query is bound (§17.1057).
#  - python-logger-credential-disclosure: keys on the WORD secret/token/credential in a
#    log FORMAT STRING. Reviewed all 12 hits: each logs a secret's NAME, kind or count
#    (runner_secrets, secrets.py, engine_setup, runbook_discovery, assist_turns), never a
#    value. The real guard is tests/test_a_secret_is_never_written_in_the_clear.py and
#    the ingest-time redaction (§17.1061).
#  - insecure-hash-algorithm-sha1: both uses are content keys (rag_pipeline dedup key,
#    engine_setup recipe fingerprint), not integrity or auth.
SEMGREP_EXCLUDES = --exclude-rule python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text \
	--exclude-rule python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure \
	--exclude-rule python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1

load-smoke: ## §17.1057 — locust, headless, model-free endpoints only: 5 users for 15 s against localhost:8000
	SCAFFOLD_API_KEY=$$(grep -E '^(SCAFFOLD_)?API_KEY=' .env | head -1 | cut -d= -f2-) \
	locust -f scripts/locustfile.py --headless -u $(or $(USERS),5) -r 5 -t $(or $(DURATION),15s) -H http://localhost:8000 --only-summary $(ARGS)

diff: ## §17.1057 — structural diff of the working tree (difftastic): make diff ARGS="HEAD~1"
	GIT_EXTERNAL_DIFF=difft git diff $(ARGS)

audit-gate: ## §17.1141 — the zero-state gate for the advisory tools: pyright (whole app, basic) 0 errors · vulture (100 %) clean · hadolint no warning/error (info allowed). CI job `tool-audit`; ~6 min (pyright).
	@command -v pyright >/dev/null 2>&1 || { printf '\033[1;31m✗ pyright not installed (uv pip install --python ~/.local/share/scaffold-devtools/bin/python pyright)\033[0m\n'; exit 1; }
	@command -v vulture >/dev/null 2>&1 || { printf '\033[1;31m✗ vulture not installed\033[0m\n'; exit 1; }
	@command -v hadolint >/dev/null 2>&1 || { printf '\033[1;31m✗ hadolint not installed\033[0m\n'; exit 1; }
	@printf '\033[1;36m-- audit-gate 1/3: pyright (basic, whole app) --\033[0m\n'
	@out=$$(pyright app --level error 2>&1); n=$$(echo "$$out" | grep -oE '^[0-9]+ errors?' | grep -oE '^[0-9]+' || echo 1); \
	  if [ "$$n" != "0" ]; then echo "$$out" | grep -E ' - error:' | head -20; printf '\033[1;31m✗ pyright: %s error(s) — fix them or record why in the sprint log\033[0m\n' "$$n"; exit 1; fi; printf '  ✓ pyright: 0 errors\n'
	@printf '\033[1;36m-- audit-gate 2/3: vulture (100 %% confidence) --\033[0m\n'
	@out=$$(vulture app scripts/vulture_whitelist.py --min-confidence 100 2>&1); if [ -n "$$out" ]; then echo "$$out"; printf '\033[1;31m✗ vulture: dead code at 100 %% confidence\033[0m\n'; exit 1; fi; printf '  ✓ vulture: clean\n'
	@printf '\033[1;36m-- audit-gate 3/3: hadolint (warning+) --\033[0m\n'
	@out=$$(hadolint --failure-threshold warning Dockerfile 2>&1); rc=$$?; if [ "$$rc" != "0" ]; then echo "$$out"; printf '\033[1;31m✗ hadolint: warnings/errors on Dockerfile\033[0m\n'; exit 1; fi; printf '  ✓ hadolint: no warning/error (info allowed)\n'
	@printf '\033[1;32m✓ audit-gate passed\033[0m\n'

audit-tools: ## §17.1058 — one read-only audit with every developer tool (ruff/pyright/ast-grep/import-linter/vulture/hadolint/oasdiff/mutmut-on-record/semgrep/trivy/dive) → .profiles/audit-<date>.md. QUICK=1 skips the network/image scans.
	@python3 scripts/audit_tools.py $(if $(QUICK),--quick,) $(ARGS)

load-llm: ## §17.1061 — locust through /v1/chat/completions against a THROWAWAY orchestrator on :8765 whose roles are pinned to the stub provider (no tokens spent; migrations, scheduler and resume-on-startup off). USERS=10 DURATION=20s
	@docker rm -f scaffold-loadllm >/dev/null 2>&1 || true
	@docker run -d --name scaffold-loadllm --network ai-network --env-file .env -p 127.0.0.1:8765:8000 \
		-e DATABASE_URL="$$(docker exec $(CONTAINER) printenv DATABASE_URL)" \
		-e SCAFFOLD_RUN_MIGRATIONS_ON_STARTUP=false -e SCHEDULER_ENABLED=false -e EXECUTION_RESUME_ON_STARTUP_ENABLED=false \
		$$(grep -oE '^MODEL_[A-Z_]+_PROVIDER' .env.example | grep -v EMBEDDER | grep -v RERANKER | sort -u | sed 's/$$/=stub/;s/^/-e /' | tr '\n' ' ') \
		scaffold-engine:$${SCAFFOLD_IMAGE_TAG:-local} >/dev/null
	@for i in $$(seq 1 60); do curl -sf http://127.0.0.1:8765/health >/dev/null 2>&1 && break; sleep 2; done; curl -sf http://127.0.0.1:8765/health >/dev/null || { docker logs scaffold-loadllm | tail -20; docker rm -f scaffold-loadllm >/dev/null; exit 1; }
	@SCAFFOLD_API_KEY=$$(grep -E '^(SCAFFOLD_)?API_KEY=' .env | head -1 | cut -d= -f2-) \
	locust -f scripts/locustfile_llm.py --headless -u $(or $(USERS),10) -r 5 -t $(or $(DURATION),20s) -H http://127.0.0.1:8765 --only-summary $(ARGS); \
	docker rm -f scaffold-loadllm >/dev/null

fuzz-api: ## §17.1068/§17.2189 — schemathesis over docs/openapi.json against a THROWAWAY stub-role orchestrator on :8765 with its OWN fresh database ($(FUZZ_DB_NAME), dropped after), a dead Milvus/Redis/SearXNG and a one-off API key (GET only by default; METHODS="GET POST" to widen; EXAMPLES=5; FUZZ_MAX_SECONDS=3600). Reports 5xx and schema mismatches; never touches live data.
	@command -v schemathesis >/dev/null 2>&1 || { printf '\033[1;31m✗ schemathesis not installed — uv pip install --python ~/.local/share/scaffold-devtools/bin/python schemathesis\033[0m\n'; exit 1; }
	@# §17.2189 — on 2026-12-04 this target ran against the LIVE database, Milvus and Redis with the operator's admin
	@# key (it only swapped the model roles): POST fuzzing overwrote the operator login and a runner's endpoint+token,
	@# and ingested 10,778 junk rows into toon_v2. Everything it can write to is now its own and thrown away.
	@docker rm -f scaffold-fuzz >/dev/null 2>&1 || true
	@docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -qc 'DROP DATABASE IF EXISTS $(FUZZ_DB_NAME)'
	@$(MAKE) --no-print-directory test-db TEST_DB_NAME=$(FUZZ_DB_NAME)
	@KEY=$$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'); \
	docker run -d --name scaffold-fuzz --network ai-network --env-file .env -p 127.0.0.1:8765:8000 \
		-e DATABASE_URL="$$(docker exec $(CONTAINER) printenv DATABASE_URL | sed 's|/scaffold_engine$$|/$(FUZZ_DB_NAME)|')" \
		-e MILVUS_URI=$(DEAD_MILVUS_URI) -e REDIS_URL=$(DEAD_REDIS_URL) -e SEARXNG_URL=http://127.0.0.1:9 \
		-e SCAFFOLD_API_KEY=$$KEY -e LOG_FILE= \
		-e SCAFFOLD_RUN_MIGRATIONS_ON_STARTUP=false -e SCHEDULER_ENABLED=false -e EXECUTION_RESUME_ON_STARTUP_ENABLED=false \
		$$(grep -oE '^MODEL_[A-Z_]+_PROVIDER' .env.example | grep -v EMBEDDER | grep -v RERANKER | sort -u | sed 's/$$/=stub/;s/^/-e /' | tr '\n' ' ') \
		scaffold-engine:$${SCAFFOLD_IMAGE_TAG:-local} >/dev/null; \
	cleanup() { docker rm -f scaffold-fuzz >/dev/null 2>&1; docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -qc 'DROP DATABASE IF EXISTS $(FUZZ_DB_NAME) WITH (FORCE)'; }; \
	trap cleanup EXIT INT TERM HUP; \
	for i in $$(seq 1 60); do curl -sf http://127.0.0.1:8765/health >/dev/null 2>&1 && break; sleep 2; done; curl -sf http://127.0.0.1:8765/health >/dev/null || { docker logs scaffold-fuzz | tail -20; exit 1; }; \
	mkdir -p .profiles; timeout $(or $(FUZZ_MAX_SECONDS),3600) schemathesis run docs/openapi.json --url http://127.0.0.1:8765 \
		-H "X-API-Key: $$KEY" \
		--max-examples $(or $(EXAMPLES),5) --checks not_a_server_error --workers 2 \
		$$(for m in $(or $(METHODS),GET); do printf -- '--include-method %s ' $$m; done) \
		--report junit --report-junit-path .profiles/fuzz-api-$$(date +%Y%m%d-%H%M).xml $(ARGS)

goldens: ## §17.1073 — run the routing + verifier goldens on the pinned models through the engine's OWN harness (scripts/model_ab.py, real tool-call path) in a throwaway dev container → .profiles/ab_<task>.jsonl. TASKS="routing verifier codegen" to widen.
	@mkdir -p .profiles
	@MG=$$(grep -E '^MODEL_GENERAL=' .env | cut -d= -f2-); MV=$$(grep -E '^MODEL_VERIFIER=' .env | cut -d= -f2-); \
	for task in $(or $(TASKS),routing verifier); do \
		model=$$MG; [ "$$task" = verifier ] && model=$${MV:-$$MG}; \
		printf '\033[1m▶ goldens: %s on %s\033[0m\n' "$$task" "$$model"; \
		docker run --rm --network ai-network --env-file .env -e DATABASE_URL="$$(docker exec $(CONTAINER) printenv DATABASE_URL)" \
			-e SCAFFOLD_RUN_MIGRATIONS_ON_STARTUP=false --user $$(id -u):$$(id -g) -e HOME=/tmp $(_EVAL_GUARD_ENV) \
			-v $(CURDIR)/app:/code/app:ro -v $(CURDIR)/scripts:/code/scripts:ro -v $(CURDIR)/tests:/code/tests:ro -v $(CURDIR)/.profiles:/code/.profiles -w /code \
			scaffold-engine:dev sh -c "python scripts/model_ab.py --task $$task --models $$model --repeat $(or $(REPEAT),1) --outfile /code/.profiles/ab_$$task.jsonl > /tmp/ab.log 2>&1; rc=\$$?; grep -vE '^\{\"event\"' /tmp/ab.log | tail -4; exit \$$rc" || exit 1; \
	done
nightly-evals: ## §17.2249 — Tier 2 / goldens, unattended: integration lane (throwaway DB) + goldens + the retrieval golden, each logged, the run recorded in system_flags.last_nightly_evals (alerts on failure/staleness). Live Milvus is only read. Schedule: scripts/install_nightly_evals_timer.sh. DRY=1 prints the plan.
	@bash scripts/nightly_evals.sh $(if $(DRY),--dry-run,)
scorecard: ## §17.3041 — write docs/SCORECARD.md + docs/scorecard.json from the newest nightly run (~/.cache/scaffold-nightly; reads files only, runs no eval). ARGS="--nightly-dir DIR" picks a run. Commit both files.
	@python3 -I scripts/scorecard.py generate $(ARGS)
	@python3 -I scripts/scorecard.py check
scorecard-check: ## §17.3044 — docs/scorecard.json validates against docs/scorecard.schema.json, SCORECARD.md is exactly its rendering (no hand edits), and neither carries an address, hostname, path or secret
	@python3 -I scripts/scorecard.py check
migration: ## §17.1075 — new Alembic revision: make migration m="add foo column" (hand-written op.* calls; multi-statement OK)
	@[ -n "$(m)" ] || { echo 'usage: make migration m="message"'; exit 1; }
	docker run --rm --network ai-network --env-file .env --user $$(id -u):$$(id -g) -e HOME=/tmp -v $(CURDIR):/work -w /work scaffold-engine:dev alembic revision -m "$(m)"

migrate: ## Apply pending DB migrations the way the orchestrator does at startup: SQL runner (≤075) inside the container, then §17.1075 alembic upgrade head
	docker exec $(CONTAINER) python -m app.migrations
	docker run --rm --network ai-network --env-file .env -e DATABASE_URL="$$(docker exec $(CONTAINER) printenv DATABASE_URL)" --user $$(id -u):$$(id -g) -e HOME=/tmp -v $(CURDIR):/work -w /work scaffold-engine:dev alembic upgrade head

migrate-status: ## §17.1075 — alembic current + heads
	docker run --rm --network ai-network --env-file .env -e DATABASE_URL="$$(docker exec $(CONTAINER) printenv DATABASE_URL)" --user $$(id -u):$$(id -g) -e HOME=/tmp -v $(CURDIR):/work -w /work scaffold-engine:dev sh -c 'alembic current; alembic heads'
queue-schema: ## §17.1076 — apply procrastinate's own schema (idempotent) to the composed DB
	docker run --rm --network ai-network --env-file .env -e DATABASE_URL="$$(docker exec $(CONTAINER) printenv DATABASE_URL)" scaffold-engine:$${SCAFFOLD_IMAGE_TAG:-local} python -c "import asyncio; from app.queue import apply_schema; print('procrastinate schema applied' if asyncio.run(apply_schema()) else 'procrastinate schema already present')"

queue-once: ## §17.1076 — defer the cleanup sweep once and run a one-shot worker against the composed DB (proof the queue path works)
	docker run --rm --network ai-network --env-file .env -e DATABASE_URL="$$(docker exec $(CONTAINER) printenv DATABASE_URL)" scaffold-engine:$${SCAFFOLD_IMAGE_TAG:-local} sh -c 'python -m procrastinate --app app.queue.app defer scaffold.cleanup_sweep "{\"timestamp\": 0}" && python -m procrastinate --app app.queue.app worker --queues maintenance --one-shot'
