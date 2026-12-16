# PostgreSQL 16 → 18 cutover (§17.3110 / §17.3111)

The engine's database cluster moves from PostgreSQL 16.16 on the volume `scaffold-postgres-data` to PostgreSQL 18.7 on
a NEW volume `scaffold-postgres-data-18`, by **dump and restore** (`scripts/pg_major_migrate.sh`). A Postgres major
cannot open an older major's data directory, and this never tries: the 16 volume is only ever read (through a copy)
and stays the rollback.

## Why 18

- **Not 19.** `postgres:19` exists (19.0, digest `sha256:ffa9a690…`), but it is a .0 release. 18.7 has seven
  minor releases of fixes behind it. The next major goes through the same script and this same runbook.
- **Not 17.** Nothing in the app needs it. Every change between the majors that touches this app (below) is handled,
  and the full migration chain and the DB-backed integration tests pass on 18.

## What changed between 16 and 18, and what was done about it

| Change | Effect here | Handled by |
|---|---|---|
| The official 18 image keeps data in `/var/lib/postgresql/18/docker`, declares `VOLUME /var/lib/postgresql`, and its entrypoint **refuses to start** if anything is mounted at `/var/lib/postgresql/data` | The old mount line cannot be reused (rehearsed: `Error: in 18+, these Docker images are configured to store database data in a format which is compatible with "pg_ctlcluster"`) | compose mounts the volume at `/var/lib/postgresql`. The sandbox's tmpfs moved too. `tests/test_postgres_18_compose_17_3110.py` ties the mount point to the image's major |
| 18's `initdb` turns **data checksums on** by default | The new cluster has `data_checksums = on` (the 16 cluster has `off`). Corruption is now detected on read, which matters on the ECC-flagged server host. The CPU cost is small | Nothing to do. Only `pg_upgrade` cares that the two clusters match, and this migration does not use it |
| MD5 passwords are deprecated in 18 | None: the one login role `scaffold` has a `SCRAM-SHA-256` hash, `password_encryption = scram-sha-256`, and `pg_hba` uses `scram-sha-256` (read from live, 2026-12-16) | The globals dump carries the role's hash over unchanged. The verifier compares it (as an md5 of the hash) |
| 18 stores `NOT NULL` as `pg_constraint` rows | They appear only on the target | The verifier compares nullability per column and skips `contype 'n'` |
| The 18 deparser prints `= ANY (ARRAY[('a'::character varying)::text])` where 16 printed `= ANY ((ARRAY['a'::character varying])::text[])` | Two partial indexes on `research_sessions` read differently but mean the same | Index, constraint, trigger and view definitions are compared with casts, parentheses and spaces removed. Columns, literals and operators still count |
| 17 added the `MAINTAIN` privilege (`m`) | An owner's ACL that was written out explicitly reads `arwdDxt` on 16 and `arwdDxtm` on 18 | `m` is dropped from relation ACL items before comparing |
| `pg_stat_bgwriter`/`pg_stat_wal`/`pg_stat_io` columns moved; FTS uses the cluster's collation provider; `COPY FROM` CSV no longer treats `\.` as EOF; VACUUM/ANALYZE recurse into inheritance children | None. The app reads only `information_schema.tables` and `information_schema.columns`. It has no full-text search or `pg_trgm`, no `COPY`, and no partitioned or inherited tables. The locale provider is libc, `en_US.utf8` on both (both images are Debian 13) | — |
| `io_method = worker` (asynchronous I/O) is the 18 default | It works inside the 1 GB `mem_limit` | — |
| 18's `pg_dump` writes archive format 1.16 and `\restrict` lines in plain dumps | A 16 `pg_restore`/`psql` cannot read dumps made after the cutover. This matters only for rollback (below) | Dumps made before the cutover (`.backups/`, predeploy) restore into 18 normally |

`make backup` / `make restore`, `scripts/predeploy_dump.sh` and every other host script run the clients inside
`scaffold-postgres` (`docker exec`), so after the cutover they use 18's clients automatically.

## What the merged change does

- `scaffold-postgres` and `scaffold-enginetest-db`: `postgres:18.7@sha256:768da55b…` (the same digest as `postgres:18`
  on 2026-12-16). CI's service container uses the same digest.
- Data on `scaffold-postgres-data-18` (external). `scaffold-postgres-data` (16) stays declared, mounted by nothing, for
  rollback.
- `scaffold-enginetest-db` holds no data (tmpfs, rebuilt from the repo's schema). It just starts fresh on 18.
- `make bootstrap`, `scripts/install.sh` and `make doctor` create and check `scaffold-postgres-data-18`.

**Until `scaffold-postgres-data-18` exists, `docker compose up` (and `make deploy`) fails with "external volume not
found".** That is deliberate: it stops a deploy from bringing up an empty database. Do not run `make bootstrap` (it
creates the volume) before step 5.

## What is migrated

Every database except templates and the throwaway worker clones:

- `scaffold_engine` (the engine), `postgres`;
- the test databases `scaffold_engine_test`, `scaffold_lab_test`, `scaffold_engine_fix_test`, and the pristine template
  `scaffold_engine_tmpl_test` (keep it: the worktree test runner clones it);
- **not** the ~100 `scaffold_engine_w_<tag>_test` databases (`--exclude`, default `^scaffold_engine_w_.+_test$`). They
  are throwaway clones of `scaffold_engine_tmpl_test`, and the test runner recreates one the first time a worktree
  runs tests;
- the roles (with attributes, password hashes, memberships and settings) and the database-level settings.

`template1` must hold no user objects (checked; live has only `plpgsql`).

## Rehearsal (2026-12-16, throwaway resources only)

Source: a throwaway `postgres:16` (the live digest, live settings) holding the newest predeploy dump
(`20261216_202258Z_b7cc33ee.dump`, alembic `0020`) as `scaffold_engine`, plus `scaffold_lab_test` (a full copy, with
a database setting), `scaffold_engine_tmpl_test` (`db/init.sql` only), three `scaffold_engine_w_*_test` clones, and a
second role `reh_reader` (connection limit, password, a membership, a role setting, table grants). It was stopped,
its volume COPIED, and the copy run as the temporary source with the step-4 settings below. Target: a compose
project generated from this branch's `scaffold-postgres` service definition, with only the name, volume, network
and port changed.

| Step | Result |
|---|---|
| `compose up` before the volume exists | `external volume "…" not found` (the deliberate failure) |
| 18 image with a volume at the old `/var/lib/postgresql/data` | refuses to start (exit 1) |
| empty 18 from the new service definition | healthy in 5 s; `PGDATA=/var/lib/postgresql/18/docker`, `data_checksums=on`, `init.sql` schema in `scaffold_engine` |
| migrate (4 databases; 3 worker clones excluded) | 52 s end to end; archives 40 MB + 40 MB + 52 KB + 4 KB |
| verify | **VERIFIED**: 2926 fingerprint lines. 131 tables, **632,396 rows** (`scaffold_engine` 57 tables / 316,198 rows, `scaffold_lab_test` the same, template 17 tables), 47 sequences, 367 indexes, 347 constraints, 65 triggers, 47 functions, 1347 columns, 547 relation owners/ACLs, extensions `plpgsql 1.0` + `uuid-ossp 1.1`, alembic `0020_g10_on_behalf_of`, 2 roles + 1 membership + 2 role/database settings, all identical. `--verify-only` alone takes 15 s |
| second full run on the migrated target | refused before any write (`target already has roles besides scaffold (reh_reader)`), exit 2 |
| write A, `--verify-only` | `MISMATCH … system_flags|7|… / system_flags|8|…`, exit 1 (the verifier catches one row) |
| `compose restart` | healthy in 5 s, A present |
| write B → `docker rm -f` + `compose up` | healthy in 5 s, A and B present |
| `compose up -d --force-recreate` | healthy in 5 s, A and B present |
| `compose down` + `up` | healthy in 5 s, A and B present |
| delete A, B → `--verify-only` | **VERIFIED** again |
| steps 6–7's network flow: the target on its own network, joining the internal migration network only for the run | not joined: `source … unreachable`, exit 2. Joined: the source is reached. After `compose restart`: still joined. After `--force-recreate`: dropped (exit 2 until `docker network connect` again). Joined again: reached |
| engine on the migrated 18: `python -m app.migrations && alembic upgrade head` + queue schema | `scaffold_engine_tmpl_test` (init.sql only) → `0023_t6_workflow_templates (head)`; migrated `scaffold_lab_test` 0020 → 0023 |
| `tests/integration/*_db.py` (42 files) on 18 | template DB at head: **235 passed**, 8 skipped (sidecars/Milvus/Ollama not on the isolated network). On the migrated live-data copy: 234 passed, 1 failed, 8 skipped. The failure (`test_model_undo_17_2921_db`) is the live data's open `model_role_proposals` row for `model_verifier` colliding with the test's insert under the unique index. It passes on the template DB, so it is not an 18 issue |

The earlier, pre-normalisation verify of the same rehearsal is how the three version differences above were found. It
printed exactly those `MISMATCH` lines and exited 1.

## The cutover

Run from the repo checkout that has this change, on the host that runs the stack. Every command is spelled out.
`$TS` is set once in step 2.

### 0. Preconditions

```bash
bash scripts/assist_inflight_check.sh            # exit 0 = no assist turn in flight
docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -Atc \
  "SELECT status, count(*) FROM jobs WHERE status IN ('refining','researching','planning','executing','running','assisted_executing','assisted_running') GROUP BY 1"
docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -Atc \
  "SELECT count(*) FROM research_sessions WHERE status = 'running'"
docker ps --filter ancestor=scaffold-engine:dev --format '{{.Names}}'    # no test run (make test, wtest) in progress
df -h /var/lib/docker                            # need ~3 GB: the tar, a copy of the volume, the new volume, the archives
docker image inspect postgres@sha256:768da55bc59463b98ff61568830df30af8bd092a37cd58b96de65ce3ceb8b2a1 >/dev/null \
  || docker pull postgres:18.7@sha256:768da55bc59463b98ff61568830df30af8bd092a37cd58b96de65ce3ceb8b2a1
make backup                                      # pg_dump + Milvus export + manifest (needs the orchestrator up)
```

Both queries must print nothing / `0`. Pick a window away from the 03:34 backup and 04:34 nightly-eval timers, and
hold them for the duration:

```bash
systemctl --user stop scaffold-backup.timer scaffold-nightly-evals.timer
```

### 1. Stop everything that connects

```bash
docker compose stop scaffold-orchestrator        # the only service that connects
docker ps --format '{{.Names}}' | grep -x scaffold-queue && docker compose --profile queue stop queue
docker exec scaffold-postgres psql -U scaffold -d postgres -Atc \
  "SELECT datname, application_name, client_addr FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()"
```

The last query must print nothing.

### 2. Back up, then stop the 16 server

```bash
bash scripts/predeploy_dump.sh                   # a fresh scaffold_engine dump in .backups/predeploy/
docker compose stop scaffold-postgres            # graceful: a clean shutdown checkpoint
TS=$(date -u +%Y%m%d-%H%M)
docker run --rm --network none -v scaffold-postgres-data:/v:ro -v "$HOME/.cache/scaffold-ops:/b" alpine:3 \
  sh -c "tar -czf /b/scaffold-postgres-data.$TS.tar.gz -C /v . && chmod 600 /b/scaffold-postgres-data.$TS.tar.gz"
ls -la "$HOME/.cache/scaffold-ops/scaffold-postgres-data.$TS.tar.gz"
```

### 3. Copy the 16 volume for the migration source

```bash
docker volume create scaffold-postgres-data-migsrc
docker run --rm --network none -v scaffold-postgres-data:/from:ro -v scaffold-postgres-data-migsrc:/to alpine:3 cp -a /from/. /to/
```

`scaffold-postgres-data` itself is never mounted read-write again. It is the rollback.

### 4. Start a temporary 16 on the copy, on an isolated network

```bash
printf '%s\n' 'local all all trust' 'host all all samenet trust' > /tmp/pg-mig-hba.conf && chmod 644 /tmp/pg-mig-hba.conf
docker network create --internal pg-mig
docker run -d --name pg-mig-src --network pg-mig --user 999:999 --cap-drop ALL \
  --security-opt no-new-privileges:true \
  -v scaffold-postgres-data-migsrc:/var/lib/postgresql/data -v /tmp/pg-mig-hba.conf:/etc/pgmig/pg_hba.conf:ro \
  postgres:16@sha256:ce81150802644ddfac1db4da9e63be6f2a3818aa6ee98a7a28838aeea65dc37a -c hba_file=/etc/pgmig/pg_hba.conf
until docker exec pg-mig-src pg_isready -q; do sleep 2; done; echo up
```

`trust` holds only on `pg-mig`, an internal network with no published port. Only the target joins it, for the
migration. No password is needed, and none is passed on a command line.

### 5. Bring up the empty 18 on `scaffold-postgres-data-18`

```bash
docker volume create scaffold-postgres-data-18
docker compose up -d scaffold-postgres
until [ "$(docker inspect -f '{{.State.Health.Status}}' scaffold-postgres)" = healthy ]; do sleep 2; done
docker exec scaffold-postgres psql -U scaffold -d postgres -Atc 'SHOW server_version' -c 'SHOW data_checksums'   # 18.7 / on
```

The orchestrator stays stopped. The new server has only its own `scaffold_engine`, built from `POSTGRES_DB` and
`db/init.sql`, with every table empty. The script replaces that database and no other.

### 6. Migrate and verify

```bash
docker network connect pg-mig scaffold-postgres
bash scripts/pg_major_migrate.sh --source-host pg-mig-src --target-container scaffold-postgres; echo "exit=$?"
```

It must end with `VERIFIED` and `exit=0`. Exit 1 lists each `MISMATCH` (fingerprints in the out directory it names).
Exit 2 is a failed step or precondition. The archives, `globals.sql` (role hashes) and fingerprints go to
`.backups/pgmigrate/<UTC timestamp>/`, owner-only. A failed run leaves a partly-filled target. Start that over from
step 5 with a fresh volume (`docker compose stop scaffold-postgres && docker compose rm -f scaffold-postgres &&
docker volume rm scaffold-postgres-data-18`), because the script refuses a target that already has data.

### 7. Prove the new server survives a restart and a recreate

```bash
docker compose restart scaffold-postgres
until [ "$(docker inspect -f '{{.State.Health.Status}}' scaffold-postgres)" = healthy ]; do sleep 2; done
bash scripts/pg_major_migrate.sh --source-host pg-mig-src --target-container scaffold-postgres --verify-only; echo "exit=$?"
docker compose up -d --force-recreate scaffold-postgres        # a recreate drops the pg-mig connection
until [ "$(docker inspect -f '{{.State.Health.Status}}' scaffold-postgres)" = healthy ]; do sleep 2; done
docker network connect pg-mig scaffold-postgres
bash scripts/pg_major_migrate.sh --source-host pg-mig-src --target-container scaffold-postgres --verify-only; echo "exit=$?"
docker network disconnect pg-mig scaffold-postgres
```

Both must print `VERIFIED` / `exit=0`.

### 8. Start the engine and smoke it

```bash
docker compose up -d scaffold-orchestrator      # or `make deploy` when this checkout also carries engine changes
make deploy-smoke
make doctor
docker logs --since 5m scaffold-orchestrator 2>&1 | grep -iE "postgres|database|migrat" | tail
systemctl --user start scaffold-backup.timer scaffold-nightly-evals.timer
```

Smoke and doctor must pass. Alembic is already at the source's revision, so the orchestrator applies only migrations
this checkout adds.

### 9. Clean up the migration resources (never `scaffold-postgres-data`)

```bash
docker rm -f pg-mig-src
docker network rm pg-mig
docker volume rm scaffold-postgres-data-migsrc
rm /tmp/pg-mig-hba.conf
```

Keep `scaffold-postgres-data`, the step-2 tar and `.backups/pgmigrate/<ts>/` until 18 has run long enough to trust.
Then delete the archives (they hold role hashes), remove the `postgres-data` entry from `docker-compose.yml`, and
remove the volume by hand.

## Rollback

`scaffold-postgres-data` has not been written since step 2, so rolling back means pointing the service back at it:

```bash
docker compose stop scaffold-orchestrator scaffold-postgres
git checkout b7cc33ee -- docker-compose.yml      # the 16 service on scaffold-postgres-data (the commit before this change)
docker compose up -d scaffold-postgres
until [ "$(docker inspect -f '{{.State.Health.Status}}' scaffold-postgres)" = healthy ]; do sleep 2; done
docker compose up -d scaffold-orchestrator && make deploy-smoke
```

Rows written to 18 after step 8 are not in `scaffold-postgres-data`. They cannot simply be copied back: 16's
`pg_restore` refuses 18's archives, and 16's `pg_dump` refuses an 18 server. Carrying them over means a plain-SQL dump
from 18, edited by hand. That has not been rehearsed. Until step 8 nothing has written to 18, so a rollback before
then loses nothing. If `scaffold-postgres-data` itself is damaged, restore the step-2 tar into it (with Postgres
stopped): `docker run --rm -v scaffold-postgres-data:/v -v "$HOME/.cache/scaffold-ops:/b:ro" alpine:3 sh -c "rm -rf
/v/* && tar -xzf /b/scaffold-postgres-data.$TS.tar.gz -C /v"`.

## The other hosts

The server engine (its own compose checkout) needs the same runbook, run there. A new install (`scripts/install.sh`,
`make bootstrap`) starts on 18 directly. CI's service container is on 18 with this change.
