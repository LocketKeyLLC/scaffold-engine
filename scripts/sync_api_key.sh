#!/usr/bin/env bash
# Scaffold Engine — strict sync of SCAFFOLD_API_KEY across its 3 places.
# Sprint X.8 (Tier 2 audit row #8). Use it to propagate the key from .env, or
# to rotate a leaked key (make sync-api-key KEY=sk-scaffold-...).
#
# Three places kept aligned (per OVERVIEW conventions, "API key sync"):
#   1. .env                        SCAFFOLD_API_KEY=...
#   2. ~/.bashrc                   export SCAFFOLD_API_KEY=...
#   3. scaffold-orchestrator env   inherited from .env on restart
#
# §17.3232 — the Open WebUI pipelines are NOT a place any more: they collect
# their own engine-managed key from the engine (§17.3230), so a rotation never
# touches them. This script never writes the key into pipelines/*/valves.json;
# it BLANKS a saved api_key there that equals the old or the new key (with a
# backup, scripts/pipelines_valves_scrub.py) — older installs saved it there.
#
# (3) updates on the next `docker compose restart` — the script prints the
# reminder rather than restarting (destructive, affects the live stack,
# requires explicit user intent).
#
# Usage:
#   make sync-api-key                          # verify + propagate from .env
#   make sync-api-key KEY=sk-scaffold-...      # set new key everywhere
#
# Test overrides:
#   SCAFFOLD_REPO_ROOT=/tmp/scratch ...        # for sandboxed pytest
#   SCAFFOLD_BASHRC_PATH=/tmp/.bashrc ...
#
# Idempotent: silent on matches, summary on changes.
#
# §17.2849 — the API key is ALSO what stored secrets are encrypted with, unless SCAFFOLD_SECRET_KEY is set
# (app/utils/secrets.py derives the Fernet key from SCAFFOLD_SECRET_KEY, else SCAFFOLD_API_KEY): provider keys
# (provider_connections), runner secrets (runner_secrets) and MCP registry headers (mcp_registry, the runner token
# included). Rotating the API key with SCAFFOLD_SECRET_KEY unset made every one of them undecryptable. So before a
# NEW key is written, an unset SCAFFOLD_SECRET_KEY is pinned to the OLD key's value (0600, never printed): the
# encryption key stays the same and only the API key changes. Rotating SCAFFOLD_SECRET_KEY itself is a different
# operation — it needs a re-encrypt (decrypt every stored ciphertext with the old secret, encrypt with the new);
# do not change it by hand.

# §17.277 — strict mode. -e: exit on unhandled non-zero; -u: error
# on unset vars; -o pipefail: surface non-final pipe failures. Each
# script's existing vars use ${VAR:-default} or explicit checks, so
# adding -u doesn't change semantics.
set -euo pipefail

set -euo pipefail

REPO_ROOT="${SCAFFOLD_REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
BASHRC_PATH="${SCAFFOLD_BASHRC_PATH:-$HOME/.bashrc}"

if [[ -t 1 ]]; then
    C_OK=$'\033[1;32m'
    C_WARN=$'\033[1;33m'
    C_INFO=$'\033[1;36m'
    C_DIM=$'\033[2m'
    C_RST=$'\033[0m'
else
    C_OK="" C_WARN="" C_INFO="" C_DIM="" C_RST=""
fi

ENV_FILE="$REPO_ROOT/.env"
KEY="${1:-}"

# ── 1. resolve KEY ─────────────────────────────────────────────────────────
if [[ -z "$KEY" ]]; then
    # No arg: read from .env. This is the "verify and propagate" mode.
    if [[ ! -f "$ENV_FILE" ]]; then
        printf '%sERROR:%s no KEY arg and %s not found.\n' \
            "$C_WARN" "$C_RST" "$ENV_FILE"
        exit 2
    fi
    # Strict grep so we don't match commented-out lines.
    KEY="$(grep -E '^SCAFFOLD_API_KEY=' "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"
    KEY="${KEY%\"}"  # strip optional surrounding quotes
    KEY="${KEY#\"}"
    KEY="${KEY%\'}"
    KEY="${KEY#\'}"
    if [[ -z "$KEY" ]]; then
        printf '%sERROR:%s SCAFFOLD_API_KEY not set in %s.\n' \
            "$C_WARN" "$C_RST" "$ENV_FILE"
        exit 2
    fi
    SOURCE="$ENV_FILE"
else
    SOURCE="argument"
fi

# Sanity check: keys are sk-scaffold-<hex>, ~32+ chars. Catch typos early.
if [[ ! "$KEY" =~ ^sk-scaffold-[A-Za-z0-9]{8,}$ ]]; then
    printf '%sWARN:%s key does not match the expected sk-scaffold-<hex> shape.\n' \
        "$C_WARN" "$C_RST"
    printf '%s     %s proceeding anyway — verify if this was intentional.\n' \
        "$C_DIM" "$C_RST"
fi

printf '%s→%s syncing SCAFFOLD_API_KEY (source: %s)\n' "$C_INFO" "$C_RST" "$SOURCE"
echo

CHANGED=0
NOOP=0

# ── 1b. keep the encryption key when the API key rotates (§17.2849) ──────────
if [[ "$SOURCE" == "argument" && -f "$ENV_FILE" ]]; then
    old_key="$(grep -E '^SCAFFOLD_API_KEY=' "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"
    old_key="${old_key%\"}"; old_key="${old_key#\"}"; old_key="${old_key%\'}"; old_key="${old_key#\'}"
    secret_set="$(grep -E '^SCAFFOLD_SECRET_KEY=.+' "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"
    secret_set="${secret_set%\"}"; secret_set="${secret_set#\"}"
    if [[ -n "$old_key" && "$old_key" != "$KEY" && -z "$secret_set" ]]; then
        tmp="$ENV_FILE.tmp.$$"
        (umask 077; : > "$tmp")
        grep -vE '^SCAFFOLD_SECRET_KEY=' "$ENV_FILE" > "$tmp" || true
        printf 'SCAFFOLD_SECRET_KEY=%s\n' "$old_key" >> "$tmp"
        chmod --reference="$ENV_FILE" "$tmp"
        mv "$tmp" "$ENV_FILE"
        printf '  %s✓%s .env — SCAFFOLD_SECRET_KEY pinned to the previous key, so stored provider keys, runner secrets\n' \
            "$C_OK" "$C_RST"
        printf '      and MCP headers stay readable (value not shown). Restart the orchestrator to pick it up.\n'
        CHANGED=$((CHANGED+1))
    fi
fi

# ── 2. .env (only when KEY came from arg) ──────────────────────────────────
if [[ "$SOURCE" == "argument" ]]; then
    if [[ -f "$ENV_FILE" ]]; then
        existing="$(grep -E '^SCAFFOLD_API_KEY=' "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"
        existing="${existing%\"}"; existing="${existing#\"}"
        if [[ "$existing" == "$KEY" ]]; then
            printf '  %s-%s .env — already up to date\n' "$C_DIM" "$C_RST"
            NOOP=$((NOOP+1))
        else
            # Replace existing line in-place; or append if absent.
            # §17.2180 — the temp file is created 0600 and given the original's mode before the move: `sed > tmp;
            # mv` made .env (every secret the engine has) 0664 under the host's umask 0002.
            tmp="$ENV_FILE.tmp.$$"
            (umask 077; : > "$tmp")
            if grep -qE '^SCAFFOLD_API_KEY=' "$ENV_FILE"; then
                sed -E "s|^SCAFFOLD_API_KEY=.*|SCAFFOLD_API_KEY=$KEY|" "$ENV_FILE" > "$tmp"
            else
                cat "$ENV_FILE" > "$tmp"
                printf 'SCAFFOLD_API_KEY=%s\n' "$KEY" >> "$tmp"
            fi
            chmod --reference="$ENV_FILE" "$tmp"
            mv "$tmp" "$ENV_FILE"
            printf '  %s✓%s .env — updated\n' "$C_OK" "$C_RST"
            CHANGED=$((CHANGED+1))
        fi
    else
        (umask 077; printf 'SCAFFOLD_API_KEY=%s\n' "$KEY" > "$ENV_FILE")
        printf '  %s✓%s .env — created\n' "$C_OK" "$C_RST"
        CHANGED=$((CHANGED+1))
    fi
fi

# ── 3. pipelines/*/valves.json: never the master key (§17.3232) ─────────────
# The pipelines collect their own key; a saved copy of the old or the new master key is blanked (backed up first).
# The keys reach the helper through its environment, never its argv, and it prints no key.
scrub_out="$(SCAFFOLD_API_KEY="$KEY" SCAFFOLD_PREVIOUS_API_KEY="${old_key:-}" \
    python3 "$(dirname "${BASH_SOURCE[0]}")/pipelines_valves_scrub.py" --repo "$REPO_ROOT" --env-file /dev/null)" || true
if [[ -n "$scrub_out" ]]; then
    printf '%s\n' "$scrub_out"
    CHANGED=$((CHANGED+1))
else
    printf '  %s-%s pipelines/*/valves.json — hold no master key (the pipelines collect their own key)\n' \
        "$C_DIM" "$C_RST"
    NOOP=$((NOOP+1))
fi

# ── 4. ~/.bashrc ───────────────────────────────────────────────────────────
EXPORT_LINE="export SCAFFOLD_API_KEY=$KEY"
MARKER="# scaffold-engine: SCAFFOLD_API_KEY (managed by sync_api_key.sh)"

if [[ -f "$BASHRC_PATH" ]]; then
    if grep -qE '^export SCAFFOLD_API_KEY=' "$BASHRC_PATH"; then
        existing_line="$(grep -E '^export SCAFFOLD_API_KEY=' "$BASHRC_PATH" | tail -n1)"
        if [[ "$existing_line" == "$EXPORT_LINE" ]]; then
            printf '  %s-%s %s — already up to date\n' \
                "$C_DIM" "$C_RST" "$BASHRC_PATH"
            NOOP=$((NOOP+1))
        else
            tmp="$BASHRC_PATH.tmp.$$"
            (umask 077; : > "$tmp")
            sed -E "s|^export SCAFFOLD_API_KEY=.*|$EXPORT_LINE|" \
                "$BASHRC_PATH" > "$tmp"
            chmod --reference="$BASHRC_PATH" "$tmp"     # §17.2180 — keep ~/.bashrc's own mode
            mv "$tmp" "$BASHRC_PATH"
            printf '  %s✓%s %s — updated\n' "$C_OK" "$C_RST" "$BASHRC_PATH"
            CHANGED=$((CHANGED+1))
        fi
    else
        # Append with a marker so future updates can find/replace cleanly.
        {
            echo ""
            echo "$MARKER"
            echo "$EXPORT_LINE"
        } >> "$BASHRC_PATH"
        printf '  %s✓%s %s — appended export line\n' \
            "$C_OK" "$C_RST" "$BASHRC_PATH"
        CHANGED=$((CHANGED+1))
    fi
else
    printf '  %s-%s %s — not present, skipped\n' \
        "$C_DIM" "$C_RST" "$BASHRC_PATH"
fi

# ── summary ────────────────────────────────────────────────────────────────
echo
printf '%sDone.%s changed=%d, already-aligned=%d\n' \
    "$C_INFO" "$C_RST" "$CHANGED" "$NOOP"
echo

if [[ "$CHANGED" -gt 0 ]]; then
    printf '%sNext steps:%s\n' "$C_WARN" "$C_RST"
    echo "  1. Restart the orchestrator so its env (3) refreshes from .env (the pipelines need nothing):"
    echo "       docker compose up -d scaffold-orchestrator"
    echo "  2. (this shell) source $BASHRC_PATH    # to refresh \$SCAFFOLD_API_KEY"
    echo "  3. Verify with:  make doctor"
fi
