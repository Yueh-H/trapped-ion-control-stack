#!/usr/bin/env bash
set -euo pipefail

python_bin=${PYTHON:-python3}
repo_root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd -P)
cd "$repo_root"

. "$repo_root/tools/ci/lock.sh"
release_tmp=
temporary_git_pointer=false
cleanup_release_tmp() {
  if [ "$temporary_git_pointer" = true ]; then
    actual_pointer=$(sed -n '1p' "$repo_root/.git" 2>/dev/null || true)
    actual_git_dir=${actual_pointer#gitdir: }
    actual_git_dir_real=$(CDPATH= cd -- "$repo_root" && \
      CDPATH= cd -- "$actual_git_dir" 2>/dev/null && pwd -P || true)
    expected_git_dir_real=$(CDPATH= cd -- "$release_tmp/git-dir" 2>/dev/null && pwd -P || true)
    if [ -n "$expected_git_dir_real" ] && \
       [ "$actual_git_dir_real" = "$expected_git_dir_real" ]; then
      unlink "$repo_root/.git"
    else
      printf 'refusing to remove unexpected .git entry: %s\n' "$actual_pointer" >&2
    fi
  fi
  if [ -n "$release_tmp" ] && [ -d "$release_tmp" ]; then
    rm -rf -- "$release_tmp"
  fi
  ci_lock_release
}
trap cleanup_release_tmp EXIT
trap 'exit 130' HUP INT TERM
ci_lock_acquire "$repo_root"
release_tmp=$(mktemp -d "${TMPDIR:-/tmp}/tisl-release-ci.XXXXXX")
release_tmp=$(CDPATH= cd -- "$release_tmp" && pwd -P)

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
    --separate-git-dir="$release_tmp/git-dir" "$repo_root"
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

export SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-946684800}
snapshot_root="$release_tmp/tisl-public"
replay_root="$release_tmp/tisl-public-replay"
"$python_bin" tools/build_public_snapshot.py --output "$snapshot_root"
"$python_bin" tools/build_public_snapshot.py --output "$replay_root"
test "$(git -C "$snapshot_root" rev-list --count --all)" = 1
test "$(git -C "$replay_root" rev-list --count --all)" = 1
"$python_bin" "$snapshot_root/tools/check_publication.py"
"$python_bin" "$replay_root/tools/check_publication.py"
snapshot_commit=$(git -C "$snapshot_root" rev-parse HEAD)
replay_commit=$(git -C "$replay_root" rev-parse HEAD)
test "$snapshot_commit" = "$replay_commit"

git -C "$snapshot_root" archive \
  --format=tar --prefix=tisl-0.3.0/ "$snapshot_commit" \
  | gzip -n > "$release_tmp/tisl-0.3.0-source.tar.gz"
git -C "$replay_root" archive \
  --format=tar --prefix=tisl-0.3.0/ "$replay_commit" \
  | gzip -n > "$release_tmp/tisl-0.3.0-source-replay.tar.gz"
cmp "$release_tmp/tisl-0.3.0-source.tar.gz" \
  "$release_tmp/tisl-0.3.0-source-replay.tar.gz"
printf '%s\n' "$snapshot_commit" > "$release_tmp/tisl-0.3.0-public-commit.txt"

release_dist="$release_tmp/release-dist"
replay_dist="$release_tmp/release-dist-replay"
mkdir -p "$release_dist" "$replay_dist"
"$python_bin" -m pip wheel "$snapshot_root" --no-deps --wheel-dir "$release_dist"
"$python_bin" -m pip wheel "$snapshot_root/plugins/tisl-script-example" \
  --no-deps --wheel-dir "$release_dist"
"$python_bin" -m pip wheel "$snapshot_root/plugins/tisl-artiq-bridge" \
  --no-deps --wheel-dir "$release_dist"
"$python_bin" -m pip wheel "$replay_root" --no-deps --wheel-dir "$replay_dist"
"$python_bin" -m pip wheel "$replay_root/plugins/tisl-script-example" \
  --no-deps --wheel-dir "$replay_dist"
"$python_bin" -m pip wheel "$replay_root/plugins/tisl-artiq-bridge" \
  --no-deps --wheel-dir "$replay_dist"
test "$(find "$release_dist" -name '*-0.3.0-*.whl' | wc -l | tr -d ' ')" = 3
test "$(find "$replay_dist" -name '*-0.3.0-*.whl' | wc -l | tr -d ' ')" = 3
for wheel in "$release_dist"/*.whl; do
  cmp "$wheel" "$replay_dist/$(basename "$wheel")"
done

release_venv="$release_tmp/release-venv"
"$python_bin" -m venv "$release_venv"
"$release_venv/bin/python" -m pip install \
  --no-index --no-deps --find-links "$release_dist" \
  tisl==0.3.0 tisl-script-example==0.3.0 tisl-artiq-bridge==0.3.0
"$release_venv/bin/python" -m pip check
"$release_venv/bin/python" - <<'PY'
import importlib.metadata
import json
import threading
import urllib.request

import tisl
from tisl.registry import all_descriptors, plugin_catalog
from tisl.service import API_PREFIX, RunManager, make_server

assert tisl.__version__ == "0.3.0"
for distribution in ("tisl", "tisl-script-example", "tisl-artiq-bridge"):
    assert importlib.metadata.version(distribution) == "0.3.0"
descriptors = all_descriptors(refresh=True)
assert {"trusted_script_demo", "artiq_bridge"} <= descriptors.keys()
catalog = {item["plugin_id"]: item for item in plugin_catalog()["plugins"]}
assert len(catalog["trusted_script_demo"]["identity_sha256"]) == 64
assert len(catalog["artiq_bridge"]["identity_sha256"]) == 64
manager = RunManager(source_commit="release-candidate")
server = make_server(manager, host="127.0.0.1", port=0)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    url = f"http://127.0.0.1:{server.server_address[1]}{API_PREFIX}/health"
    with urllib.request.urlopen(url, timeout=5) as response:
        assert response.status == 200
        assert json.load(response)["status"] == "ok"
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
assert not thread.is_alive()
PY
"$release_venv/bin/tisl" devices >/dev/null

if command -v sha256sum >/dev/null 2>&1; then
  (
    cd "$release_tmp"
    sha256sum \
      tisl-0.3.0-source.tar.gz \
      tisl-0.3.0-public-commit.txt \
      release-dist/*.whl \
      > tisl-0.3.0-SHA256SUMS
  )
else
  (
    cd "$release_tmp"
    shasum -a 256 \
      tisl-0.3.0-source.tar.gz \
      tisl-0.3.0-public-commit.txt \
      release-dist/*.whl \
      > tisl-0.3.0-SHA256SUMS
  )
fi

printf 'publication readiness passed: %s\n' "$snapshot_commit"
