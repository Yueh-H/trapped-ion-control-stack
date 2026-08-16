#!/usr/bin/env bash
set -euo pipefail

repo_root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd -P)
cd "$repo_root"
. "$repo_root/tools/ci/lock.sh"

docker_context=${DOCKER_CONTEXT:-desktop-linux}
image_tag=${TISL_LINUX_CI_IMAGE:-tisl-local-ci-linux-amd64:ubuntu24.04-uv0.12.3}
selection=${1:-all}
run_id=$(date -u +%Y%m%dT%H%M%SZ)-$$
evidence_dir="$repo_root/.tisl/linux-ci/$run_id"
snapshot_root=
snapshot_dir=
active_containers=()
runner_manifest_before=

cleanup_linux_ci() {
  for container in ${active_containers[@]+"${active_containers[@]}"}; do
    DOCKER_CONTEXT="$docker_context" docker rm -f "$container" >/dev/null 2>&1 || true
  done
  if [[ -n "$snapshot_dir" && -d "$snapshot_dir" ]]; then
    case "$snapshot_dir" in
      "$snapshot_root"/tisl-linux-ci.*) rm -rf -- "$snapshot_dir" ;;
      *) printf 'refusing to remove unexpected Linux CI temp path: %s\n' "$snapshot_dir" >&2 ;;
    esac
  fi
  ci_lock_release
}
trap cleanup_linux_ci EXIT
trap 'exit 130' HUP INT TERM
ci_lock_acquire "$repo_root"

case "$selection" in
  3.11|3.12|3.13|3.14|release|pages|all) ;;
  *)
    printf '%s\n' 'usage: tools/ci/linux-amd64.sh [3.11|3.12|3.13|3.14|release|pages|all]' >&2
    exit 2
    ;;
esac

mkdir -p "$evidence_dir"
snapshot_root=$(CDPATH= cd -- "${TMPDIR:-/tmp}" && pwd -P)
snapshot_dir=$(mktemp -d "$snapshot_root/tisl-linux-ci.XXXXXX")
snapshot_dir=$(CDPATH= cd -- "$snapshot_dir" && pwd -P)

docker_cmd=(env DOCKER_CONTEXT="$docker_context" docker)
if ! "${docker_cmd[@]}" info > "$evidence_dir/docker-info.txt" 2>&1; then
  printf '%s\n' 'Docker Desktop daemon is unavailable.' >&2
  printf '%s\n' 'Open Docker Desktop and personally complete its license/onboarding, then retry.' >&2
  exit 3
fi

{
  printf 'run_id=%s\n' "$run_id"
  printf 'host=%s\n' "$(uname -a)"
  printf 'docker_context=%s\n' "$docker_context"
  printf 'image_tag=%s\n' "$image_tag"
  printf 'selection=%s\n' "$selection"
  printf 'started_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  printf 'source_branch=%s\n' "${TISL_SOURCE_BRANCH:-unknown-exported-tree}"
  printf 'source_head=%s\n' "${TISL_SOURCE_HEAD:-unknown-exported-tree}"
} > "$evidence_dir/run.txt"

runner_files=(
  tools/ci/docker/Dockerfile
  tools/ci/docker/linux-job.sh
  tools/ci/docker/snapshot.sh
  tools/ci/linux-amd64.sh
  tools/ci/lock.sh
  tools/ci/test.sh
  tools/ci/publication-tree.sh
  tools/ci/publication-readiness.sh
  tools/local_ci.sh
  tools/local_ci.py
  tools/check_publication.py
  tools/build_public_snapshot.py
  tools/verify_portfolio_site.py
  .github/workflows/ci.yml
  .github/workflows/pages.yml
)
runner_manifest_before=$(for file in "${runner_files[@]}"; do
  shasum -a 256 "$file"
done)
printf '%s\n' "$runner_manifest_before" > "$evidence_dir/runner-files.sha256"

"${docker_cmd[@]}" buildx build \
  --platform linux/amd64 \
  --load \
  --tag "$image_tag" \
  "$repo_root/tools/ci/docker" \
  2>&1 | tee "$evidence_dir/image-build.log"

runner_manifest_after=$(for file in "${runner_files[@]}"; do
  shasum -a 256 "$file"
done)
if [[ "$runner_manifest_before" != "$runner_manifest_after" ]]; then
  printf '%s\n' 'CI runner files changed while the image was building' >&2
  exit 1
fi

"${docker_cmd[@]}" image inspect "$image_tag" > "$evidence_dir/image-inspect.json"
image_id=$("${docker_cmd[@]}" image inspect --format '{{.Id}}' "$image_tag")
image_platform=$("${docker_cmd[@]}" image inspect --format '{{.Os}}/{{.Architecture}}' "$image_id")
if [[ "$image_platform" != linux/amd64 ]]; then
  printf 'unexpected CI image platform: %s\n' "$image_platform" >&2
  exit 1
fi
printf 'image_id=%s\n' "$image_id" >> "$evidence_dir/run.txt"
"${docker_cmd[@]}" run --rm --platform linux/amd64 \
  --cap-drop=ALL --security-opt=no-new-privileges \
  --pids-limit=1024 --cpus=4 --memory=7g --memory-swap=7g --shm-size=1g \
  "$image_id" metadata > "$evidence_dir/container-environment.txt"

snapshot_name="tisl-linux-ci-$run_id-snapshot"
active_containers+=("$snapshot_name")
"${docker_cmd[@]}" run --rm --platform linux/amd64 \
  --name "$snapshot_name" \
  --user "$(id -u):$(id -g)" \
  --cap-drop=ALL --security-opt=no-new-privileges \
  --pids-limit=256 --cpus=2 --memory=2g --memory-swap=2g \
  --entrypoint /usr/local/bin/tisl-linux-ci-snapshot \
  --mount "type=bind,src=$repo_root,dst=/source,readonly" \
  --mount "type=bind,src=$snapshot_dir,dst=/snapshot" \
  "$image_id" | tee "$evidence_dir/source-snapshot.txt"
active_containers=()
source_sha=$(shasum -a 256 "$snapshot_dir/source.tar" | awk '{print $1}')
printf '%s  source.tar\n' "$source_sha" > "$evidence_dir/source.sha256"

jobs=()
case "$selection" in
  all)
    jobs=(test:3.11 test:3.12 test:3.13 test:3.14 release pages)
    ;;
  3.11|3.12|3.13|3.14)
    jobs=("test:$selection")
    ;;
  *)
    jobs=("$selection")
    ;;
esac

printf 'job\tcontainer_status\tlog_status\n' > "$evidence_dir/summary.tsv"
overall=0
for spec in "${jobs[@]}"; do
  mode=${spec%%:*}
  if [[ "$spec" == *:* ]]; then
    version=${spec#*:}
    label="$mode-$version"
  else
    version=
    label=$mode
  fi
  container="tisl-linux-ci-$run_id-$label"
  active_containers=("$container")
  printf '\n=== %s ===\n' "$label" | tee "$evidence_dir/$label.log"
  if [[ "$mode" == release && "$overall" -ne 0 ]]; then
    printf '%s\t%s\t%s\n' "$label" NOT_RUN_DEPENDENCY_FAILED NOT_RUN \
      >> "$evidence_dir/summary.tsv"
    printf '%s\n' 'release not run because a required Linux test job failed' \
      | tee -a "$evidence_dir/$label.log"
    active_containers=()
    continue
  fi
  set +e
  "${docker_cmd[@]}" run --rm --platform linux/amd64 \
    --name "$container" \
    --init --stop-timeout=30 \
    --cap-drop=ALL --security-opt=no-new-privileges \
    --pids-limit=1024 --cpus=4 --memory=7g --memory-swap=7g --shm-size=1g \
    --env CI=true --env QT_QPA_PLATFORM=offscreen \
    --env TISL_CI_FORCE_ADD_ALL=true \
    --env TISL_CI_VENV_ROOT=/work/venvs \
    --entrypoint timeout \
    --mount "type=bind,src=$snapshot_dir/source.tar,dst=/input/source.tar,readonly" \
    "$image_id" --foreground --kill-after=30s 45m \
      /usr/local/bin/tisl-linux-ci-job "$mode" ${version:+"$version"} \
    2>&1 | tee -a "$evidence_dir/$label.log"
  pipeline_status=("${PIPESTATUS[@]}")
  job_status=${pipeline_status[0]}
  log_status=${pipeline_status[1]}
  set -e
  active_containers=()
  printf '%s\t%s\t%s\n' "$label" "$job_status" "$log_status" \
    >> "$evidence_dir/summary.tsv"
  if [[ "$job_status" -ne 0 || "$log_status" -ne 0 ]]; then
    overall=1
  fi
done

runner_manifest_after=$(for file in "${runner_files[@]}"; do
  shasum -a 256 "$file"
done)
if [[ "$runner_manifest_before" != "$runner_manifest_after" ]]; then
  printf '%s\n' 'CI runner files changed during the matrix' >&2
  overall=1
fi
printf 'completed_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$evidence_dir/run.txt"

printf 'evidence: %s\n' "$evidence_dir"
if [[ "$overall" -ne 0 ]]; then
  printf '%s\n' 'Ubuntu 24.04 linux/amd64 container parity failed.' >&2
  exit "$overall"
fi
printf '%s\n' 'Ubuntu 24.04 linux/amd64 container parity passed.'
