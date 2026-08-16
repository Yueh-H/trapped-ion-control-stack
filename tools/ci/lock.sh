#!/bin/sh

# Shared workspace lock for every local-CI entry point.  The top-level runner
# exports an ownership token; child gates accept only that exact live lock.
ci_lock_owned=false
ci_lock_dir=

ci_lock_acquire() {
  ci_lock_repo_root=$1
  ci_lock_dir="$ci_lock_repo_root/.tisl/local-ci.lock"
  mkdir -p "$ci_lock_repo_root/.tisl"

  ci_lock_token_live=false
  case "${TISL_LOCAL_CI_LOCK_PID:-}" in
    ''|*[!0-9]*) ;;
    *)
      if kill -0 "$TISL_LOCAL_CI_LOCK_PID" 2>/dev/null; then
        ci_lock_token_live=true
      fi
      ;;
  esac
  if [ "${TISL_LOCAL_CI_LOCK_DIR:-}" = "$ci_lock_dir" ] && \
     [ -n "${TISL_LOCAL_CI_LOCK_PID:-}" ] && \
     [ "$ci_lock_token_live" = true ] && \
     [ -f "$ci_lock_dir/pid" ] && \
     [ "$(sed -n '1p' "$ci_lock_dir/pid")" = "$TISL_LOCAL_CI_LOCK_PID" ]; then
    return 0
  fi

  if ! mkdir "$ci_lock_dir" 2>/dev/null; then
    ci_lock_existing_pid=$(sed -n '1p' "$ci_lock_dir/pid" 2>/dev/null || true)
    printf '%s\n' 'another local CI command is running (or its lock is stale)' >&2
    printf 'lock: %s\n' "$ci_lock_dir" >&2
    if [ -n "$ci_lock_existing_pid" ]; then
      printf 'recorded pid: %s\n' "$ci_lock_existing_pid" >&2
    fi
    exit 1
  fi

  ci_lock_owned=true
  TISL_LOCAL_CI_LOCK_DIR=$ci_lock_dir
  TISL_LOCAL_CI_LOCK_PID=$$
  export TISL_LOCAL_CI_LOCK_DIR TISL_LOCAL_CI_LOCK_PID
  if ! printf '%s\n' "$TISL_LOCAL_CI_LOCK_PID" > "$ci_lock_dir/pid"; then
    rmdir "$ci_lock_dir" 2>/dev/null || true
    ci_lock_owned=false
    exit 1
  fi
}

ci_lock_release() {
  if [ "$ci_lock_owned" != true ]; then
    return 0
  fi
  ci_lock_actual_pid=$(sed -n '1p' "$ci_lock_dir/pid" 2>/dev/null || true)
  if [ "$ci_lock_actual_pid" = "$TISL_LOCAL_CI_LOCK_PID" ]; then
    unlink "$ci_lock_dir/pid"
    rmdir "$ci_lock_dir"
    ci_lock_owned=false
  else
    printf 'refusing to remove a local CI lock owned by another process: %s\n' \
      "$ci_lock_dir" >&2
    return 1
  fi
}
