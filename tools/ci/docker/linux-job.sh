#!/usr/bin/env bash
set -euo pipefail

mode=${1:-}
version=${2:-}
venv_root=${TISL_CI_VENV_ROOT:-.}

print_platform() {
  printf '%s\n' '=== container platform ==='
  cat /etc/os-release
  uname -a
  dpkg --print-architecture
  uv --version
  for python in python3.11 python3.12 python3.13 python3.14; do
    "$python" -VV
  done
}

assert_platform() {
  [[ "$(. /etc/os-release; printf '%s' "$VERSION_ID")" == 24.04 ]]
  [[ "$(dpkg --print-architecture)" == amd64 ]]
  [[ "$(uname -m)" == x86_64 ]]
  python3.11 -c 'import platform, sys; assert platform.machine() == "x86_64"; assert sys.version_info[:3] == (3, 11, 15)'
  python3.12 -c 'import platform, sys; assert platform.machine() == "x86_64"; assert sys.version_info[:3] == (3, 12, 13)'
  python3.13 -c 'import platform, sys; assert platform.machine() == "x86_64"; assert sys.version_info[:3] == (3, 13, 15)'
  python3.14 -c 'import platform, sys; assert platform.machine() == "x86_64"; assert sys.version_info[:3] == (3, 14, 7)'
}

if [[ "$mode" == metadata ]]; then
  assert_platform
  print_platform
  printf '%s\n' '=== installed Debian packages ==='
  dpkg-query -W -f='${binary:Package}\t${Version}\n' | sort
  exit 0
fi

[[ -f /input/source.tar ]]
assert_platform

if tar -tvf /input/source.tar | awk '$1 ~ /^[lhbcps]/ { found=1 } END { exit !found }'; then
  printf '%s\n' 'source snapshot contains a link or special file' >&2
  exit 1
fi
if tar -tf /input/source.tar \
  | awk '$0 ~ /^\// || $0 ~ /(^|\/)\.\.($|\/)/ { found=1 } END { exit !found }'; then
  printf '%s\n' 'source snapshot contains an unsafe path' >&2
  exit 1
fi

install -d -m 0755 /work/repo
[[ -z "$(find /work/repo -mindepth 1 -print -quit)" ]]
tar -xf /input/source.tar -C /work/repo
cd /work/repo
print_platform

case "$mode" in
  test)
    case "$version" in
      3.11|3.12|3.13|3.14) ;;
      *) printf 'unsupported Linux CI Python: %s\n' "$version" >&2; exit 2 ;;
    esac
    tools/local_ci.sh test "$version"
    python_path="$venv_root/.venv-ci-$version/bin/python"
    ;;
  release)
    tools/local_ci.sh release
    python_path="$venv_root/.venv-ci-release-3.14/bin/python"
    ;;
  pages)
    tools/local_ci.sh pages
    python_path="$venv_root/.venv-ci-3.14/bin/python"
    ;;
  *)
    printf 'usage: tisl-linux-ci-job test VERSION | release | pages | metadata\n' >&2
    exit 2
    ;;
esac

printf '%s\n' '=== resolved Python environment ==='
"$python_path" -VV
"$python_path" -m pip freeze --all | sort
