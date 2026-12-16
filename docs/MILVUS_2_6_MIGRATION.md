# Milvus 2.5 → 2.6 cutover (§17.3100 / §17.3101)

The corpus (`toon_v2`) moves from Milvus 2.5.27 on the volume `milvus-data-v2` to Milvus 2.6.28 on a NEW volume
`milvus-data-v3` by a **logical copy** (`scripts/milvus_migrate.py`). It never runs 2.6 on the 2.5 volume.

## Why not in place

On a copy of the live 2.5 volume, 2.6.28 sometimes booted and answered searches the same. But after one write and a
`docker rm -f` + recreate it never started again (`MixCoord starts error: etcdserver: leader changed`), and with
Milvus's documented 2.6 etcd settings it failed on the first boot. 2.5.27 with the same settings survived the same
write, graceful restart and kill + recreate. A fresh, empty 2.6.28 survived all three.

A second defect showed up in the rehearsal of this runbook (§17.3101): 2.6.28 with local storage writes the scalar
index files (`milvus_packed_{inverted,bitmap,stlsort}_index.v3`) relative to the container's **working directory**. The
image's working directory is `/milvus`, which is the container layer, not the volume. A restart kept them, but a
recreate deleted them, and after that the collection never loaded again (`Failed to open local file
'index_files/…/milvus_packed_inverted_index.v3'`). The compose service now sets `working_dir: /var/lib/milvus/data`
(the files then sit on the volume next to the vector indexes) and `MILVUSCONF=/milvus/configs/` (without it Milvus
looks for its config relative to the working directory).

## What the merged compose does

- `milvus-standalone`: `milvusdb/milvus:v2.6.28@sha256:1c0ca725…`, `DEPLOY_MODE=STANDALONE`, `ETCD_USE_EMBED=true`,
  `ETCD_DATA_DIR=/var/lib/milvus/etcd` (the ONE place the etcd dir is set; `milvus-config/user.yaml` sets nothing
  now), `ETCD_CONFIG_PATH` + the `milvus-config/embedEtcd.yaml` mount, `COMMON_STORAGETYPE=local`, `working_dir`
  + `MILVUSCONF` as above.
- Data on `milvus-data-v3` (external). `milvus-data-v2` stays declared (external, mounted by nothing) for rollback.

**Until `milvus-data-v3` exists, `docker compose up` (and `make deploy`) fails with "external volume not found".**
That is deliberate: it stops a deploy from bringing up an empty 2.6 before the copy. Do not run `make bootstrap` (it
creates the volume) before step 6.

## Rehearsal (2026-12-16, throwaway resources only)

The backup `~/.cache/scaffold-ops/milvus-data-v2.20261216-1402.tar.gz` was restored into a throwaway volume, run on
2.5.27 (live settings) on an internal network, and copied into a fresh 2.6.28 built from this compose service
definition:

| Step | Result |
|---|---|
| copy | 11170 rows read, 11170 written (64 partitions, BM25 layout) |
| verify | counts 11170 = 11170; (entry_id, content_hash) checksum equal (`cf1e570e942051a3…`); 0 missing, 0 extra, 0 differing row digests; 64 reference searches (26 dense, 38 BM25, 6 domains), 64 identical top-10 |
| rerun | 11170 read, 0 written (resumable/idempotent) |
| schema/indexes | fields, functions, partition count and all 8 index definitions identical; 2.6 adds the default property `timezone: UTC` |
| write A (flushed) → `compose restart` | healthy in 5 s, A present (11171 rows) |
| write B (not flushed) → `docker rm -f` + `compose up` | healthy in 26 s, A and B present (11172) |
| `compose down` + `up` | healthy in 5 s, A and B present |
| delete A, B (not flushed) → `docker rm -f` + `compose up` | healthy in 26 s, both gone (11170) |
| `--verify-only` after all of that | identical again, 64/64 searches |
| scalar index files | 6 on the volume, 0 off it (before §17.3101: all 6 on the container layer) |

Milvus 2.5 cannot run on a read-only mount (`open /var/lib/milvus/etcd/.touch: read-only file system`), so the
migration source below is a COPY of `milvus-data-v2`.

## The cutover

Run from the repo checkout that has this change. Every command is spelled out. `$TS` is set once in step 2.

### 0. Preconditions

```bash
bash scripts/assist_inflight_check.sh            # exit 0 = no assist turn in flight
docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -Atc \
  "SELECT status, count(*) FROM jobs WHERE status IN ('refining','researching','planning','executing','running','assisted_executing','assisted_running') GROUP BY 1"
docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -Atc \
  "SELECT count(*) FROM research_sessions WHERE status = 'running'"
df -h /var/lib/docker                            # need ~4 GB: the tar, a copy of the volume, the new volume
docker image inspect milvusdb/milvus@sha256:1c0ca725606660bccb044061eaa8e55ff799e7c89d9283c77ee4b72f17fbc730 >/dev/null \
  || docker pull milvusdb/milvus:v2.6.28@sha256:1c0ca725606660bccb044061eaa8e55ff799e7c89d9283c77ee4b72f17fbc730
```

Both queries must print nothing / `0`. Record the live row count (read-only):

```bash
docker run --rm --network ai-network -v "$PWD/app:/code/app:ro" -w /code scaffold-engine:dev python -c \
  'from pymilvus import MilvusClient; c=MilvusClient("http://milvus-standalone:19530"); print(c.query("toon_v2", filter="", output_fields=["count(*)"])[0])'
```

### 1. Stop the writers, then Milvus

```bash
docker compose stop scaffold-orchestrator        # the only writer of toon_v2
docker compose stop milvus-standalone            # graceful: 2.5 flushes on stop
```

### 2. Back up `milvus-data-v2`

```bash
TS=$(date -u +%Y%m%d-%H%M)
docker run --rm --network none -v milvus-data-v2:/v:ro -v "$HOME/.cache/scaffold-ops:/b" alpine:3 \
  sh -c "tar -czf /b/milvus-data-v2.$TS.tar.gz -C /v . && chmod 600 /b/milvus-data-v2.$TS.tar.gz"
ls -la "$HOME/.cache/scaffold-ops/milvus-data-v2.$TS.tar.gz"
```

Optionally also `make backup` before step 1 (pg_dump + a JSONL export of `toon_v2`): a second, logical copy.

### 3. Copy the 2.5 volume for the migration source

```bash
docker volume create milvus-data-v2-migsrc
docker run --rm --network none -v milvus-data-v2:/from:ro -v milvus-data-v2-migsrc:/to alpine:3 cp -a /from/. /to/
```

`milvus-data-v2` itself is never mounted read-write again. It is the rollback.

### 4. Start a temporary 2.5 on the copy, on an isolated network

```bash
git show 8e4c9bca:milvus-config/user.yaml > /tmp/milvus-user-25.yaml    # the 2.5 overlay (etcd dir on the volume)
docker network create --internal milvus-mig
docker run -d --name milvus-mig-src --network milvus-mig --memory 3g \
  --security-opt seccomp=unconfined --security-opt no-new-privileges:true \
  -e ETCD_USE_EMBED=true -e COMMON_STORAGETYPE=local \
  -v milvus-data-v2-migsrc:/var/lib/milvus -v /tmp/milvus-user-25.yaml:/milvus/configs/user.yaml:ro \
  milvusdb/milvus:v2.5.27@sha256:ea3b924dfb2129fa2daca569eab657b4fcebc4baaed5706cf30d51e19d99b0c9 milvus run standalone
until docker exec milvus-mig-src curl -sf http://localhost:9091/healthz; do sleep 5; done; echo
```

No published ports; nothing but the migrator can reach it.

### 5. Bring up the empty 2.6 on `milvus-data-v3`

```bash
docker volume create milvus-data-v3
docker compose up -d milvus-standalone
until [ "$(docker inspect -f '{{.State.Health.Status}}' milvus-standalone)" = healthy ]; do sleep 5; done
docker exec milvus-standalone sh -c 'ls /var/lib/milvus; pwd'     # etcd/ data/ … ; /var/lib/milvus/data
```

The orchestrator stays stopped, so nothing creates or writes `toon_v2` yet; the migrator creates it with the engine's
own code (`milvus_utils.create_toon_v2_collection`).

### 6. Migrate and verify

```bash
docker create --name milvus-mig-run --network milvus-mig --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD/app:/code/app:ro" -v "$PWD/scripts:/code/scripts:ro" -w /code scaffold-engine:dev \
  python scripts/milvus_migrate.py --source http://milvus-mig-src:19530 --target http://milvus-standalone:19530 \
  --phrase "docker compose" --phrase "kernel panic"
docker network connect ai-network milvus-mig-run
docker start -a milvus-mig-run; echo "exit=$?"
docker rm milvus-mig-run
```

It must end with `VERIFIED` and `exit=0`, and the row count must equal the one recorded in step 0. Exit 1 lists each
mismatch. An interrupted run is resumed by running it again (it copies only missing or different rows). To re-check
later without copying, add `--verify-only`.

### 7. Prove the new server survives a restart and a recreate

```bash
docker compose restart milvus-standalone
docker compose up -d --force-recreate milvus-standalone
until [ "$(docker inspect -f '{{.State.Health.Status}}' milvus-standalone)" = healthy ]; do sleep 5; done
```

Then repeat step 6 with `--verify-only` added: `VERIFIED` again.

### 8. Start the engine and smoke it

```bash
docker compose up -d scaffold-orchestrator      # or `make deploy` when this checkout also carries engine changes
make deploy-smoke
docker logs --since 5m scaffold-orchestrator 2>&1 | grep -iE "milvus|toon_v2" | tail
```

Smoke must pass, and the orchestrator log must show Milvus connected with no auto-create of `toon_v2` (the
collection already exists).

### 9. Clean up the migration resources (never `milvus-data-v2`)

```bash
docker rm -f milvus-mig-src
docker network rm milvus-mig
docker volume rm milvus-data-v2-migsrc
rm /tmp/milvus-user-25.yaml
```

Keep `milvus-data-v2` and the step-2 tar until 2.6 has run long enough to trust. Then remove the `milvus-data-v2`
entry from `docker-compose.yml` and the volume by hand.

## Rollback

`milvus-data-v2` has not been written since step 1, so rolling back means pointing the service back at it:

```bash
docker compose stop scaffold-orchestrator milvus-standalone
git checkout 8e4c9bca -- docker-compose.yml milvus-config/user.yaml      # the 2.5.27 service on milvus-data-v2
docker compose up -d milvus-standalone
until [ "$(docker inspect -f '{{.State.Health.Status}}' milvus-standalone)" = healthy ]; do sleep 5; done
docker compose up -d scaffold-orchestrator && make deploy-smoke
```

Rows written to 2.6 after step 8 are not in `milvus-data-v2`. To keep them, copy them back with the same script
(`--source` the 2.6 server on a temporary container, `--target` the 2.5 one) before switching. That direction has
not been rehearsed. If `milvus-data-v2` itself is damaged, restore the step-2 tar into it (stop Milvus first):
`docker run --rm -v milvus-data-v2:/v -v "$HOME/.cache/scaffold-ops:/b:ro" alpine:3 sh -c "rm -rf /v/* && tar -xzf /b/milvus-data-v2.$TS.tar.gz -C /v"`.
