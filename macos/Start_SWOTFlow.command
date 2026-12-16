#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
python="$(pwd -P)/.venv/bin/python"
if [[ ! -x "$python" ]]; then
    echo "Run bash macos/Setup_SWOTFlow.command first." >&2
    exit 1
fi
unset PYTHONHOME PYTHONPATH GDAL_DATA GDAL_DRIVER_PATH PROJ_LIB PROJ_DATA
exec "$python" -E -m swotflow_lite "$@"
