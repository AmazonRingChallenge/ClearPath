#!/usr/bin/env bash
# Build the Lambda bundle into backend/dist (no Docker needed).
# Installs Linux x86_64 wheels for Python 3.12 so the bundle matches the Lambda runtime.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
dist="$root/backend/dist"
# Works in Git Bash on Windows (where only "python" exists) as well as macOS/Linux.
py="$(command -v python || command -v python3 || true)"
[ -n "$py" ] || { echo "Python not found. Activate the virtual environment first." >&2; exit 1; }
rm -rf "$dist"
mkdir -p "$dist"
# Only the exact files whose checksums are in requirements.txt (written by scripts/lock.sh).
"$py" -m pip install --quiet --no-deps --require-hashes \
  --target "$dist" \
  --platform manylinux2014_x86_64 \
  --platform manylinux_2_28_x86_64 \
  --implementation cp \
  --python-version 3.12 \
  --only-binary=:all: \
  -r "$root/backend/requirements.txt"
cp -R "$root/backend/clearpath" "$dist/clearpath"
rm -rf "$dist/bin"  # command line tools, which hold the path of the Python that built this
find "$dist" -name '__pycache__' -type d -prune -exec rm -rf {} +
echo "Built $dist"
