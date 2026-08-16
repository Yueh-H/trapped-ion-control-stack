#!/usr/bin/env bash
set -Eeuo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
TISL_HOST_VALUE="${TISL_HOST:-127.0.0.1}"
TISL_PORT_VALUE="${TISL_PORT:-8420}"
TISL_API_VALUE="${TISL_API_URL:-http://${TISL_HOST_VALUE}:${TISL_PORT_VALUE}}"

cd "${PROJECT_DIR}"

VENV_DIR="${PROJECT_DIR}/.venv"
PYTHON_BIN="${VENV_DIR}/bin/python"

if [[ ! -x "${PYTHON_BIN}" ]]; then
    BOOTSTRAP_CANDIDATES=()
    if [[ -n "${TISL_BOOTSTRAP_PYTHON:-}" ]]; then
        BOOTSTRAP_CANDIDATES+=("${TISL_BOOTSTRAP_PYTHON}")
    fi
    if command -v python3 >/dev/null 2>&1; then
        BOOTSTRAP_CANDIDATES+=("$(command -v python3)")
    fi
    if command -v python >/dev/null 2>&1; then
        BOOTSTRAP_CANDIDATES+=("$(command -v python)")
    fi
    if [[ -x /opt/miniconda3/bin/python ]]; then
        BOOTSTRAP_CANDIDATES+=(/opt/miniconda3/bin/python)
    fi
    BOOTSTRAP_PYTHON=""
    for CANDIDATE in "${BOOTSTRAP_CANDIDATES[@]}"; do
        if "${CANDIDATE}" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' \
            >/dev/null 2>&1; then
            BOOTSTRAP_PYTHON="${CANDIDATE}"
            break
        fi
    done
    if [[ -z "${BOOTSTRAP_PYTHON}" ]]; then
        echo "Python 3.11 or newer was not found; cannot create ${VENV_DIR}." >&2
        exit 2
    fi
    echo "Creating ${PROJECT_DIR}/.venv and installing the PyQt desktop dependency…"
    "${BOOTSTRAP_PYTHON}" -m venv "${VENV_DIR}"
fi

if ! "${PYTHON_BIN}" -c 'import PyQt6' >/dev/null 2>&1; then
    echo "Installing this project and PyQt6 into ${VENV_DIR}…"
    "${PYTHON_BIN}" -m pip install -e '.[gui]'
fi

echo "Using project virtual environment: ${VENV_DIR}"
export PYTHONPATH="${PROJECT_DIR}/src${PYTHONPATH:+:${PYTHONPATH}}"

if [[ -n "${TISL_API_URL:-}" ]]; then
    echo "Using the explicitly configured TISL API at ${TISL_API_VALUE}"
    exec "${PYTHON_BIN}" -m tisl.cli gui --api-url "${TISL_API_VALUE}"
fi

if "${PYTHON_BIN}" - "${TISL_API_VALUE}" <<'PY'
import json
import sys
import urllib.request

try:
    with urllib.request.urlopen(
        sys.argv[1].rstrip("/") + "/api/v1/health", timeout=0.75,
    ) as response:
        payload = json.load(response)
except Exception:
    raise SystemExit(1)
raise SystemExit(0 if payload.get("status") == "ok" else 1)
PY
then
    echo "Using the existing TISL API at ${TISL_API_VALUE}"
    exec "${PYTHON_BIN}" -m tisl.cli gui --api-url "${TISL_API_VALUE}"
fi

echo "Starting the TISL API and PyQt desktop at ${TISL_HOST_VALUE}:${TISL_PORT_VALUE}"
exec "${PYTHON_BIN}" -m tisl.cli gui \
    --start-server --host "${TISL_HOST_VALUE}" --port "${TISL_PORT_VALUE}"
