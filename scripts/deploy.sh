#!/usr/bin/env bash
# §17.3000 — `make deploy`: one command that brings the WHOLE running stack onto this checkout, then proves it.
#
# `make build` names three services (rehearsal, enginetest, orchestrator). On the 2026-12-15 laptop rebuild that left
# open-webui stopped on its old image, never touched scaffold-ntfy or scaffold-phoenix, never rebuilt the four sandbox
# sidecars — and a Phoenix image roll then 401'd every exported span until someone read the log by hand. This:
#
#   1. refuses while assist turns are in flight (scripts/assist_inflight_check.sh; FORCE_DEPLOY=1 overrides)
#   2. dumps Postgres (scripts/predeploy_dump.sh)
#   3. reads the profiles the stack runs (scripts/deploy_lib.sh: COMPOSE_PROFILES + every profile with a container)
#   4. pulls the pinned images of those profiles' services
#   5. backs up the open-webui volume when its image is about to change (its migrations are one-way)
#   6. builds the engine images (docker layer cache keeps it cheap) and each sidecar whose build context
#      (docker/<name>/) no longer matches the content hash stamped on its image
#   7. `up -d` across every active profile: compose recreates each service whose image or config changed
#   8. runs scripts/deploy_smoke.sh and exits with its status
#   §17.3190 — around step 7, when scaffold-phoenix runs: Phoenix's sign-in is switched on (secrets generated into .env,
#   the engine's Phoenix key minted and saved; rolled back if it cannot finish). PHOENIX_AUTH_AUTO=false skips it.
#   §17.3232 — before step 7, when the pipelines run: a valves.json that still holds the engine's master key (saved by
#   older installs) has it blanked, with a backup (scripts/pipelines_valves_scrub.py; the pipelines collect their own
#   key now), and the pipelines container is recreated so no copy stays in its memory.
#
# §17.3060 — ENGINE_COMMIT / ENGINE_VERSION are exported before the build (scripts/engine_version.sh), so the image
# carries the commit it was built from and the smoke test proves the running engine is this checkout.
#
# Knobs: FORCE_DEPLOY=1, SKIP_PREDEPLOY_DUMP=1, SKIP_OWUI_BACKUP=1, DEPLOY_PROFILES=a,b (exact profile list),
# SKIP_SMOKE=1, OWUI_BACKUP_KEEP (default 3), VERILATOR_MAKE_JOBS (default 1 here: -O3 g++ segfaults at -j>1 on the
# laptop; set it in .env to change).
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
# shellcheck source=scripts/deploy_lib.sh
. "$REPO/scripts/deploy_lib.sh"

DEPLOY_SINCE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
say() { printf '\033[1m▶ %s\033[0m\n' "$*"; }

say "in-flight assist turns"
FORCE_DEPLOY="${FORCE_DEPLOY:-}" bash "$REPO/scripts/assist_inflight_check.sh"

say "pre-deploy database dump"
bash "$REPO/scripts/predeploy_dump.sh"

say "active profiles"
dl_resolve
printf '  project %s; profiles: %s\n' "$DL_PROJECT" "${DL_PROFILES[*]:-(none)}"
P=("${DL_PROFILE_ARGS[@]}")

say "engine version"
dl_engine_version
printf '  commit %s; version %s\n' "${ENGINE_COMMIT:-unknown (not a checkout)}" "${ENGINE_VERSION:-unknown}"

if [[ -z "$(dl_env_value VERILATOR_MAKE_JOBS)" ]]; then
    export VERILATOR_MAKE_JOBS=1
fi

# images some service here BUILDS — never pulled (reranker/queue run scaffold-engine:local without a build of their own)
declare -A BUILT_IMAGES=()
for row in "${DL_ROWS[@]}"; do
    IFS=$'\t' read -r _name _cn img build _ctx _hc _url <<< "$row"
    [[ "$build" == 1 ]] && BUILT_IMAGES["$img"]=1
done

PULL=() ROOT_BUILDS=() CTX_BUILDS=()
for row in "${DL_ROWS[@]}"; do
    IFS=$'\t' read -r name _cn img build ctx _hc _url <<< "$row"
    if [[ "$build" == 0 ]]; then
        [[ -n "${BUILT_IMAGES[$img]:-}" ]] || PULL+=("$name")
        continue
    fi
    if [[ "$ctx" == "." ]]; then
        ROOT_BUILDS+=("$name")
        continue
    fi
    var="$(dl_ctxhash_var "$name")"
    want="$(python3 "$DL_HELPER" ctxhash "$REPO/$ctx")"
    export "$var=$want"
    have="$(docker image inspect --format '{{index .Config.Labels "scaffold.build-context-hash"}}' "$img" 2>/dev/null || true)"
    if [[ "$have" != "$want" ]]; then
        CTX_BUILDS+=("$name")
        printf '  %s: %s changed (image %s, tree %s) — rebuild\n' "$name" "$ctx" "${have:0:12}" "${want:0:12}"
    else
        printf '  %s: %s unchanged — keep image\n' "$name" "$ctx"
    fi
done

if [[ ${#PULL[@]} -gt 0 ]]; then
    say "pull pinned images (${#PULL[@]} services)"
    dl_compose "${P[@]}" pull --quiet "${PULL[@]}"
fi

# ── open-webui: its migrations are one-way, so a copy of the volume before a new image touches it ────────────────
OWUI_SVC="open-webui"
if dl_active "$OWUI_SVC"; then
    owui_cn="$(dl_field "$OWUI_SVC" 2)"
    owui_want="$(dl_field "$OWUI_SVC" 3)"
    read -r owui_status _h owui_have _s <<< "$(dl_cstate "$owui_cn")"
    owui_volume="${OWUI_VOLUME:-open-webui}"
    if [[ "$owui_have" != "$owui_want" ]] && docker volume inspect "$owui_volume" >/dev/null 2>&1; then
        if [[ -n "${SKIP_OWUI_BACKUP:-}" ]]; then
            echo "  ⚠ open-webui image changes and the volume backup is skipped (SKIP_OWUI_BACKUP set)"
        else
            say "open-webui image changes (${owui_have:0:60} → ${owui_want:0:60}): back up volume $owui_volume"
            dir="$REPO/.backups/owui"
            (umask 077; mkdir -p "$dir")
            chmod 700 "$REPO/.backups" "$dir"
            out="$dir/$(date -u +%Y%m%d_%H%M%SZ)_open-webui.tar.gz"
            tar_image="$owui_have"
            [[ "$tar_image" == "-" ]] && tar_image="$owui_want"
            # stopped first: a copy of a live SQLite file can be torn (it is recreated on the new image below anyway)
            [[ "$owui_status" == "running" ]] && docker stop "$owui_cn" >/dev/null
            if ! (umask 077; docker run --rm --network none -v "$owui_volume:/data:ro" --entrypoint tar "$tar_image" \
                    -czf - -C /data . > "$out.part"); then
                rm -f -- "$out.part"
                [[ "$owui_status" == "running" ]] && docker start "$owui_cn" >/dev/null
                echo "✗ open-webui volume backup FAILED — not upgrading it without a copy. SKIP_OWUI_BACKUP=1 to override." >&2
                exit 1
            fi
            mv -- "$out.part" "$out"
            echo "  ✓ open-webui volume: $out ($(du -h "$out" | cut -f1))"
            keep="${OWUI_BACKUP_KEEP:-3}"
            mapfile -t all < <(ls -1 "$dir"/*_open-webui.tar.gz 2>/dev/null | sort)
            if [[ ${#all[@]} -gt $keep ]]; then
                for old in "${all[@]:0:${#all[@]}-keep}"; do rm -f -- "$old"; done
            fi
        fi
    fi
fi

BUILD=("${ROOT_BUILDS[@]}" "${CTX_BUILDS[@]}")
if [[ ${#BUILD[@]} -gt 0 ]]; then
    say "build: ${BUILD[*]}"
    dl_compose "${P[@]}" build "${BUILD[@]}"
fi

# §17.1409 — the sandboxes first, so the orchestrator never points at a sandbox that is not there
FIRST=()
for s in scaffold-rehearsal scaffold-enginetest; do
    dl_active "$s" && FIRST+=("$s")
done
if [[ ${#FIRST[@]} -gt 0 ]]; then
    say "up: ${FIRST[*]}"
    dl_compose "${P[@]}" up -d --no-build "${FIRST[@]}"
fi
# §17.3164 — the engine on the home network: the shared state folder must exist BEFORE compose bind-mounts it (else
# Docker creates it root-owned and the name service cannot write there), and an older setup is named, with the one
# command that switches it (the deploy goes on either way: the engine keeps working on this computer).
if [[ ":$(dl_env_value COMPOSE_FILE):" == *":docker-compose.lan.yml:"* ]]; then
    lan_state="$(dl_env_value SCAFFOLD_LAN_STATE_DIR)"
    mkdir -p "${lan_state:-$HOME/.cache/scaffold-ops/lan}" 2>/dev/null || true
fi
if lan_msg="$(bash "$REPO/scripts/lan_setup.sh" needs-switch 2>/dev/null)"; then
    say "your network setup can be switched to the new way"
    printf '%s\n' "$lan_msg" | sed 's/^/  /'
fi
# §17.3164b — and until it is switched, the port stays where the older protection guards it (never every address)
lan_bind="$(bash "$REPO/scripts/lan_setup.sh" safe-bind 2>/dev/null)"
if [[ -n "$lan_bind" ]]; then
    export SCAFFOLD_LAN_BIND="$lan_bind"
    if [[ "$lan_bind" == 127.0.0.1 ]]; then
        say "the engine stays on this computer only until the switch above (the older protection guards no current address)"
    else
        say "the engine stays on $lan_bind until the switch above (where the older protection guards it)"
    fi
fi
# §17.3190 — Phoenix's sign-in: secrets into .env before the recreate, the engine's key after it (scripts/deploy_lib.sh)
if dl_active scaffold-phoenix; then
    say "Phoenix sign-in"
    dl_phoenix_auth_before
fi
# §17.3232 — the pipelines no longer hold the master key: blank a saved copy before they are (re)started
SCRUBBED=0
if dl_active pipelines; then
    say "Open WebUI pipelines: no master key in their saved valves"
    scrub_out="$(python3 "$REPO/scripts/pipelines_valves_scrub.py" --repo "$REPO")" || {
        echo "  ⚠ could not clear every valves file (see above); make doctor names it" >&2; }
    if [[ -n "$scrub_out" ]]; then
        printf '%s\n' "$scrub_out"
        SCRUBBED=1
    else
        echo "  none holds it"
    fi
fi
say "up: every service of profiles ${DL_PROFILES[*]:-(default)} (recreates what changed)"
dl_compose "${P[@]}" up -d --no-build
if [[ $SCRUBBED -eq 1 ]]; then
    say "Open WebUI pipelines: restart so the cleared valves are read again"
    dl_compose "${P[@]}" up -d --no-build --force-recreate pipelines
fi
if dl_active scaffold-phoenix; then
    dl_phoenix_auth_after "${P[@]}"
fi

if [[ -n "${SKIP_SMOKE:-}" ]]; then
    echo "  ⚠ post-deploy smoke skipped (SKIP_SMOKE set) — run scripts/deploy_smoke.sh --since $DEPLOY_SINCE"
    exit 0
fi
say "post-deploy smoke"
rc=0
bash "$REPO/scripts/deploy_smoke.sh" --since "$DEPLOY_SINCE" || rc=$?
exit "$rc"
