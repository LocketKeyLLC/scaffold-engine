# Host Ollama upgrade with a parity gate (§17.3540)

Ollama is installed on the host (`/usr/local/bin/ollama`, libraries in `/usr/local/lib/ollama`, systemd unit
`ollama.service`). It is not a pinned container, so an upgrade is a sudo step, and nothing in CI covers it. Two things
can break without any error:

- **The corpus vectors.** `toon_v2` holds vectors the current daemon made with `nomic-embed-text`. If a new daemon
  embeds the same text even slightly differently, every new query vector drifts away from the stored ones and
  retrieval quality falls silently. The embedder can only be changed in config; re-embedding the corpus is a separate
  job.
- **Native tool calls.** The `:cloud` chat models go through the local daemon too, so a change in how it returns
  `tool_calls` reaches every role.

`scripts/ollama_parity.py` takes a reading before the upgrade and compares a second reading after it. On the same
daemon it reproduces the stored corpus vectors at cosine 1.0 (200/200 sampled rows on 0.17.5, 2026-12-23), so the gate
is strict: 0.9999.

## Result, 2026-12-23 (laptop): 0.40.25 failed, rolled back

**Do not repeat a plain upgrade to 0.40.25.** It computes different vectors from the same model: the
`nomic-embed-text` digest (`0a109f42…`), the context (2048) and the vector size (768) were all unchanged, yet 0 of 200
sampled rows matched the baseline (row cosine median 0.94, min 0.69; query cosine median 0.89, min 0.70) and the
golden top-10 overlap was 0.505. Native tool calls were unaffected (6 models, 3/3 each, before and after). 443
`MISMATCH` lines, exit 1.

The rollback below restored 0.17.5 seven minutes after the upgrade. `compare` was PARITY again (every vector at 1.0,
overlap 1.000) and `make deploy-smoke` passed. Nothing had been written with the new vectors: no corpus row
created or updated in that window, no embedding-cache key younger than the upgrade, and the only `/api/embed` calls
Ollama logged were the comparison's own 16 batches.

Moving off 0.17.5 is therefore a planned job, not an upgrade: re-embed every `toon_v2` row under the new runtime,
clear the `embedv4:` embedding cache, and rebaseline the retrieval golden set. Do it only if a newer Ollama brings
something worth that.

## What survives the install script

The install script rewrites `/etc/systemd/system/ollama.service` but not the drop-ins in
`/etc/systemd/system/ollama.service.d/`. Those hold this host's settings (`OLLAMA_HOST=0.0.0.0` — without it the
containers cannot reach `172.18.0.1:11434` — plus `OLLAMA_KEEP_ALIVE=0`, flash attention, q8_0 KV cache, context
4096, parallel 4). Step 4 checks they are still applied. Models in `/usr/share/ollama/.ollama` are not touched.

## 0. Preconditions

```bash
bash scripts/assist_inflight_check.sh            # exit 0 = no assist turn in flight
docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -Atc \
  "SELECT status, count(*) FROM jobs WHERE status IN ('refining','researching','planning','executing','running','assisted_executing','assisted_running') GROUP BY 1"
docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -Atc \
  "SELECT count(*) FROM research_sessions WHERE status = 'running'"
ollama --version
mkdir -p ~/.cache/scaffold-ops/ollama-parity && chmod 700 ~/.cache/scaffold-ops/ollama-parity
```

The queries must print nothing / `0`: restarting the daemon fails every model call in flight. A scheduled research
or ingest that starts between steps 1 and 3 changes the corpus; the comparison then skips its search-overlap check
(it says so) but every vector check still holds.

The reading command, used in steps 1 and 3. It takes the embedder and the Ollama and Milvus addresses from the
running engine, so it reads what the engine reads:

```bash
ENGINE_ENV=$(for v in MODEL_EMBEDDER_PIPELINE OLLAMA_BASE_URL MILVUS_URI; do
  x=$(docker exec scaffold-orchestrator printenv $v) && printf -- '-e %s=%s ' "$v" "$x"; done)
PARITY="docker run --rm --network ai-network --user $(id -u):$(id -g) -e HOME=/tmp $ENGINE_ENV \
  -v $PWD/app:/code/app:ro -v $PWD/scripts:/code/scripts:ro -v $PWD/tests/fixtures:/code/tests/fixtures:ro \
  -v $HOME/.cache/scaffold-ops/ollama-parity:/out -w /code scaffold-engine:dev python scripts/ollama_parity.py"
```

## 1. Capture the baseline (current daemon)

The chat models to smoke are the ones the running engine uses for its roles:

```bash
MODELS=$(docker exec scaffold-orchestrator printenv | grep -E '^MODEL_[A-Z_]+=' \
  | grep -vE '_PROVIDER=|^MODEL_(EMBEDDER_PIPELINE|RERANKER|ROLE_LEARNING)' | cut -d= -f2 | sort -u)
echo "$MODELS"
$PARITY capture --out /out/before-$(ollama --version | awk '{print $NF}').json \
  $(for m in $MODELS; do printf -- '--chat-model %s ' "$m"; done)
```

Role overrides accepted from role learning live in the database, not in the env: add their models by hand
(`--chat-model kimi-k2.7-code:cloud`; Settings › Models lists them). It must end with `CAPTURED … (0 off their stored vector)` and a tool-smoke line per model. A model at `native 0/3` is
recorded but cannot fail the comparison. On 2026-12-23 all five role models were 3/3, the local `qwen3.5:latest`
included; the run took about 5 minutes, most of it that local model on CPU.

## 2. Keep the current binary for a fast rollback

```bash
sudo cp -a /usr/local/bin/ollama /usr/local/bin/ollama-0.17.5
sudo cp -a /usr/local/lib/ollama /usr/local/lib/ollama-0.17.5      # 4.3 GB
```

## 3. Upgrade, then compare

```bash
curl -fsSL https://ollama.com/install.sh | sudo OLLAMA_VERSION=0.40.25 sh
ollama --version                                                   # ollama version is 0.40.25
$PARITY compare --baseline /out/before-0.17.5.json --out /out/after-0.40.25.json
echo "exit=$?"
```

`PARITY` and `exit=0` mean: same embedder digest, same context, same vector size, every query and row vector at
cosine ≥ 0.9999 to the baseline, no row that reproduced its stored vector stops doing so, golden top-10 overlap
≥ 0.9, and every model that returned native tool calls still does. Each `MISMATCH` line names what differs.

## 4. Check the host settings and the engine

```bash
systemctl show ollama -p Environment          # OLLAMA_HOST=0.0.0.0 … all five override.conf settings + KEEP_ALIVE=0
docker exec scaffold-orchestrator curl -sf http://172.18.0.1:11434/api/version
make deploy-smoke
```

## Rollback

On any `MISMATCH` you do not accept, or a failed step 4:

```bash
sudo systemctl stop ollama
sudo rm -rf /usr/local/lib/ollama && sudo cp -a /usr/local/lib/ollama-0.17.5 /usr/local/lib/ollama
sudo cp -a /usr/local/bin/ollama-0.17.5 /usr/local/bin/ollama
sudo systemctl start ollama
until curl -sf localhost:11434/api/version; do sleep 1; done; echo # {"version":"0.17.5"}
$PARITY compare --baseline /out/before-0.17.5.json                 # PARITY again
```

Without the step-2 copies: `curl -fsSL https://ollama.com/install.sh | sudo OLLAMA_VERSION=0.17.5 sh`.

If the upgrade passes, remove the copies after it has run long enough to trust:
`sudo rm -rf /usr/local/bin/ollama-0.17.5 /usr/local/lib/ollama-0.17.5`.

## The server VM

The server engine runs its own Ollama (on CPU). The same steps apply there, from its checkout, with its own baseline.
