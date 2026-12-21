#!/bin/bash
# Native Apple Silicon bootstrap. Does not change the shell profile or system Python.
set -euo pipefail
cd "$(dirname "$0")/.."
root="$(pwd -P)"
if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
    echo "Use a native Apple Silicon Terminal window on macOS." >&2
    exit 1
fi
if [[ "$root" == *:* ]]; then
    echo "Choose an installation folder without a colon in its path." >&2
    exit 1
fi
unset PYTHONHOME PYTHONPATH GDAL_DATA GDAL_DRIVER_PATH PROJ_LIB PROJ_DATA
export MAMBA_ROOT_PREFIX="$HOME/Library/Caches/SWOTFlow/mamba"
mkdir -p "$MAMBA_ROOT_PREFIX"
version=2.10.0-0
sha=c547639f5caf742236641c362746abb4a3505774753ecd08fe341643670c4c01
package_sha=acef4eaab19ec2174ad5a449e5aad981ca326270db819502ff096a92fc31caa6
mamba="$MAMBA_ROOT_PREFIX/micromamba-$version"
checksum() {
    /usr/bin/shasum -a 256 "$1" | /usr/bin/awk '{ print $1 }'
}
if [[ ! -f "$mamba" || "$(checksum "$mamba")" != "$sha" ]]; then
    echo "Downloading the Apple Silicon package installer…"
    download="$(mktemp "$MAMBA_ROOT_PREFIX/installer.XXXXXXXX")"
    trap 'rm -f "$download" "$download.tar.bz2"' EXIT
    /usr/bin/curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 \
        "https://conda.anaconda.org/conda-forge/osx-arm64/micromamba-$version.tar.bz2" \
        -o "$download.tar.bz2"
    if [[ "$(checksum "$download.tar.bz2")" != "$package_sha" ]]; then
        echo "Package archive checksum mismatch. Setup stopped." >&2
        exit 1
    fi
    /usr/bin/tar -xOjf "$download.tar.bz2" bin/micromamba > "$download"
    if [[ "$(checksum "$download")" != "$sha" ]]; then
        echo "Package installer checksum mismatch. Setup stopped." >&2
        exit 1
    fi
    chmod 700 "$download"
    mv -f "$download" "$mamba"
fi

make_env() {
    local prefix="$1"
    shift
    if [[ -e "$prefix" ]]; then
        if [[ ! -f "$prefix/conda-meta/history" || ! -x "$prefix/bin/python" ]]; then
            echo "Setup found an unexpected environment at $prefix. Use a fresh app folder." >&2
            exit 1
        fi
        return
    fi
    "$mamba" --no-rc create -q -y -p "$prefix" -c conda-forge "$@"
}
echo "Setting up the desktop environment…"
make_env "$root/.conda/desktop" python=3.12 tk=8.6 pip
if [[ ! -e "$root/.venv" ]]; then
    "$root/.conda/desktop/bin/python" -E -m venv "$root/.venv"
fi
python="$root/.venv/bin/python"
if [[ ! -f "$root/.venv/pyvenv.cfg" || ! -x "$python" ]]; then
    echo "Setup found an unexpected .venv. Use a fresh app folder." >&2
    exit 1
fi
"$python" -E -m pip install --disable-pip-version-check -q -r requirements.txt -r macos/requirements.txt
"$python" -E -m pip check
echo "Setting up the separate GDAL environment…"
make_env "$root/.conda/swot_gdal" python=3.11 gdal=3.13 libgdal-netcdf=3.13 numpy pyyaml tqdm requests
"$python" -E - <<'PY'
import platform
import tkinter
from cryptography.fernet import Fernet
from keyring.backends.macOS import Keyring
from swotflow.core.gdal import DEFAULT_GDAL_PYTHON, check_gdal_runtime
from swotflow.earthengine.uploader import in_isolated_python_environment
from swotflow_lite.app import LiteApp

if not in_isolated_python_environment():
    raise SystemExit("The desktop Python environment is not isolated.")
print("Desktop:", platform.machine(), "Tk", tkinter.TkVersion)
result = check_gdal_runtime(DEFAULT_GDAL_PYTHON.resolve())
print(result.stdout)
if not result.ok:
    raise SystemExit(result.stderr or "GDAL check failed.")
PY
bash macos/Start_SWOTFlow.command --version
echo "Ready. Launch with bash macos/Start_SWOTFlow.command"
