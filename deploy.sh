#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/tools/maintenance/bm_deploy.py" --root "${BM_PROJECT_DIR:-$HERE}" "$@"
