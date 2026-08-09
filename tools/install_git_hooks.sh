#!/bin/sh
set -eu

repo_root=$(git rev-parse --show-toplevel)
git -C "$repo_root" config --local core.hooksPath tools/git-hooks
printf '%s\n' "TISL publication pre-commit hook enabled (index scan)."
