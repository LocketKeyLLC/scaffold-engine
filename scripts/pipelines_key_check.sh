#!/usr/bin/env bash
# §17.3233 — do the Open WebUI pipelines reach the engine with THEIR OWN key, and never with the master key (§17.3230)?
# One PASS/FAIL/INFO line per check, exit 1 when any FAILs. Shared by `make doctor` (scripts/doctor.sh) and the deploy
# smoke test (scripts/deploy_smoke.sh, with --collect); run it on its own as: bash scripts/pipelines_key_check.sh
#
#   * the pipelines container's environment has no SCAFFOLD_API_KEY (only whether it is set is read, never the value)
#   * no pipelines/<name>/valves.json holds the engine's master key (SHA-256 compared on this host by
#     scripts/pipelines_valves_scrub.py --check; nothing secret is printed)
#   * the engine holds a working key for Open WebUI (GET /admin/frontdoor/owui with the engine key, read-only): its own
#     shared key, or the per-user key while per-person workspaces are on
#   * --collect (the deploy smoke test): from INSIDE the pipelines container, collect the key the way the pipelines do
#     (GET /frontdoor/owui/credential with PIPELINES_API_KEY) and ask the engine who it is (GET /auth/whoami); only
#     the mode and the role come back out, never the key. Collecting makes the shared key when there is none yet,
#     which is what the pipelines' next message does anyway.
#
# PIPELINES_CN (default open-webui-pipelines), API_URL (default http://127.0.0.1:8000).
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/engine_key.sh
. "$REPO/scripts/engine_key.sh"

CN="${PIPELINES_CN:-open-webui-pipelines}"
API_URL="${API_URL:-http://127.0.0.1:8000}"
COLLECT=0
[[ "${1:-}" == "--collect" ]] && COLLECT=1
FAILS=0
pass() { printf 'PASS  %s\n' "$*"; }
fail() { printf 'FAIL  %s\n' "$*"; FAILS=$((FAILS + 1)); }
info() { printf 'INFO  %s\n' "$*"; }

# 1. the container's environment: is SCAFFOLD_API_KEY set at all (printenv's exit status; its output is discarded)
if docker exec "$CN" printenv SCAFFOLD_API_KEY >/dev/null 2>&1; then
    fail "pipelines: the $CN container still has SCAFFOLD_API_KEY (the engine's master key) in its environment — run make deploy (it recreates the container without it)"
else
    pass "pipelines: the $CN container's environment holds no SCAFFOLD_API_KEY"
fi

# 2. the saved valves (host side: the master key is never taken into the container to compare)
while IFS= read -r line; do
    case "$line" in
        "PASS  "*|"FAIL  "*) [[ "$line" == FAIL* ]] && FAILS=$((FAILS + 1)); printf '%s\n' "$line" ;;
        "SKIP  "*) info "${line#SKIP  }" ;;
    esac
done < <(python3 "$REPO/scripts/pipelines_valves_scrub.py" --repo "$REPO" --check 2>&1)

# 3. what the engine says about Open WebUI's key (read-only; the answer carries no key)
FD_JSON="$(scaffold_curl -sS --max-time 10 "$API_URL/admin/frontdoor/owui" 2>/dev/null || true)"
FD_LINE="$(python3 -c 'import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = None
if not isinstance(d, dict) or "mode" not in d:
    print("FAIL  pipelines: could not read the engine'"'"'s Open WebUI key state (GET /admin/frontdoor/owui)")
elif not d.get("pipelines_token_configured"):
    print("FAIL  pipelines: the engine has no OPENWEBUI_PIPELINES_KEY, so Open WebUI cannot collect a key — run make deploy")
elif d["mode"] == "per_user":
    if d.get("key_readable"):
        print("PASS  pipelines: per-person workspaces are on and the engine holds a readable per-user key #%s" % d.get("key_id"))
    else:
        print("FAIL  pipelines: per-person workspaces are on but the engine cannot read its key — replace it in the console (Settings, Access, Open WebUI)")
elif d.get("shared_key_id") is None:
    print("INFO  pipelines: Open WebUI has not collected its own engine key yet (the engine makes it on Open WebUI'"'"'s next message)")
elif not d.get("shared_key_readable"):
    print("INFO  pipelines: the engine cannot read Open WebUI'"'"'s key #%s any more; it replaces it by itself on the next message" % d["shared_key_id"])
elif d.get("shared_key_collected_at"):
    print("PASS  pipelines: Open WebUI uses its own engine key #%s (not the master key), last collected %s" % (d["shared_key_id"], d["shared_key_collected_at"]))
else:
    print("PASS  pipelines: the engine holds Open WebUI'"'"'s own key #%s (not the master key); not collected since the engine started — Open WebUI collects it with its next message" % d["shared_key_id"])
' <<< "$FD_JSON" 2>/dev/null)"
case "$FD_LINE" in
    "FAIL  "*) fail "${FD_LINE#FAIL  }" ;;
    "PASS  "*) pass "${FD_LINE#PASS  }" ;;
    "INFO  "*) info "${FD_LINE#INFO  }" ;;
    *) fail "pipelines: could not read the engine's Open WebUI key state" ;;
esac

# 4. --collect: the pipelines' own path, from inside their container (the key never leaves it)
if [[ $COLLECT -eq 1 ]]; then
    # shellcheck disable=SC2016  # the program runs in the container's python, not in this shell
    PROBE='import json, os, urllib.error, urllib.request
base = (os.getenv("SCAFFOLD_ORCHESTRATOR_URL") or "http://scaffold-orchestrator:8000").rstrip("/")
token = os.getenv("PIPELINES_API_KEY", "").strip()
def get(path, headers):
    req = urllib.request.Request(base + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception as e:
        return 0, {"error": type(e).__name__}
if not token:
    print("ERR no PIPELINES_API_KEY in the container"); raise SystemExit
code, cred = get("/frontdoor/owui/credential", {"Authorization": "Bearer " + token})
key = cred.get("key") if isinstance(cred, dict) else None
if code != 200 or not isinstance(key, str) or not key:
    print("ERR the credential route answered %s %s" % (code, (cred or {}).get("error", ""))); raise SystemExit
code, who = get("/auth/whoami", {"X-API-Key": key})
print("OK %s %s" % (cred.get("mode"), who.get("role") if code == 200 else "refused-%s" % code))'
    out="$(docker exec "$CN" python3 -c "$PROBE" 2>/dev/null | tail -n1)"
    read -r st mode role <<< "$out"
    if [[ "$st" == OK && ( "$role" == admin || "$role" == user ) ]]; then
        pass "pipelines: collected their own engine key from inside the container ($mode) and the engine accepts it"
    elif [[ "$st" == OK ]]; then
        fail "pipelines: the key the pipelines collected ($mode) is not accepted by the engine ($role)"
    else
        fail "pipelines: could not collect their engine key from inside the container (${out:-no answer})"
    fi
fi

[[ $FAILS -eq 0 ]]
