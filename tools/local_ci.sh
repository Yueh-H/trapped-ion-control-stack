#!/bin/sh
set -eu

repo_root=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
cd "$repo_root"

if [ -n "${UV:-}" ]; then
  uv_bin=$UV
elif command -v uv >/dev/null 2>&1; then
  uv_bin=$(command -v uv)
elif [ -x "$HOME/Library/Python/3.9/bin/uv" ]; then
  uv_bin=$HOME/Library/Python/3.9/bin/uv
elif [ -x "$HOME/.local/bin/uv" ]; then
  uv_bin=$HOME/.local/bin/uv
else
  uv_bin=uv
fi
if [ ! -x "$uv_bin" ]; then
  printf '%s\n' 'uv was not found; install uv or set UV=/path/to/uv' >&2
  exit 1
fi
ci_venv_root=${TISL_CI_VENV_ROOT:-.}

. "$repo_root/tools/ci/lock.sh"
cleanup_lock() {
  ci_lock_release
}
trap cleanup_lock EXIT
trap 'exit 130' HUP INT TERM
ci_lock_acquire "$repo_root"

usage() {
  printf '%s\n' \
    'usage: tools/local_ci.sh setup' \
    '       tools/local_ci.sh test [3.11|3.12|3.13|3.14|all]' \
    '       tools/local_ci.sh macos-smoke [3.11|3.14|all]' \
    '       tools/local_ci.sh release' \
    '       tools/local_ci.sh pages' \
    '       tools/local_ci.sh linux [3.11|3.12|3.13|3.14|release|pages|all]' \
    '       tools/local_ci.sh all'
}

require_test_version() {
  case "$1" in
    3.11|3.12|3.13|3.14) ;;
    *) printf 'unsupported CI Python: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
}

require_smoke_version() {
  case "$1" in
    3.11|3.14) ;;
    *) printf 'unsupported macOS smoke Python: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
}

setup_one() {
  version=$1
  env_dir="$ci_venv_root/.venv-ci-$version"
  mkdir -p "$ci_venv_root"
  "$uv_bin" venv --clear --seed --python "$version" "$env_dir"
  "$uv_bin" pip install --python "$env_dir/bin/python" -e '.[dev,gui]'
}

ensure_one() {
  version=$1
  env_dir="$ci_venv_root/.venv-ci-$version"
  if [ ! -x "$env_dir/bin/python" ]; then
    setup_one "$version"
  else
    # Hosted CI installs from pyproject.toml on every run.  Re-sync an existing
    # cache too, so a dependency change cannot leave local CI falsely green.
    "$uv_bin" pip install --python "$env_dir/bin/python" -e '.[dev,gui]'
  fi
}

setup_release() {
  env_dir="$ci_venv_root/.venv-ci-release-3.14"
  mkdir -p "$ci_venv_root"
  "$uv_bin" venv --clear --seed --python 3.14 "$env_dir"
  "$uv_bin" pip install --python "$env_dir/bin/python" -e '.[dev]'
}

run_test() {
  version=$1
  require_test_version "$version"
  env_dir="$ci_venv_root/.venv-ci-$version"
  ensure_one "$version"
  PYTHON="$env_dir/bin/python" tools/ci/test.sh
}

run_smoke() {
  version=$1
  require_smoke_version "$version"
  env_dir="$ci_venv_root/.venv-ci-$version"
  ensure_one "$version"
  PYTHON="$env_dir/bin/python" tools/ci/macos-smoke.sh
}

command=${1:-}
case "$command" in
  setup)
    for version in 3.11 3.12 3.13 3.14; do setup_one "$version"; done
    ;;
  test)
    version=${2:-all}
    if [ "$version" = all ]; then
      for item in 3.11 3.12 3.13 3.14; do run_test "$item"; done
    else
      run_test "$version"
    fi
    ;;
  macos-smoke)
    version=${2:-all}
    if [ "$version" = all ]; then
      for item in 3.11 3.14; do run_smoke "$item"; done
    else
      run_smoke "$version"
    fi
    ;;
  release)
    setup_release
    PYTHON="$ci_venv_root/.venv-ci-release-3.14/bin/python" \
      tools/ci/publication-readiness.sh
    ;;
  pages)
    ensure_one 3.14
    "$ci_venv_root/.venv-ci-3.14/bin/python" tools/verify_portfolio_site.py
    ;;
  linux)
    tools/ci/linux-amd64.sh "${2:-all}"
    ;;
  all)
    for item in 3.11 3.12 3.13 3.14; do run_test "$item"; done
    for item in 3.11 3.14; do run_smoke "$item"; done
    setup_release
    PYTHON="$ci_venv_root/.venv-ci-release-3.14/bin/python" \
      tools/ci/publication-readiness.sh
    "$ci_venv_root/.venv-ci-3.14/bin/python" tools/verify_portfolio_site.py
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac
