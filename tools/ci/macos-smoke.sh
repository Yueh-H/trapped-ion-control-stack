#!/bin/sh
set -eu

python_bin=${PYTHON:-python3}
repo_root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd -P)
cd "$repo_root"
. "$repo_root/tools/ci/lock.sh"
trap ci_lock_release EXIT
trap 'exit 130' HUP INT TERM
ci_lock_acquire "$repo_root"
export QT_QPA_PLATFORM=${QT_QPA_PLATFORM:-offscreen}

"$python_bin" -m pytest -q \
  tests/unit/test_atomic_persistence.py \
  tests/unit/test_control_persistence.py \
  tests/unit/test_run_manager_persistence.py \
  tests/unit/test_run_ids.py \
  tests/unit/test_software_sim_adapter.py \
  tests/contracts/test_api_schema_catalog.py \
  tests/contracts/test_pipeline_e2e.py \
  tests/contracts/test_plugin_conformance.py \
  tests/integration/test_external_plugin_examples.py \
  tests/integration/test_pyqt_frontend.py
