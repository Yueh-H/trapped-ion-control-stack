#!/usr/bin/env bash
set -euo pipefail

python_bin=${PYTHON:-python3}
repo_root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd -P)
cd "$repo_root"
python_minor=$(
  "$python_bin" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")'
)
export QT_QPA_PLATFORM=${QT_QPA_PLATFORM:-offscreen}

. "$repo_root/tools/ci/lock.sh"
temporary_git_pointer=false
ci_tmp=
cleanup_ci_tmp() {
  if [ "$temporary_git_pointer" = true ]; then
    actual_pointer=$(sed -n '1p' "$repo_root/.git" 2>/dev/null || true)
    actual_git_dir=${actual_pointer#gitdir: }
    actual_git_dir_real=$(CDPATH= cd -- "$repo_root" && \
      CDPATH= cd -- "$actual_git_dir" 2>/dev/null && pwd -P || true)
    expected_git_dir_real=$(CDPATH= cd -- "$ci_tmp/git-dir" 2>/dev/null && pwd -P || true)
    if [ -n "$expected_git_dir_real" ] && \
       [ "$actual_git_dir_real" = "$expected_git_dir_real" ]; then
      unlink "$repo_root/.git"
    else
      printf 'refusing to remove unexpected .git entry: %s\n' "$actual_pointer" >&2
    fi
  fi
  if [ -n "$ci_tmp" ] && [ -d "$ci_tmp" ]; then
    # ci_tmp is always an exact directory created by this process with mktemp;
    # callers cannot redirect cleanup to an existing path.
    rm -rf -- "$ci_tmp"
  fi
  ci_lock_release
}
trap cleanup_ci_tmp EXIT
trap 'exit 130' HUP INT TERM
ci_lock_acquire "$repo_root"
ci_tmp=$(mktemp -d "${TMPDIR:-/tmp}/tisl-ci.XXXXXX")
ci_tmp=$(CDPATH= cd -- "$ci_tmp" && pwd -P)
export COVERAGE_FILE="$ci_tmp/.coverage"

# The desktop workspace may be a GitHub-exported tree without .git metadata.
# A temporary one-commit index gives Git-aware tests honest, internally
# consistent provenance without pretending to be the remote commit or changing
# the workspace itself.
git_root=$(git rev-parse --show-toplevel 2>/dev/null || true)
git_root_real=
if [ -n "$git_root" ]; then
  git_root_real=$(CDPATH= cd -- "$git_root" 2>/dev/null && pwd -P || true)
fi
if [ "$git_root_real" != "$repo_root" ]; then
  if [ -e "$repo_root/.git" ]; then
    printf '%s\n' 'refusing to replace an existing non-working .git entry' >&2
    exit 1
  fi
  git init --quiet --initial-branch=local-ci \
    --separate-git-dir="$ci_tmp/git-dir" "$repo_root"
  temporary_git_pointer=true
  if [ "${TISL_CI_FORCE_ADD_ALL:-false}" = true ]; then
    git -C "$repo_root" add --force --all
  else
    git -C "$repo_root" add --all
  fi
  git -C "$repo_root" -c user.name="TISL Local CI" \
    -c user.email="local-ci@example.invalid" \
    commit --no-gpg-sign -m "Local CI snapshot" >/dev/null
fi

if rg -n -g '*.py' '^\s*(from|import)\s+(artiq|dax)(\.|\s|$)' src tests demos plugins; then
  printf '%s\n' 'clean-room stack must not import ARTIQ or DAX' >&2
  exit 1
fi

wheel_dir="$ci_tmp/dist"
wheel_venv="$ci_tmp/wheel-venv"
mkdir -p "$wheel_dir"
"$python_bin" -m pip wheel . --no-deps --wheel-dir "$wheel_dir"
WHEEL_DIR="$wheel_dir" "$python_bin" - <<'PY'
import glob
import json
import os
import zipfile

wheel, = glob.glob(os.path.join(os.environ["WHEEL_DIR"], "tisl-*.whl"))
with zipfile.ZipFile(wheel) as archive:
    names = set(archive.namelist())
    catalog_name = "tisl/circuit_catalog/catalog.json"
    assert catalog_name in names, "wheel is missing the circuit catalog manifest"
    catalog = json.loads(archive.read(catalog_name))
catalog_entries = catalog.get("entries")
assert isinstance(catalog_entries, list), "circuit catalog entries must be a list"
assert len(catalog_entries) == 28, "wheel circuit catalog must contain exactly 28 entries"
catalog_resources = {
    f"tisl/circuit_catalog/{entry['resource']}" for entry in catalog_entries
}
assert len(catalog_resources) == 28, "circuit catalog resources must be unique"
packaged_catalog_resources = {
    name
    for name in names
    if name.startswith("tisl/circuit_catalog/qasm/") and name.endswith(".qasm")
}
assert packaged_catalog_resources == catalog_resources, (
    "wheel circuit catalog resources differ from catalog.json: "
    f"missing={sorted(catalog_resources - packaged_catalog_resources)}, "
    f"undeclared={sorted(packaged_catalog_resources - catalog_resources)}"
)
required = {
    "tisl/atomic_io.py",
    "tisl/gui/api_client.py",
    "tisl/gui/defaults.py",
    "tisl/gui/scan_layout.py",
    "tisl/gui/scan_run.py",
    "tisl/gui/scan_sections.py",
    "tisl/gui/scan_sequence.py",
    "tisl/gui/main_window.py",
    "tisl/gui/window_start_actions.py",
    "tisl/gui/scan_tab.py",
    "tisl/gui/scan_workspace.py",
    "tisl/gui/fullstack_automation.py",
    "tisl/gui/fullstack_circuit.py",
    "tisl/gui/fullstack_control.py",
    "tisl/gui/fullstack_hardware.py",
    "tisl/gui/fullstack_layout.py",
    "tisl/gui/fullstack_sections.py",
    "tisl/gui/fullstack_tab.py",
    "tisl/gui/fullstack_workspace.py",
    "tisl/circuit_catalog/__init__.py",
    "tisl/circuit_catalog/catalog.json",
    "tisl/adapters/software_sim.py",
    "tisl/contracts/hardware.py",
    "tisl/core/hardware.py",
    "tisl/observability/core.py",
    "tisl/service/hardware.py",
    "tisl/service/api_schemas.py",
    "tisl/service/app.py",
    "tisl/service/http_catalog_routes.py",
    "tisl/service/http_compute_routes.py",
    "tisl/service/http_run_routes.py",
    "tisl/service/http_runtime.py",
    "tisl/service/http_streaming_routes.py",
    "tisl/service/http_workspace_routes.py",
    "tisl/service/http_bootstrap.py",
    "tisl/service/persistence.py",
    "tisl/service/control_store_backend.py",
    "tisl/service/control_store_capacity.py",
    "tisl/service/control_store_records.py",
    "tisl/service/control_store_run_journal.py",
    "tisl/service/control_store_validation.py",
    "tisl/service/control_store_recovery.py",
    "tisl/service/run_admission.py",
    "tisl/service/run_execution.py",
    "tisl/service/runs.py",
    "tisl/service/control_store_ops.py",
    "tisl/service/security.py",
    "tisl/device_db/magic-reference.json",
    "tisl/automation_profiles/segmented-awg-reference.json",
}
missing = required - names
forbidden = sorted(name for name in names if name.startswith("tisl/service/ui/"))
assert not missing, f"wheel is missing desktop modules: {sorted(missing)}"
assert not forbidden, f"wheel still contains retired browser assets: {forbidden}"
PY
"$python_bin" -m venv "$wheel_venv"
"$wheel_venv/bin/python" -m pip install --no-index --find-links "$wheel_dir" tisl
"$wheel_venv/bin/python" -m pip check
"$wheel_venv/bin/python" - <<'PY'
from tisl.adapters.software_sim import SoftwareSimulationAdapter
from tisl.circuit_catalog import EXPECTED_CATALOG_SIZE, load_catalog
from tisl.contracts.hardware import HardwareReadiness, HardwareSafetyDocuments
from tisl.contracts.circuit import parse_qasm
from tisl.core.hardware import HardwareAdmission
from tisl.service import HardwareControlPlane, SqliteControlStore
from tisl.service.control_store_ops import verify_control_store

assert SoftwareSimulationAdapter
assert HardwareReadiness
assert HardwareSafetyDocuments
assert HardwareAdmission
assert HardwareControlPlane
assert SqliteControlStore
assert verify_control_store
catalog = load_catalog()
assert len(catalog) == EXPECTED_CATALOG_SIZE == 28
for entry in catalog:
    program = parse_qasm(entry.qasm).lower()
    assert program.n_qubits == entry.n_qubits
    assert program.measured_qubits == entry.measured_qubits
PY
"$wheel_venv/bin/tisl" devices >/dev/null

plugin_dist="$ci_tmp/plugin-dist"
mkdir -p "$plugin_dist"
"$python_bin" -m pip wheel plugins/tisl-script-example --no-deps --wheel-dir "$plugin_dist"
"$python_bin" -m pip wheel plugins/tisl-artiq-bridge --no-deps --wheel-dir "$plugin_dist"
"$wheel_venv/bin/python" -m pip install --no-index --no-deps --find-links "$plugin_dist" \
  tisl-script-example tisl-artiq-bridge
"$wheel_venv/bin/python" -m pip check
"$wheel_venv/bin/python" - <<'PY'
from tisl.registry import all_descriptors, plugin_catalog

descriptors = all_descriptors(refresh=True)
assert "trusted_script_demo" in descriptors
assert "artiq_bridge" in descriptors
by_id = {item["plugin_id"]: item for item in plugin_catalog()["plugins"]}
assert by_id["trusted_script_demo"]["config_schema"]["parameters"][0]["name"] == "contrast"
assert len(by_id["artiq_bridge"]["identity_sha256"]) == 64
PY

pytest_out="$ci_tmp/pytest.out"
if [ "$python_minor" = 3.14 ]; then
  "$python_bin" -m pytest -ra -q --cov=tisl --cov-branch --cov-report=term 2>&1 | tee "$pytest_out"
else
  "$python_bin" -m pytest -ra -q 2>&1 | tee "$pytest_out"
fi
if grep -qE '^SKIPPED' "$pytest_out"; then
  grep -E '^SKIPPED' "$pytest_out" >&2
  exit 1
fi

if [ "$python_minor" = 3.14 ]; then
  "$python_bin" -m ruff check src tests tools plugins demos benchmarks
  "$python_bin" -m mypy
  PYTHON="$python_bin" tools/ci/publication-tree.sh
fi

"$python_bin" tools/render_ssot.py --check
"$python_bin" tools/render_profiles.py --check
"$python_bin" - <<'PY'
import json
import threading
import urllib.request

from tisl.service import API_PREFIX, RunManager, make_server

manager = RunManager(source_commit="local-ci")
httpd = make_server(manager, host="127.0.0.1", port=0)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{httpd.server_address[1]}"
for path in ("", "/health", "/lanes", "/plugins", "/profiles"):
    with urllib.request.urlopen(base + API_PREFIX + path, timeout=5) as response:
        assert response.status == 200, path
body = json.dumps({
    "qasm": "qubit[1] q;\nx q[0];\nmeasure q[0];\n",
    "profile": "raman-reference",
}).encode()
request = urllib.request.Request(
    base + API_PREFIX + "/programs/compile",
    data=body,
    headers={"Content-Type": "application/json"},
)
with urllib.request.urlopen(request, timeout=5) as response:
    assert json.load(response)["pulses"] > 0
httpd.shutdown()
PY

for demo in demos/d*/run.py; do
  "$python_bin" "$demo"
done
"$python_bin" -m tisl.cli devices
"$python_bin" -m tisl.cli faultlab
evidence_dir="$ci_tmp/evidence"
"$python_bin" -m tisl.cli run --seed 20260806 --out "$evidence_dir"
set -- "$evidence_dir"/*[0-9a-f].json
if [ "$#" -ne 1 ] || [ ! -f "$1" ]; then
  printf 'expected exactly one replayable evidence record; found %s\n' "$#" >&2
  exit 1
fi
evidence_file=$1
"$python_bin" -m tisl.cli replay "$evidence_file"
"$python_bin" -m tisl.cli trace "$evidence_file"
ops_tmp="$ci_tmp/control-store"
mkdir -p "$ops_tmp"
"$python_bin" - "$ops_tmp/control.sqlite3" <<'PY'
import sys
from tisl.service import SqliteControlStore

SqliteControlStore(sys.argv[1])
PY
"$python_bin" -m tisl.cli control-store verify --store "$ops_tmp/control.sqlite3" --full
"$python_bin" -m tisl.cli control-store backup \
  --store "$ops_tmp/control.sqlite3" --output "$ops_tmp/backup"
"$python_bin" -m tisl.cli control-store verify --store "$ops_tmp/backup" --full
