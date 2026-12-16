"""§17.3110 — scripts/pg_major_migrate.sh, the PostgreSQL 16 → 18 dump/restore + verification.

Two layers, both run the real script under bash:
  - its pure helpers (database selection, the globals filter, the fingerprint comparison) on input shaped like what
    Postgres 18's clients really print (the 2026-12-16 rehearsal; role hashes replaced);
  - `main` end to end against a FAKE `docker` on PATH that answers the script's catalog queries the way the two
    servers do and records every client call, to prove the order of operations, the exit-code contract (0 verified,
    1 mismatch, 2 precondition) and that the source is only ever reached read-only.
The real end-to-end proof (a real 16 → real 18, verify, restart/recreate) is the rehearsal in
docs/POSTGRES_18_MIGRATION.md; there are not two Postgres majors in the test lane.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import textwrap

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/pg_major_migrate.sh"


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PG"))}
    env.update(extra)
    return env


def _helper(call: str, stdin: str = "", *args: str) -> subprocess.CompletedProcess:
    """Run one helper of the script: `source` it (main does not run when sourced) and call it."""
    # $0 is not the script, so its `[[ ${BASH_SOURCE[0]} == $0 ]]` guard keeps main from running
    argv = ["bash", "-c", f'source "$1"; shift; {call} "$@"', "helper", str(SCRIPT), *args]
    return subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=30,  # noqa: S603, S607 — the repo script under test
                          env=_clean_env())


# ── select_databases ──────────────────────────────────────────────────────────────────────────────────────────────

#: the live cluster's shape (2026-12-16): concat_ws prints booleans as t/f
CATALOG = textwrap.dedent("""\
    postgres|f|t
    scaffold_engine|f|t
    template1|t|t
    template0|t|f
    scaffold_engine_test|f|t
    scaffold_lab_test|f|t
    scaffold_engine_fix_test|f|t
    scaffold_engine_tmpl_test|f|t
    scaffold_engine_w_agent_a5e1ca862232585b7_test|f|t
    scaffold_engine_w_alpha_test|f|t
    scaffold_engine_w_bravo_test|f|t
""")
DEFAULT_EXCLUDE = "^scaffold_engine_w_.+_test$"


def test_the_throwaway_worker_databases_and_the_templates_are_not_migrated():
    r = _helper("select_databases", CATALOG, DEFAULT_EXCLUDE)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["postgres", "scaffold_engine", "scaffold_engine_fix_test", "scaffold_engine_test",
                                "scaffold_engine_tmpl_test", "scaffold_lab_test"]


def test_selection_reads_text_cast_booleans_too_and_an_empty_exclude_excludes_nothing():
    text_cast = CATALOG.replace("|f|t", "|false|true").replace("|t|t", "|true|true").replace("|t|f", "|true|false")
    r = _helper("select_databases", text_cast, "")
    assert r.stdout.split() == sorted(["postgres", "scaffold_engine", "scaffold_engine_test", "scaffold_lab_test",
                                       "scaffold_engine_fix_test", "scaffold_engine_tmpl_test",
                                       "scaffold_engine_w_agent_a5e1ca862232585b7_test",
                                       "scaffold_engine_w_alpha_test", "scaffold_engine_w_bravo_test"])


# ── filter_globals ────────────────────────────────────────────────────────────────────────────────────────────────

#: pg_dumpall 18 --globals-only against the rehearsal's 16 source (hashes replaced), plus one quoted role name
GLOBALS = textwrap.dedent('''\
    \\restrict madeuprestrictkey
    SET default_transaction_read_only = off;
    CREATE ROLE reh_reader;
    ALTER ROLE reh_reader WITH NOSUPERUSER INHERIT NOCREATEROLE NOCREATEDB LOGIN NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 3 PASSWORD 'SCRAM-SHA-256$4096:made-up';
    CREATE ROLE scaffold;
    ALTER ROLE scaffold WITH SUPERUSER INHERIT CREATEROLE CREATEDB LOGIN REPLICATION BYPASSRLS PASSWORD 'SCRAM-SHA-256$4096:made-up-too';
    CREATE ROLE "Odd ""Name""";
    ALTER ROLE "Odd ""Name""" WITH NOLOGIN;
    ALTER ROLE reh_reader SET statement_timeout TO '5s';
    GRANT pg_read_all_stats TO reh_reader WITH INHERIT TRUE GRANTED BY scaffold;
    \\unrestrict madeuprestrictkey
''')


def test_only_the_create_role_of_a_role_the_target_already_has_is_dropped():
    r = _helper("filter_globals", GLOBALS, "scaffold", "pg_monitor", 'Odd "Name"')
    assert r.returncode == 0, r.stderr
    out = r.stdout.splitlines()
    removed = [line for line in GLOBALS.splitlines() if line not in out]
    assert removed == ["CREATE ROLE scaffold;", 'CREATE ROLE "Odd ""Name""";']
    # the existing roles' attributes and password hash still arrive, and everything else is untouched
    assert any(line.startswith("ALTER ROLE scaffold WITH SUPERUSER") for line in out)
    assert "CREATE ROLE reh_reader;" in out and any(line.startswith("GRANT pg_read_all_stats") for line in out)


def test_with_no_existing_roles_nothing_is_dropped():
    r = _helper("filter_globals", GLOBALS)
    assert r.stdout == GLOBALS


# ── compare_fingerprints ──────────────────────────────────────────────────────────────────────────────────────────

FP = textwrap.dedent("""\
    role|scaffold|t,t,t,t,t,t,t,-1,-,0f1e2d3c4b5a69788796a5b4c3d2e1f0
    database|scaffold_engine|scaffold,UTF8,c,en_US.utf8,en_US.utf8,-1,-
    scaffold_engine|alembic|0020_g10_on_behalf_of
    scaffold_engine|table|public.jobs|33|9b0c1d2e3f405162738495a6b7c8d9e0
    scaffold_engine|table|public.system_flags|7|f960584245ad33b6b3b595a329fe732f
    scaffold_engine|seq|public.llm_call_logs_id_seq|bigint,1,1,9223372036854775807,1,f,5123
    scaffold_lab_test|table|public.jobs|33|9b0c1d2e3f405162738495a6b7c8d9e0
""")


def _compare(tmp_path, src: str, dst: str) -> subprocess.CompletedProcess:
    a, b = tmp_path / "s.fp", tmp_path / "t.fp"
    a.write_text(src)
    b.write_text(dst)
    return _helper("compare_fingerprints", "", str(a), str(b))


def test_identical_fingerprints_in_any_order_compare_equal(tmp_path):
    r = _compare(tmp_path, FP, "".join(reversed(FP.splitlines(keepends=True))))
    assert (r.returncode, r.stdout) == (0, "")


def test_one_changed_row_checksum_is_a_mismatch_naming_both_sides(tmp_path):
    changed = FP.replace("system_flags|7|f960584245ad33b6b3b595a329fe732f", "system_flags|8|0a152599fb65a83b7a501f300e971af3")
    r = _compare(tmp_path, FP, changed)
    assert r.returncode == 1
    assert r.stdout.splitlines() == [
        "MISMATCH only on source: scaffold_engine|table|public.system_flags|7|f960584245ad33b6b3b595a329fe732f",
        "MISMATCH only on target: scaffold_engine|table|public.system_flags|8|0a152599fb65a83b7a501f300e971af3"]


def test_a_line_missing_on_the_target_is_a_mismatch(tmp_path):
    r = _compare(tmp_path, FP, FP.replace("scaffold_lab_test|table|public.jobs|33|9b0c1d2e3f405162738495a6b7c8d9e0\n", ""))
    assert r.returncode == 1
    assert r.stdout.splitlines() == [
        "MISMATCH only on source: scaffold_lab_test|table|public.jobs|33|9b0c1d2e3f405162738495a6b7c8d9e0"]


# ── main, against a fake docker ───────────────────────────────────────────────────────────────────────────────────

FAKE_DOCKER = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Answers pg_major_migrate.sh's `docker exec … <client> …` calls like the two servers would."""
    import json, os, sys
    argv = sys.argv[1:]
    sql = sys.stdin.read() if not sys.stdin.isatty() else ""
    assert argv[:2] == ["exec", "-i"], argv
    i = 2
    env = []
    while argv[i] == "-e":
        env.append(argv[i + 1]); i += 2
    container, tool, rest = argv[i], argv[i + 1], argv[i + 2:]
    side = "SRC" if "-h" in rest else "DST"
    db = rest[rest.index("-d") + 1] if "-d" in rest else (rest[rest.index("-l") + 1] if "-l" in rest else "")
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps({"side": side, "tool": tool, "db": db, "env": env, "container": container,
                            "args": rest, "sql": sql}) + "\\n")
    E = lambda k, d="": os.environ.get(f"FAKE_{side}_{k}", d)
    out = ""
    if tool in ("pg_dump", "pg_dumpall"):
        out = f"-- archive of {db}\\n"
    elif tool == "psql":
        if "server_version_num" in sql: out = E("VER")
        elif "system_identifier" in sql: out = E("ID")
        elif "extname <> 'plpgsql'" in sql: out = "0\\n0"
        elif "datallowconn" in sql: out = os.environ["FAKE_SRC_DBS"]
        elif "FROM pg_database WHERE datname ~" in sql: out = "1"
        elif "rolname <> " in sql: out = E("EXTRA_ROLES")
        elif "SELECT 1 FROM pg_database WHERE datname" in sql:
            out = "1" if sql.split("datname = '")[1].split("'")[0] in E("EXISTING").split() else ""
        elif "WHERE EXISTS (SELECT 1 FROM" in sql: out = E("NONEMPTY") if db == os.environ.get("FAKE_NONEMPTY_DB") else ""
        elif "SELECT rolname FROM pg_roles" in sql: out = "scaffold\\npg_monitor"
        elif "'table|'" in sql: out = E("FP")
    sys.stdout.write(out + ("\\n" if out and not out.endswith("\\n") else ""))
''')


@pytest.fixture
def fake(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    log = tmp_path / "calls.jsonl"

    def run(**env: str) -> tuple[subprocess.CompletedProcess, list[dict]]:
        base = {"FAKE_LOG": str(log), "FAKE_SRC_VER": "160016", "FAKE_DST_VER": "180007", "FAKE_SRC_ID": "111",
                "FAKE_DST_ID": "222", "FAKE_SRC_DBS": "postgres|f|t\nscaffold_engine|f|t\nscaffold_lab_test|f|t\n"
                "scaffold_engine_w_x_test|f|t\ntemplate1|t|t", "FAKE_DST_EXISTING": "postgres scaffold_engine", "PATH": f"{bindir}:{os.environ['PATH']}"}
        base.update(env)
        log.write_text("")
        r = subprocess.run(["bash", str(SCRIPT), "--source-host", "pg-mig-src", "--target-container", "pg18",  # noqa: S603, S607 — the repo script under test, fixed argv
                            "--user", "scaffold", "--out-dir", str(tmp_path / "out")], capture_output=True, text=True,
                           timeout=60, env=_clean_env(**base), stdin=subprocess.DEVNULL)
        return r, [json.loads(line) for line in log.read_text().splitlines()]
    return run


WRITES = {"pg_restore", "vacuumdb", "pg_dumpall", "pg_dump"}


def _no_write_happened(calls: list[dict]) -> bool:
    return not any(c["tool"] in WRITES or (c["side"] == "DST" and "DROP DATABASE" in c["sql"]) for c in calls)


def test_a_source_that_is_not_older_stops_before_anything_is_dumped(fake):
    r, calls = fake(FAKE_SRC_VER="180007")
    assert r.returncode == 2 and "is not older" in r.stderr
    assert _no_write_happened(calls)


def test_the_same_cluster_on_both_sides_stops(fake):
    r, calls = fake(FAKE_DST_ID="111")
    assert r.returncode == 2 and "same cluster" in r.stderr
    assert _no_write_happened(calls)


def test_a_target_with_rows_anywhere_stops_before_any_write(fake):
    r, calls = fake(FAKE_DST_EXISTING="postgres scaffold_engine scaffold_lab_test", FAKE_NONEMPTY_DB="scaffold_lab_test",
                    FAKE_DST_NONEMPTY="public.jobs\npublic.dag_nodes")
    assert r.returncode == 2
    assert "scaffold_lab_test already has rows (public.jobs,public.dag_nodes)" in r.stderr
    assert _no_write_happened(calls)


def test_a_target_with_roles_from_an_earlier_run_stops_before_any_write(fake):
    r, calls = fake(FAKE_DST_EXTRA_ROLES="reh_reader")
    assert r.returncode == 2 and "already has roles besides scaffold (reh_reader)" in r.stderr
    assert _no_write_happened(calls)


def test_the_full_run_order_and_a_verified_exit(fake, tmp_path):
    fp = "table|public.jobs|33|9b0c1d2e3f405162738495a6b7c8d9e0"
    r, calls = fake(FAKE_SRC_FP=fp, FAKE_DST_FP=fp)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "VERIFIED"
    def step(c):
        if c["tool"] != "psql":
            return c["side"], c["tool"], c["db"]
        if c["sql"].startswith("-- archive of"):
            return "DST", "apply globals", c["db"]
        if "DROP DATABASE" in c["sql"]:
            return "DST", c["sql"].strip(), c["db"]
        return None
    steps = [s for s in map(step, calls) if s]
    assert steps == [
        ("SRC", "pg_dumpall", "postgres"), ("DST", "apply globals", "postgres"),
        ("SRC", "pg_dump", "postgres"), ("DST", "pg_restore", "postgres"), ("DST", "vacuumdb", "postgres"),
        # the fresh container's own scaffold_engine (POSTGRES_DB + init.sql, every table empty) is replaced
        ("SRC", "pg_dump", "scaffold_engine"), ("DST", 'DROP DATABASE "scaffold_engine";', "postgres"),
        ("DST", "pg_restore", "postgres"), ("DST", "vacuumdb", "scaffold_engine"),
        ("SRC", "pg_dump", "scaffold_lab_test"), ("DST", "pg_restore", "postgres"),
        ("DST", "vacuumdb", "scaffold_lab_test")]
    dumps = [c for c in calls if c["tool"] == "pg_dump"]
    # the maintenance DB is restored INTO; every other database brings its own CREATE DATABASE (owner, locale, ACL)
    assert ["--create" in c["args"] for c in dumps] == [False, True, True]
    # the throwaway worker database was never dumped, and its fingerprint was never taken
    assert not any("scaffold_engine_w_x_test" == c["db"] for c in calls)
    assert sorted(f.name for f in (tmp_path / "out").iterdir()) == [
        "globals.sql", "postgres.dump", "scaffold_engine.dump", "scaffold_lab_test.dump", "source.fp", "target.fp"]


def test_a_fingerprint_difference_exits_1_not_2(fake):
    r, _ = fake(FAKE_SRC_FP="table|public.jobs|33|aaaa", FAKE_DST_FP="table|public.jobs|32|bbbb")
    assert r.returncode == 1
    assert "MISMATCH only on source: scaffold_engine|table|public.jobs|33|aaaa" in r.stdout
    assert "NOT VERIFIED" in r.stderr and "VERIFIED\n" not in r.stdout


def test_the_source_is_only_ever_reached_read_only_and_the_target_only_locally(fake):
    fp = "table|public.jobs|1|x"
    _, calls = fake(FAKE_SRC_FP=fp, FAKE_DST_FP=fp)
    src = [c for c in calls if c["side"] == "SRC"]
    dst = [c for c in calls if c["side"] == "DST"]
    assert {c["tool"] for c in src} == {"psql", "pg_dump", "pg_dumpall"}
    assert len(src) > 5 and len(dst) > 5
    for c in src:
        opts = next(e for e in c["env"] if e.startswith("PGOPTIONS="))
        assert "-c default_transaction_read_only=on" in opts, c
        assert c["args"][c["args"].index("-h") + 1] == "pg-mig-src"
    assert all("-h" not in c["args"] for c in dst)
    assert {c["container"] for c in calls} == {"pg18"}   # every client is the target container's (new major)


# ── the runbook and the script agree ──────────────────────────────────────────────────────────────────────────────

def test_every_runbook_invocation_uses_only_flags_the_script_accepts():
    """docs/POSTGRES_18_MIGRATION.md is run by hand during the cutover: a flag the script does not know would stop
    it there (exit 2), and a renamed flag would leave the runbook wrong."""
    accepted = set(re.findall(r"^\s+(--[a-z-]+)\)", SCRIPT.read_text(), re.M))
    assert {"--source-host", "--target-container", "--verify-only", "--exclude"} <= accepted
    runbook = (ROOT / "docs/POSTGRES_18_MIGRATION.md").read_text()
    calls = [line for line in runbook.splitlines() if "scripts/pg_major_migrate.sh --" in line]
    assert len(calls) >= 3, calls   # step 6, and step 7's two re-verifications
    for line in calls:
        used = set(re.findall(r"(?<!\S)(--[a-z-]+)", line.split("pg_major_migrate.sh", 1)[1].split(";")[0]))
        assert used and used <= accepted, (line, used - accepted)
        assert "--target-container scaffold-postgres" in line


def _fingerprint_sql() -> str:
    text = SCRIPT.read_text()
    body = text.split("db_fingerprint_sql() {", 1)[1]
    return body.split("\nSQL\n", 1)[0]


def test_an_acl_equal_to_the_owners_default_is_fingerprinted_as_none_17_3112():
    """§17.3112 — live cutover 2026-12-16: 40 tables carried an explicit owner-default ACL (scaffold=arwdDxt/scaffold)
    on 16 and NULL on 18 after the restore (pg_dump writes a default ACL as nothing): 80 false MISMATCH lines. Proven on
    real 16/18 servers: the relation (table AND sequence) and schema ACLs compare against acldefault() on the server
    they are read from, and an ACL with another grantee is still fingerprinted item by item."""
    sql = _fingerprint_sql()
    cls = sql.split("SELECT 'class|'", 1)[1].split(";", 1)[0]
    assert re.search(r"c\.relacl\s*=\s*acldefault\(\(CASE WHEN c\.relkind = 'S' THEN 's' ELSE 'r' END\)::\"char\", "
                     r"c\.relowner\)", cls), cls
    assert "unnest(c.relacl)" in cls          # a non-default ACL still lists every item
    schema = sql.split("SELECT 'schema|'", 1)[1].split(";", 1)[0]
    assert "nspacl = acldefault('n', nspowner)" in schema, schema
    assert "unnest(nspacl)" in schema
