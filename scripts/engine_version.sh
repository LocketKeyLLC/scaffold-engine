#!/usr/bin/env bash
# §17.3060 — the engine's own version, read from git. One source for every path that builds or checks the image
# (scripts/deploy.sh, `make build`, scripts/deploy_smoke.sh):
#
#   scripts/engine_version.sh commit    → the HEAD SHA, suffixed "-dirty" when a tracked file differs from HEAD
#   scripts/engine_version.sh version   → `git describe --tags --always --dirty` (e.g. v1.7.0-12-g62595f8e-dirty)
#   scripts/engine_version.sh           → both, as ENGINE_COMMIT=… / ENGINE_VERSION=… lines (for reading, not eval)
#
# Prints nothing (exit 0) outside a git checkout: the image then reports "unknown" and the smoke check says so.
# Untracked files do not make a tree dirty here, the same rule `git describe --dirty` uses.
set -euo pipefail

REPO="${ENGINE_VERSION_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
# the repository is named by path: a GIT_DIR inherited from a hook (pre-push sets it) would read another one
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR

ev_commit() {
    local sha
    sha="$(git -C "$REPO" rev-parse --verify -q HEAD 2>/dev/null)" || return 0
    if ! git -C "$REPO" diff --quiet HEAD -- 2>/dev/null; then
        sha="$sha-dirty"
    fi
    printf '%s\n' "$sha"
}

ev_version() {
    git -C "$REPO" describe --tags --always --dirty 2>/dev/null || true
}

case "${1:-}" in
    commit) ev_commit ;;
    version) ev_version ;;
    "") printf 'ENGINE_COMMIT=%s\nENGINE_VERSION=%s\n' "$(ev_commit)" "$(ev_version)" ;;
    *) echo "usage: $0 [commit|version]" >&2; exit 2 ;;
esac
