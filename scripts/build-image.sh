#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
rm -rf wheels
mkdir -p wheels
python3 -m pip wheel --no-deps -w wheels ../desktop-provision ../gpu-lease-apps
docker build -t gpu-lease:local .
