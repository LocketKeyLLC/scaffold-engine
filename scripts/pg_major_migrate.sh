#!/usr/bin/env bash
# §17.3110 — move the engine's PostgreSQL cluster to a NEW major by dump/restore, then prove the copy is exact.
#
# A Postgres major cannot open an older major's data directory, so the upgrade is logical: the NEW major's pg_dumpall
# (globals) and pg_dump (one custom-format archive per database) read the OLD server — Postgres's own advice is to
# dump with the newer client — and pg_restore loads them into an EMPTY server of the new major. Runbook:
# docs/POSTGRES_18_MIGRATION.md.
#
# Every client command runs INSIDE the target container (`docker exec`), so the clients are the new major's and the
# target is reached over its own socket. The SOURCE is reached over the network (--source-host, from the target
# container) and only ever read: every source session runs with default_transaction_read_only=on.
#
# Fails closed:
#   - source major must be lower than the target's, and the two must be different clusters (system identifier);
#   - a database that already exists on the target is replaced only when EVERY table in it is empty (the fresh
#     container's POSTGRES_DB + db/init.sql schema); one row anywhere and the run stops — use --verify-only;
#   - verification compares, for every migrated database, each table's exact row count and a checksum of its rows
#     (md5 over the sorted md5 of every row's text), each sequence, extension (and version), column, index,
#     constraint, trigger, function, view, schema, owner and ACL, the alembic revision, large objects, plus every
#     role (attributes, password hash, memberships, settings) and every database's owner/encoding/locale/ACL.
#     Any difference prints MISMATCH lines and exits 1.
#
# Usage:
#   scripts/pg_major_migrate.sh --source-host HOST --target-container NAME [--source-port 5432] [--user scaffold]
#                               [--out-dir DIR] [--exclude REGEX] [--verify-only]
# Exit: 0 VERIFIED · 1 a verification mismatch · 2 usage, precondition or a failed step.
set -euo pipefail
umask 077   # §17.2854 — the archives and globals.sql hold every secret the engine stores (and the role hashes)

# The coordinator's per-worktree test databases (scaffold_engine_w_<tag>_test): throwaway clones of the pristine
# template scaffold_engine_tmpl_test, recreated on demand by the test runner. Not migrated.
DEFAULT_EXCLUDE='^scaffold_engine_w_.+_test$'

# Session settings that make a row's text form the same on both majors (both sides run this script's psql 18).
FORMAT_OPTS='-c TimeZone=UTC -c DateStyle=ISO,MDY -c IntervalStyle=postgres -c extra_float_digits=1 -c bytea_output=hex'

die() { printf '✗ %s\n' "$*" >&2; exit 2; }
say() { printf '%s\n' "$*" >&2; }

# ── pure helpers (tests/test_pg_major_migrate_17_3110.py drives these directly) ─────────────────────────────────

# stdin: `datname|datistemplate|datallowconn` rows. $1: exclude regex. stdout: the databases to migrate, sorted.
# Templates and databases that refuse connections (template0) are never dumped; template1 is checked separately.
select_databases() {
    local exclude="$1" name tmpl allow
    while IFS='|' read -r name tmpl allow; do
        [[ -n "$name" ]] || continue
        [[ "$tmpl" =~ ^f(alse)?$ && "$allow" =~ ^t(rue)?$ ]] || continue   # boolean output (t) or text cast (true)
        [[ -n "$exclude" && "$name" =~ $exclude ]] && continue   # an empty --exclude excludes nothing
        printf '%s\n' "$name"
    done | LC_ALL=C sort
}

# stdin: pg_dumpall --globals-only output. args: role names that already exist on the target.
# Drops only the `CREATE ROLE <existing>;` line of each such role (the bootstrap superuser initdb made), so the run
# can use ON_ERROR_STOP=1 and the role's following ALTER ROLE still sets its attributes and password hash.
filter_globals() {
    local existing=("$@")
    awk -v names="$(printf '%s\n' "${existing[@]}")" '
        BEGIN { n = split(names, arr, "\n"); for (i = 1; i <= n; i++) if (arr[i] != "") have[arr[i]] = 1 }
        /^CREATE ROLE .*;$/ {
            r = substr($0, 13, length($0) - 13)
            if (r ~ /^".*"$/) { r = substr(r, 2, length(r) - 2); gsub(/""/, "\"", r) }
            if (r in have) next
        }
        { print }'
}

# $1 source fingerprint, $2 target fingerprint (one `kind|key|value…` line each). Prints a MISMATCH line per line that
# is not on both sides and returns 1 if there is any.
compare_fingerprints() {
    local src="$1" dst="$2" out rc=0
    out="$(LC_ALL=C comm -3 <(LC_ALL=C sort -u "$src") <(LC_ALL=C sort -u "$dst"))" || return 2
    [[ -z "$out" ]] && return 0
    while IFS= read -r line; do
        if [[ "$line" == $'\t'* ]]; then
            printf 'MISMATCH only on target: %s\n' "${line#$'\t'}"
        else
            printf 'MISMATCH only on source: %s\n' "$line"
        fi
        rc=1
    done <<<"$out"
    return "$rc"
}

# ── SQL ──────────────────────────────────────────────────────────────────────────────────────────────────────────

# Cluster-wide: roles (built-in pg_* roles differ between majors and are skipped), memberships, role settings and the
# migrated databases' own properties. $1 = the migrated databases as a SQL array literal.
cluster_fingerprint_sql() {
    cat <<SQL
SELECT 'role|' || rolname || '|' || concat_ws(',', rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin,
       rolreplication, rolbypassrls, rolconnlimit, coalesce(rolvaliduntil::text, '-'),
       coalesce(md5(rolpassword), '-'))
  FROM pg_authid WHERE rolname !~ '^pg_';
SELECT 'member|' || r.rolname || '|' || m.rolname || '|' || concat_ws(',', am.admin_option, am.inherit_option,
       am.set_option, g.rolname)
  FROM pg_auth_members am JOIN pg_roles r ON r.oid = am.roleid JOIN pg_roles m ON m.oid = am.member
  JOIN pg_roles g ON g.oid = am.grantor
 WHERE m.rolname !~ '^pg_';
SELECT 'rolesetting|' || coalesce(r.rolname, '*') || '|' || coalesce(d.datname, '*') || '|'
       || array_to_string(s.setconfig, ',')
  FROM pg_db_role_setting s LEFT JOIN pg_roles r ON r.oid = s.setrole LEFT JOIN pg_database d ON d.oid = s.setdatabase
 WHERE coalesce(d.datname = ANY ('$1'::text[]), true);
SELECT 'database|' || datname || '|' || concat_ws(',', pg_get_userbyid(datdba), pg_encoding_to_char(encoding),
       datlocprovider, datcollate, datctype, datconnlimit,
       coalesce((SELECT string_agg(a::text, ' ' ORDER BY a::text) FROM unnest(datacl) a), '-'))
  FROM pg_database WHERE datname = ANY ('$1'::text[]);
SQL
}

# Per database. Every user table (and populated materialized view) gets one exact line: rows and a checksum of the
# rows' text. Three differences between the majors are NOT data and are normalised (rehearsal 2026-12-16):
#   - PG18 records NOT NULL as pg_constraint rows (contype 'n'), 16 does not: nullability is compared per column
#     instead, and those rows are skipped;
#   - the deparser changed: 16 prints `(status)::text = ANY ((ARRAY['a'::character varying])::text[])`, 18 prints
#     `… ANY (ARRAY[('a'::character varying)::text])` for the same predicate. Index, constraint, trigger and view
#     definitions are compared with casts, parentheses and spaces removed (columns, literals, operators still count);
#   - PG17 added the MAINTAIN privilege (`m`): an owner's materialised ACL reads arwdDxt on 16 and arwdDxtm on 18.
#     `m` is dropped from relation ACL items before comparing.
#   - §17.3112 — an ACL that equals the owner's default (`acldefault`, on the server it is read from) is the same
#     access as no ACL at all, and pg_dump writes it as nothing. Live 2026-12-16: 40 tables carried an explicit
#     `scaffold=arwdDxt/scaffold` on 16 and NULL on 18 after the restore — 80 false MISMATCH lines. Relation and schema
#     ACLs equal to their default are fingerprinted as `-` (an ACL with any other grantee or privilege still counts).
db_fingerprint_sql() {
    cat <<'SQL'
SELECT format($q$SELECT 'table|' || %L || '|' || count(*) || '|' || coalesce(md5(string_agg(h, '' ORDER BY h)), '-')
                  FROM (SELECT md5(t::text) AS h FROM %I.%I t) s$q$,
              n.nspname || '.' || c.relname, n.nspname, c.relname)
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r', 'm') AND (c.relkind <> 'm' OR c.relispopulated)
   AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_(toast|temp)'
 ORDER BY 1
\gexec
SELECT format($q$SELECT 'alembic|' || coalesce(string_agg(version_num, ',' ORDER BY version_num), '(empty)')
                  FROM public.alembic_version$q$)
 WHERE to_regclass('public.alembic_version') IS NOT NULL
\gexec
SELECT 'alembic|(no table)' WHERE to_regclass('public.alembic_version') IS NULL;
SELECT 'seq|' || schemaname || '.' || sequencename || '|' || concat_ws(',', data_type, start_value, min_value,
       max_value, increment_by, cycle, coalesce(last_value::text, 'never-called'))
  FROM pg_sequences;
SELECT 'ext|' || extname || '|' || extversion || '|' || extnamespace::regnamespace FROM pg_extension;
SELECT 'schema|' || nspname || '|' || pg_get_userbyid(nspowner) || '|'
       || CASE WHEN nspacl IS NULL OR nspacl = acldefault('n', nspowner) THEN '-'
               ELSE (SELECT string_agg(a::text, ' ' ORDER BY a::text) FROM unnest(nspacl) a) END
  FROM pg_namespace WHERE nspname NOT IN ('pg_catalog', 'information_schema') AND nspname !~ '^pg_(toast|temp)';
SELECT 'class|' || c.oid::regclass || '|' || c.relkind::text || '|' || pg_get_userbyid(c.relowner) || '|'
       || CASE WHEN c.relacl IS NULL
                     OR c.relacl = acldefault((CASE WHEN c.relkind = 'S' THEN 's' ELSE 'r' END)::"char", c.relowner) THEN '-'
               ELSE (SELECT string_agg(regexp_replace(a::text, '^([^=]*=[^/m]*)m\*?', '\1'), ' ' ORDER BY a::text)
                       FROM unnest(c.relacl) a) END
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_(toast|temp)';
SELECT 'column|' || a.attrelid::regclass || '|' || a.attname || '|' || format_type(a.atttypid, a.atttypmod) || '|'
       || a.attnotnull || '|' || coalesce(pg_get_expr(d.adbin, d.adrelid), '-')
  FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
 WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
   AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_(toast|temp)';
SELECT 'index|' || schemaname || '.' || indexname || '|'
       || regexp_replace(regexp_replace(indexdef, '::[a-z][a-z0-9_ ]*(\[\])?', '', 'g'), '[() ]', '', 'g')
  FROM pg_indexes WHERE schemaname NOT IN ('pg_catalog', 'information_schema') AND schemaname !~ '^pg_(toast|temp)';
SELECT 'constraint|' || conrelid::regclass || '|' || conname || '|' || contype::text || '|'
       || regexp_replace(regexp_replace(pg_get_constraintdef(oid), '::[a-z][a-z0-9_ ]*(\[\])?', '', 'g'), '[() ]', '', 'g')
  FROM pg_constraint
 WHERE contype <> 'n' AND connamespace::regnamespace::text NOT IN ('pg_catalog', 'information_schema');
SELECT 'trigger|' || tgrelid::regclass || '|' || tgname || '|'
       || regexp_replace(regexp_replace(pg_get_triggerdef(oid), '::[a-z][a-z0-9_ ]*(\[\])?', '', 'g'), '[() ]', '', 'g')
  FROM pg_trigger WHERE NOT tgisinternal;
SELECT 'function|' || p.oid::regprocedure || '|' || md5(pg_get_functiondef(p.oid))
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE p.prokind IN ('f', 'p') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
   AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid
                                               AND d.deptype = 'e');
SELECT 'view|' || schemaname || '.' || viewname || '|'
       || md5(regexp_replace(regexp_replace(definition, '::[a-z][a-z0-9_ ]*(\[\])?', '', 'g'), '[() \n]', '', 'g'))
  FROM pg_views WHERE schemaname NOT IN ('pg_catalog', 'information_schema');
SELECT 'largeobjects|' || count(*) FROM pg_largeobject_metadata;
SQL
}

# Objects a user put in template1 would be lost (pg_dumpall does not dump it either way here): refuse instead.
TEMPLATE1_SQL="SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_(toast|temp)'
  UNION ALL SELECT count(*) FROM pg_extension WHERE extname <> 'plpgsql'"

# Every table of the current database is empty → prints nothing. Otherwise one `schema.table` per non-empty table.
NONEMPTY_SQL=$(cat <<'SQL'
SELECT format($q$SELECT %L WHERE EXISTS (SELECT 1 FROM %I.%I)$q$, n.nspname || '.' || c.relname, n.nspname, c.relname)
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_(toast|temp)'
\gexec
SQL
)

# ── the two sides (every client runs in the target container) ─────────────────────────────────────────────────────

SRC_HOST="" SRC_PORT=5432 TARGET="" PGU="" OUT="" EXCLUDE="$DEFAULT_EXCLUDE" VERIFY_ONLY=0

# The ONLY way this script reaches the source: read-only sessions.
src() {   # src <client> [args…]   (psql, pg_dump, pg_dumpall)
    local tool="$1"; shift
    docker exec -i -e PGOPTIONS="-c default_transaction_read_only=on $FORMAT_OPTS" "$TARGET" \
        "$tool" -h "$SRC_HOST" -p "$SRC_PORT" -U "$PGU" "$@"
}
dst() {   # dst <client> [args…]   — the target over its local socket
    local tool="$1"; shift
    docker exec -i -e PGOPTIONS="$FORMAT_OPTS" "$TARGET" "$tool" -U "$PGU" "$@"
}
src_sql() { src psql -X -A -t -q -v ON_ERROR_STOP=1 -d "$1" -f -; }
dst_sql() { dst psql -X -A -t -q -v ON_ERROR_STOP=1 -d "$1" -f -; }

fingerprint() {   # fingerprint src|dst <out-file>
    local side="$1" file="$2" db
    { cluster_fingerprint_sql "$DB_ARRAY" | "${side}_sql" postgres
      for db in "${DBS[@]}"; do
          db_fingerprint_sql | "${side}_sql" "$db" | sed "s/^/$db|/"
      done; } | LC_ALL=C sort > "$file"
}

target_has_db() { printf "SELECT 1 FROM pg_database WHERE datname = '%s'\n" "${1//\'/\'\'}" | dst_sql postgres | grep -qx 1; }

# The target must be EMPTY: no role but the bootstrap superuser, and no row in any table of a database this run would
# replace. Checked for every database BEFORE anything is written, so a second run stops at once.
target_is_empty() {
    local db hit roles
    roles="$(printf "SELECT rolname FROM pg_roles WHERE rolname !~ '^pg_' AND rolname <> '%s'\n" "${PGU//\'/\'\'}" \
             | dst_sql postgres | paste -sd, -)"
    [[ -z "$roles" ]] || die "target already has roles besides $PGU ($roles). Already migrated? Re-run with --verify-only."
    for db in "${DBS[@]}"; do
        target_has_db "$db" || continue
        hit="$(printf '%s\n' "$NONEMPTY_SQL" | dst_sql "$db" | paste -sd, -)"
        [[ -z "$hit" ]] || die "target database $db already has rows ($hit) — not replacing it. Already migrated? Re-run with --verify-only."
    done
}

migrate() {
    local existing db
    target_is_empty
    say "→ globals (roles, memberships, role settings)"
    src pg_dumpall --globals-only --no-tablespaces -l postgres > "$OUT/globals.sql"
    mapfile -t existing < <(echo "SELECT rolname FROM pg_roles" | dst_sql postgres)
    filter_globals "${existing[@]}" < "$OUT/globals.sql" | dst_sql postgres >/dev/null

    for db in "${DBS[@]}"; do
        say "→ $db: dump (pg_dump $TARGET_MAJOR client against the $SOURCE_MAJOR server)"
        if [[ "$db" == postgres ]]; then   # the maintenance database always exists: restore INTO it
            src pg_dump -Fc -d "$db" > "$OUT/$db.dump"
            say "→ $db: restore"
            dst pg_restore --exit-on-error -d postgres < "$OUT/$db.dump"
        else
            src pg_dump -Fc --create -d "$db" > "$OUT/$db.dump"
            if target_has_db "$db"; then
                say "  target $db exists with every table empty (a fresh container's POSTGRES_DB + init.sql) — dropping it"
                printf 'DROP DATABASE %s;\n' "\"${db//\"/\"\"}\"" | dst_sql postgres
            fi
            say "→ $db: restore"
            dst pg_restore --exit-on-error --create -d postgres < "$OUT/$db.dump"
        fi
        say "→ $db: ANALYZE"
        dst vacuumdb --analyze-only --quiet -d "$db"
    done
}

main() {
    set -E
    trap 'say "✗ failed at line $LINENO: $BASH_COMMAND"; exit 2' ERR   # a failed step is exit 2, never 1 (= mismatch)
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --source-host) SRC_HOST="${2:?}"; shift 2 ;;
            --source-port) SRC_PORT="${2:?}"; shift 2 ;;
            --target-container) TARGET="${2:?}"; shift 2 ;;
            --user) PGU="${2:?}"; shift 2 ;;
            --out-dir) OUT="${2:?}"; shift 2 ;;
            --exclude) EXCLUDE="${2:?}"; shift 2 ;;
            --verify-only) VERIFY_ONLY=1; shift ;;
            -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
            *) die "unknown argument: $1 (see --help)" ;;
        esac
    done
    [[ -n "$SRC_HOST" && -n "$TARGET" ]] || die "--source-host and --target-container are required (see --help)"
    if [[ -z "$PGU" ]]; then   # the .env line read as text, never sourced
        PGU="$(grep -E '^POSTGRES_USER=' .env 2>/dev/null | tail -1 | cut -d= -f2- || true)"
        PGU="${PGU:-scaffold}"
    fi
    OUT="${OUT:-.backups/pgmigrate/$(date -u +%Y%m%d_%H%M%SZ)}"
    mkdir -p "$OUT"; chmod 700 "$OUT"

    local s_ver t_ver s_id t_id t1
    s_ver="$(echo 'SHOW server_version_num' | src_sql postgres)" || die "source $SRC_HOST:$SRC_PORT unreachable from $TARGET"
    t_ver="$(echo 'SHOW server_version_num' | dst_sql postgres)" || die "target container $TARGET not answering"
    SOURCE_MAJOR=$((s_ver / 10000)); TARGET_MAJOR=$((t_ver / 10000))
    s_id="$(echo 'SELECT system_identifier FROM pg_control_system()' | src_sql postgres)"
    t_id="$(echo 'SELECT system_identifier FROM pg_control_system()' | dst_sql postgres)"
    [[ "$s_id" != "$t_id" ]] || die "source and target are the same cluster ($s_id)"
    (( SOURCE_MAJOR < TARGET_MAJOR )) || die "source major $SOURCE_MAJOR is not older than the target's $TARGET_MAJOR"
    say "source $SRC_HOST:$SRC_PORT = PostgreSQL $s_ver · target $TARGET = PostgreSQL $t_ver · out $OUT"

    t1="$(echo "$TEMPLATE1_SQL" | src_sql template1 | paste -sd,)"
    [[ "$t1" == "0,0" ]] || die "source template1 holds user objects/extensions ($t1): dump them by hand first"

    mapfile -t DBS < <(echo "SELECT concat_ws('|', datname, datistemplate, datallowconn) FROM pg_database" \
                       | src_sql postgres | select_databases "$EXCLUDE")
    [[ ${#DBS[@]} -gt 0 ]] || die "no database to migrate on the source"
    DB_ARRAY="{$(IFS=,; printf '%s' "${DBS[*]}")}"
    local skipped=0
    [[ -z "$EXCLUDE" ]] || skipped="$(printf "SELECT count(*) FROM pg_database WHERE datname ~ '%s'\n" \
                                     "${EXCLUDE//\'/\'\'}" | src_sql postgres)"
    say "databases: ${DBS[*]}  (excluded by /$EXCLUDE/: $skipped)"

    [[ "$VERIFY_ONLY" == 1 ]] || migrate

    say "→ verify"
    fingerprint src "$OUT/source.fp"
    fingerprint dst "$OUT/target.fp"
    local tables rows
    tables="$(grep -c '^[^|]*|table|' "$OUT/source.fp" || true)"
    rows="$(awk -F'|' '$2 == "table" { n += $4 } END { print n + 0 }' "$OUT/source.fp")"
    if compare_fingerprints "$OUT/source.fp" "$OUT/target.fp"; then
        say "  $(wc -l < "$OUT/source.fp") fingerprint lines, $tables tables, $rows rows in ${#DBS[@]} databases: identical"
        grep '|alembic|' "$OUT/target.fp" >&2 || true
        echo "VERIFIED"
        return 0
    fi
    say "✗ NOT VERIFIED — see the MISMATCH lines above (fingerprints: $OUT/source.fp, $OUT/target.fp)"
    return 1
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
