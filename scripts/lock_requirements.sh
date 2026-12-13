#!/usr/bin/env bash
# §17.2840 — compile the hash-locked dependency graphs the images and CI install (`make lock`).
#
# requirements*.txt pin the DIRECT deps only; every transitive dep used to float at build time (orjson arrived
# unpinned through pymilvus; the 2026-12-12 image held urllib3/msgpack versions no file named). The .lock files
# pin the whole graph with sha256 hashes, and every install is `pip install --require-hashes --no-deps -r <lock>`:
#   requirements.lock      requirements.txt + requirements-torch.txt  (the runtime image)
#   requirements-torch.lock torch alone, for the image's separately cached torch layer
#   requirements-dev.lock  requirements-dev.txt, constrained by requirements.lock  (the dev/CI image)
#   requirements-ci.lock   requirements-ci.txt, constrained by requirements-dev.lock  (the cloud smoke lanes)
# One graph: CI resolves the versions the image runs. Target: CPython 3.14 on x86_64 manylinux (the images and the
# GitHub runners); torch from the PyTorch CPU index. Re-run after editing any requirements*.txt (Dependabot's pip
# bumps included) — tests/test_requirements_lock_is_fresh_17_2840.py fails until the locks agree.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
UV=${UV:-uv}
command -v "$UV" >/dev/null || { echo "lock: uv not found (pip install uv, or set UV=)" >&2; exit 2; }
common=(--torch-backend cpu --python-version 3.14 --python-platform x86_64-manylinux_2_28
        --generate-hashes --custom-compile-command "make lock" --quiet)
"$UV" pip compile requirements.txt requirements-torch.txt "${common[@]}" -o requirements.lock
# torch alone (no deps), so the Dockerfile's torch layer is keyed on a file that changes only with torch (§17.1141)
"$UV" pip compile requirements-torch.txt --no-deps -c requirements.lock "${common[@]}" -o requirements-torch.lock
"$UV" pip compile requirements-dev.txt requirements-torch.txt -c requirements.lock "${common[@]}" -o requirements-dev.lock
"$UV" pip compile requirements-ci.txt -c requirements-dev.lock "${common[@]}" -o requirements-ci.lock
echo "lock: requirements{,-torch,-dev,-ci}.lock written"
