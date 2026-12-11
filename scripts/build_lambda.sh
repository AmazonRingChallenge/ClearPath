#!/usr/bin/env bash
# Build the Lambda bundle into backend/dist (no Docker needed).
# Installs Linux x86_64 wheels for Python 3.12 so the bundle matches the Lambda runtime.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
dist="$root/backend/dist"
rm -rf "$dist"
mkdir -p "$dist"
python3 -m pip install --quiet \
  --target "$dist" \
  --platform manylinux2014_x86_64 \
  --implementation cp \
  --python-version 3.12 \
  --only-binary=:all: \
  -r "$root/backend/requirements.txt"
cp -R "$root/backend/clearpath" "$dist/clearpath"
find "$dist" -name '__pycache__' -type d -prune -exec rm -rf {} +
echo "Built $dist"
