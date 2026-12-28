#!/usr/bin/env bash
# Write the exact versions and checksums of everything we use, after changing a requirements.in file
# or to take in updates (scripts/lock.sh --upgrade). Needs uv: https://docs.astral.sh/uv/
set -euo pipefail
cd "$(dirname "$0")/.."
lock() { uv pip compile --quiet --generate-hashes --python-version 3.12 --custom-compile-command scripts/lock.sh "$@"; }
(cd backend && lock --python-platform x86_64-manylinux_2_28 "$@" requirements.in -o requirements.txt)
(cd backend && lock --universal "$@" requirements-dev.in -o requirements-dev.txt)
(cd infra && lock --universal "$@" requirements.in -o requirements.txt)
