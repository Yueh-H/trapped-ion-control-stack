#!/usr/bin/env bash
set -euo pipefail

test -d /source
test -d /snapshot

snapshot_args=(
  --sort=name
  --format=posix
  --mtime=@946684800
  --owner=0
  --group=0
  --numeric-owner
  --pax-option=delete=atime,delete=ctime
  --exclude=./.git
  --exclude=./.tisl
  --exclude=./.venv
  --exclude=./.venv-ci-\*
  --exclude=./.ci-venvs
  --exclude=./.pytest_cache
  --exclude=./.mypy_cache
  --exclude=./.ruff_cache
  --exclude=./build
  --exclude=./dist
  --exclude=./htmlcov
  --exclude=./.coverage
  --exclude=./.coverage.\*
  --exclude=\*.egg-info
  --exclude=\*.pyc
  --exclude=\*/__pycache__
)

cd /source
tar "${snapshot_args[@]}" -cf /snapshot/source-a.tar .
tar "${snapshot_args[@]}" -cf /snapshot/source-b.tar .
cmp /snapshot/source-a.tar /snapshot/source-b.tar
if tar -tvf /snapshot/source-a.tar | awk '$1 ~ /^[lhbcps]/ { found=1 } END { exit !found }'; then
  printf '%s\n' 'source tree contains a link or special file; refusing an ambiguous snapshot' >&2
  exit 1
fi
mv /snapshot/source-a.tar /snapshot/source.tar
rm /snapshot/source-b.tar
sha256sum /snapshot/source.tar
