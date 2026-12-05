#!/usr/bin/env bash
# Pack the workload libraries that the gpu-lease image bakes in.
#
# The Dockerfile installs desktop-provision and desktop-app-recipes from
# ./wheels/, so those wheels must exist before `docker compose build`.
# Run this after any change to gpu-lease, desktop-provision, or
# desktop-app-recipes; the stack's deploy.sh calls it for you.
set -euo pipefail
cd "$(dirname "$0")/.."
rm -rf wheels
mkdir -p wheels
python3 -m pip wheel --no-deps -w wheels ../desktop-provision ../desktop-app-recipes
