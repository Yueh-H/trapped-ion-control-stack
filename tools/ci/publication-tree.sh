#!/bin/sh
set -eu

python_bin=${PYTHON:-python3}
repo_root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd -P)
. "$repo_root/tools/ci/lock.sh"
transient_root=
cleanup_publication_tree() {
  if [ -n "$transient_root" ] && [ -d "$transient_root" ]; then
    rm -rf -- "$transient_root"
  fi
  ci_lock_release
}
trap cleanup_publication_tree EXIT
trap 'exit 130' HUP INT TERM
ci_lock_acquire "$repo_root"

git_root=$(git -C "$repo_root" rev-parse --show-toplevel 2>/dev/null || true)
git_root_real=
if [ -n "$git_root" ]; then
  git_root_real=$(CDPATH= cd -- "$git_root" 2>/dev/null && pwd -P || true)
fi
if [ "$git_root_real" = "$repo_root" ]; then
  "$python_bin" "$repo_root/tools/check_publication.py" --tree-only
  exit $?
fi

transient_root=$(mktemp -d "${TMPDIR:-/tmp}/tisl-publication-index.XXXXXX")
transient_root=$(CDPATH= cd -- "$transient_root" && pwd -P)
git init --bare "$transient_root/git-dir" >/dev/null

GIT_DIR="$transient_root/git-dir" \
GIT_WORK_TREE="$repo_root" \
  git add --all
GIT_DIR="$transient_root/git-dir" \
GIT_WORK_TREE="$repo_root" \
  "$python_bin" "$repo_root/tools/check_publication.py" --tree-only
