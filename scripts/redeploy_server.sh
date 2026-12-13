#!/usr/bin/env bash
# §17.2250 — redeploy the server engine (a guest such as VM 110) at ONE exact commit, with a FIXED program.
#
# Until now each redeploy was a node the engine's LLM drafted from an 11 KB prompt ("main <sha>; it carries … on top
# of …"), approved frame by frame; the drafted wrapper changed between runs, and it checked out whatever origin/main
# was at run time, not the commit named in its title. This script is the whole procedure, the same every time:
#
#   local      the commit exists here and is on origin/main; the settings file is plain KEY=VALUE with no secret
#              names; an optional clock check (SCAFFOLD_REDEPLOY_CLOCK_CHECK, e.g. the skill's reboot_clock.py) passes
#   preflight  (read-only, in the guest) no assist turn is running there, no redeploy unit is already active
#   start      fetch; refuse unless <sha> is on the guest's origin/main; checkout --detach <sha>; write the settings
#              (umask 077); run scripts/deploy_on_guest.sh DETACHED in a transient systemd unit, logging to /var/log
#   status     polled until the unit wrote its exit code
#   verify     (read-only) HEAD == <sha>, /health says healthy, and Ollama still runs with the compose file named
#              by EXPECT_OLLAMA_COMPOSE (when set)
#
# The guest is reached over ssh with key auth and runs the program with `sudo -n` (passwordless sudo), so no password
# is ever handled here (§17.2033: a password sharing a stream with a script leaked into a root-owned file). Each
# phase is the same fixed program, copied to a temp file and run as `sudo -n bash <file> <phase>`.
#
# Usage:
#   scripts/redeploy_server.sh --sha <sha> [--settings FILE] [--target USER@HOST] [--apply] [--allow-busy]
#   Without --apply it is a DRY RUN: it validates, prints the program each phase would run, `bash -n`s it, and never
#   contacts the guest.
# Defaults (operator state, never in the repo — the settings carry LAN addresses):
#   --settings  ${SCAFFOLD_OPS_STATE:-~/.cache/scaffold-ops}/server-deploy.env
#   --target    $SCAFFOLD_SERVER_SSH
#   SCAFFOLD_SERVER_REPO (default /opt/scaffold-engine), EXPECT_OLLAMA_COMPOSE, OLLAMA_CONTAINER (default ollama),
#   REDEPLOY_WAIT_S (default 5400), REDEPLOY_POLL_S (default 20), REDEPLOY_GIT_DIR (default this checkout).
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="${SCAFFOLD_OPS_STATE:-$HOME/.cache/scaffold-ops}"
SHA_IN=""
SETTINGS="$STATE/server-deploy.env"
TARGET="${SCAFFOLD_SERVER_SSH:-}"
APPLY=0
ALLOW_BUSY=0
GUEST_REPO="${SCAFFOLD_SERVER_REPO:-/opt/scaffold-engine}"
OLLAMA="${OLLAMA_CONTAINER:-ollama}"
EXPECT_OLLAMA="${EXPECT_OLLAMA_COMPOSE:-}"
WAIT_S="${REDEPLOY_WAIT_S:-5400}"
POLL_S="${REDEPLOY_POLL_S:-20}"
GIT_DIR_LOCAL="${REDEPLOY_GIT_DIR:-$REPO_ROOT}"
UPSTREAM="https://github.com/LocketKeyLLC/scaffold-engine.git"

die() { echo "redeploy: $*" >&2; exit 2; }

while [ $# -gt 0 ]; do
    case "$1" in
        --sha) SHA_IN="${2:-}"; shift 2 ;;
        --settings) SETTINGS="${2:-}"; shift 2 ;;
        --target) TARGET="${2:-}"; shift 2 ;;
        --apply) APPLY=1; shift ;;
        --allow-busy) ALLOW_BUSY=1; shift ;;
        -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
        *) die "unknown argument: $1" ;;
    esac
done

# ── local checks ─────────────────────────────────────────────────────────────
[[ "$SHA_IN" =~ ^[0-9a-f]{7,40}$ ]] || die "--sha must be 7-40 lowercase hex characters, got '$SHA_IN'"
SHA="$(git -C "$GIT_DIR_LOCAL" rev-parse --verify --quiet "${SHA_IN}^{commit}")" || die "$SHA_IN is not a commit in $GIT_DIR_LOCAL (git fetch origin first)"
git -C "$GIT_DIR_LOCAL" merge-base --is-ancestor "$SHA" refs/remotes/origin/main \
    || die "$SHA is not on origin/main — the server deploys merged commits only"
TAG="${SHA:0:12}"
[[ "$GUEST_REPO" =~ ^/[A-Za-z0-9/_.-]+$ ]] || die "SCAFFOLD_SERVER_REPO must be an absolute plain path"
[[ "$OLLAMA" =~ ^[A-Za-z0-9_.-]+$ ]] || die "OLLAMA_CONTAINER must be a plain name"
[[ -z "$EXPECT_OLLAMA" || "$EXPECT_OLLAMA" =~ ^[A-Za-z0-9_./-]+$ ]] || die "EXPECT_OLLAMA_COMPOSE must be a plain file name"
case "$WAIT_S$POLL_S" in *[!0-9]*) die "REDEPLOY_WAIT_S / REDEPLOY_POLL_S must be seconds" ;; esac

[ -f "$SETTINGS" ] || die "no settings file $SETTINGS (plain KEY=VALUE lines for scripts/deploy_on_guest.sh)"
SETTINGS_BODY=""
n=0
while IFS= read -r line || [ -n "$line" ]; do
    n=$((n + 1))
    case "$line" in ''|\#*) continue ;; esac
    [[ "$line" =~ ^([A-Z][A-Z0-9_]*)=(.*)$ ]] || die "settings line $n is not KEY=VALUE"
    key="${BASH_REMATCH[1]}"
    # deploy_on_guest.sh generates every secret in the guest; one in this file would travel over ssh and sit in
    # /root/scaffold-deploy.env in clear
    [[ "$key" =~ (KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL) ]] && die "settings line $n names a secret ($key) — secrets are generated in the guest, never sent"
    SETTINGS_BODY+="$line"$'\n'
done < "$SETTINGS"
[ -n "$SETTINGS_BODY" ] || die "settings file $SETTINGS holds no KEY=VALUE line"

# ── the fixed guest program (phase = $1) ────────────────────────────────────
remote_program() {
    printf 'SHA=%q\nTAG=%q\nREPO=%q\nUPSTREAM=%q\nOLLAMA=%q\n' "$SHA" "$TAG" "$GUEST_REPO" "$UPSTREAM" "$OLLAMA"
    cat <<'PROGRAM'
set -uo pipefail
PHASE="${1:?phase}"
UNIT="scaffold-redeploy-$TAG"
LOG="/var/log/scaffold-redeploy-$TAG.log"
RC="/var/log/scaffold-redeploy-$TAG.rc"
exec </dev/null
case "$PHASE" in
preflight)
    pgu=$(sed -n 's/^POSTGRES_USER=//p' "$REPO/.env" 2>/dev/null | tail -n 1)
    turns=$(docker exec scaffold-postgres psql -U "${pgu:-scaffold}" -d scaffold_engine -Atc \
        "SELECT count(*) FROM assist_turn_runs WHERE status = 'running'" 2>/dev/null || echo unknown)
    echo "running_turns=${turns:-unknown}"
    echo "current=$(git -C "$REPO" rev-parse HEAD 2>/dev/null || echo none)"
    echo "unit=$(systemctl is-active "$UNIT" 2>/dev/null || true)"
    ;;
start)
    set -e
    command -v git >/dev/null 2>&1 || DEBIAN_FRONTEND=noninteractive apt-get install -y git >/dev/null
    [ -d "$REPO/.git" ] || git clone --quiet "$UPSTREAM" "$REPO"
    git -C "$REPO" fetch --quiet origin
    git -C "$REPO" merge-base --is-ancestor "$SHA" origin/main || { echo "REFUSE: $SHA is not on the guest's origin/main"; exit 3; }
    git -C "$REPO" checkout --quiet --detach "$SHA"
    [ "$(git -C "$REPO" rev-parse HEAD)" = "$SHA" ] || { echo "REFUSE: HEAD is not $SHA after checkout"; exit 3; }
    if [ "$(systemctl is-active "$UNIT" 2>/dev/null || true)" = active ]; then echo "REFUSE: $UNIT is already running"; exit 3; fi
    systemctl reset-failed "$UNIT" >/dev/null 2>&1 || true
    ( umask 077; cat > /root/scaffold-deploy.env ) <<'SCAFFOLD_DEPLOY_SETTINGS'
PROGRAM
    printf '%s' "$SETTINGS_BODY"
    cat <<'PROGRAM'
SCAFFOLD_DEPLOY_SETTINGS
    rm -f "$RC"
    systemd-run --quiet --unit "$UNIT" --property=Type=exec /bin/bash -c \
        "bash '$REPO/scripts/deploy_on_guest.sh' /root/scaffold-deploy.env > '$LOG' 2>&1; echo \$? > '$RC'"
    echo "started $UNIT at $(git -C "$REPO" log -1 --format='%h %s')"
    ;;
status)
    if [ -f "$RC" ]; then echo "rc=$(cat "$RC")"; else echo "running"; fi
    tail -n 3 "$LOG" 2>/dev/null | sed 's/^/  | /'
    ;;
verify)
    echo "head=$(git -C "$REPO" rev-parse HEAD 2>/dev/null || echo none)"
    echo "health=$(curl -s --max-time 10 http://localhost:8000/health | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status"))' 2>/dev/null || echo unreachable)"
    echo "ollama_files=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$OLLAMA" 2>/dev/null || echo none)"
    # §17.2848 — the copy deploy_on_guest.sh took before the migrations ran
    echo "predeploy_dump=$(ls -1 "$REPO"/.backups/predeploy/*.dump 2>/dev/null | sort | tail -n 1 || true)"
    ;;
*)
    echo "unknown phase $PHASE"; exit 2 ;;
esac
PROGRAM
}

PROGRAM_TEXT="$(remote_program)"
bash -n <(printf '%s\n' "$PROGRAM_TEXT") || die "the generated guest program does not parse (bash -n) — not sending it"

if [ "$APPLY" = 0 ]; then
    echo "redeploy DRY RUN — nothing is contacted"
    echo "  commit:   $SHA (on origin/main)"
    echo "  target:   ${TARGET:-<unset: --target or SCAFFOLD_SERVER_SSH>}  repo $GUEST_REPO"
    echo "  settings: $SETTINGS ($(printf '%s' "$SETTINGS_BODY" | grep -c .) lines)"
    echo "  phases:   preflight → start → status (every ${POLL_S}s, up to ${WAIT_S}s) → verify"
    echo "  guest program (bash -n OK), run in the guest as: sudo -n bash <copy> <phase>"
    printf '%s\n' "$PROGRAM_TEXT" | sed 's/^/    /'
    exit 0
fi

# ── apply ────────────────────────────────────────────────────────────────────
[[ "$TARGET" =~ ^[A-Za-z0-9._-]+@[A-Za-z0-9._:-]+$ ]] || die "--apply needs --target USER@HOST (or SCAFFOLD_SERVER_SSH)"
SSHO=(-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15)
# The program travels on stdin into a user-owned 0600 temp file (no secret in it), then runs from that FILE: run from
# stdin, a command inside it that reads stdin would eat the rest of the program.
guest() {
    printf '%s\n' "$PROGRAM_TEXT" | ssh "${SSHO[@]}" "$TARGET" \
        "f=\$(mktemp) && cat > \"\$f\" && sudo -n bash \"\$f\" $1; rc=\$?; rm -f \"\$f\"; exit \$rc"
}

if [ -n "${SCAFFOLD_REDEPLOY_CLOCK_CHECK:-}" ]; then
    echo "▶ clock check: $SCAFFOLD_REDEPLOY_CLOCK_CHECK"
    bash -c "$SCAFFOLD_REDEPLOY_CLOCK_CHECK" || { echo "redeploy: the clock check refused (a host reboot is due) — try later" >&2; exit 4; }
fi

echo "▶ preflight"
pre="$(guest preflight)" || { echo "redeploy: preflight failed (ssh / sudo -n?):" >&2; printf '%s\n' "$pre" >&2; exit 5; }
printf '%s\n' "$pre" | sed 's/^/  /'
turns="$(printf '%s\n' "$pre" | sed -n 's/^running_turns=//p')"
unit="$(printf '%s\n' "$pre" | sed -n 's/^unit=//p')"
[ "$unit" = active ] && { echo "redeploy: a redeploy of $TAG is already running in the guest" >&2; exit 4; }
if [ "$turns" != 0 ] && [ "$ALLOW_BUSY" = 0 ]; then
    echo "redeploy: the server engine has running assist turns ($turns) — a redeploy would cut them. --allow-busy to override." >&2
    exit 4
fi

echo "▶ start"
out="$(guest start)"; rc=$?
printf '%s\n' "$out" | sed 's/^/  /'
[ "$rc" = 0 ] && printf '%s\n' "$out" | grep -q '^started ' || { echo "redeploy: start failed (exit $rc)" >&2; exit 5; }

echo "▶ waiting for deploy_on_guest.sh (up to ${WAIT_S}s)"
deadline=$(( SECONDS + WAIT_S ))
misses=0
drc=""
while [ "$SECONDS" -lt "$deadline" ]; do
    sleep "$POLL_S"
    if ! st="$(guest status)"; then
        misses=$((misses + 1)); echo "  (status read failed, $misses in a row)"
        [ "$misses" -ge 10 ] && { echo "redeploy: lost the guest for 10 polls" >&2; exit 5; }
        continue
    fi
    misses=0
    printf '%s\n' "$st" | sed 's/^/  /'
    drc="$(printf '%s\n' "$st" | sed -n 's/^rc=//p')"
    [ -n "$drc" ] && break
done
[ -n "$drc" ] || { echo "redeploy: deploy_on_guest.sh did not finish in ${WAIT_S}s (unit scaffold-redeploy-$TAG keeps running)" >&2; exit 5; }
[ "$drc" = 0 ] || { echo "redeploy: deploy_on_guest.sh exited $drc — /var/log/scaffold-redeploy-$TAG.log in the guest" >&2; exit 6; }

echo "▶ verify"
for i in 1 2 3 4 5 6 7 8 9 10; do
    v="$(guest verify)" || v=""
    head_now="$(printf '%s\n' "$v" | sed -n 's/^head=//p')"
    health="$(printf '%s\n' "$v" | sed -n 's/^health=//p')"
    files="$(printf '%s\n' "$v" | sed -n 's/^ollama_files=//p')"
    [ "$health" = healthy ] && break
    [ "$i" -lt 10 ] && sleep "$POLL_S"
done
printf '%s\n' "$v" | sed 's/^/  /'
[ "$head_now" = "$SHA" ] || { echo "redeploy: the guest's HEAD is '$head_now', not $SHA" >&2; exit 6; }
[ "$health" = healthy ] || { echo "redeploy: /health in the guest says '$health'" >&2; exit 6; }
if [ -n "$EXPECT_OLLAMA" ] && [[ "$files" != *"$EXPECT_OLLAMA"* ]]; then
    echo "redeploy: Ollama runs with '$files', not $EXPECT_OLLAMA" >&2; exit 6
fi
echo "deployed $TAG"
