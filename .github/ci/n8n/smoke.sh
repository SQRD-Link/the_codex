#!/usr/bin/env bash
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true ]]
# Read only image fields; never start the production Compose project or its sidecars.
images=$(ruby -ryaml -e 's=YAML.safe_load_file(ARGV[0]).fetch("services"); puts s.fetch("n8n").fetch("image"), s.fetch("db").fetch("image")' \
  hosts/centuries/n8n/docker-compose.yml)
mapfile -t image_refs <<< "$images"
[[ ${#image_refs[@]} == 2 ]]
[[ ${image_refs[0]} =~ ^docker\.n8n\.io/n8nio/n8n:[0-9]+\.[0-9]+\.[0-9]+$ ]]
[[ ${image_refs[1]} =~ ^postgres:[0-9]+(\.[0-9]+)?-alpine$ ]]
export N8N_CI_IMAGE=${image_refs[0]} N8N_CI_POSTGRES_IMAGE=${image_refs[1]}
compose=(docker compose --project-name "n8n-smoke-${GITHUB_RUN_ID:?}-${GITHUB_RUN_ATTEMPT:?}" --env-file /dev/null -f .github/ci/n8n/compose.yml)
cleanup() {
  result=$?
  if ((result != 0)); then "${compose[@]}" logs --tail 45 >&2 || true; fi
  "${compose[@]}" down --volumes --timeout 10 || true
  exit "$result"
}
trap cleanup EXIT
"${compose[@]}" pull
"${compose[@]}" up -d --pull never
ready=false
for _ in {1..50}; do
  if "${compose[@]}" exec -T n8n node -e 'fetch("http://127.0.0.1:5678/healthz/readiness", {signal: AbortSignal.timeout(1500)}).then(r => {if (!r.ok) process.exitCode=1}).catch(() => {process.exitCode=1})'; then
    ready=true
    break
  fi
  sleep 2
done
[[ $ready == true ]]
actual=$("${compose[@]}" exec -T n8n n8n --version)
[[ ${actual##*$'\n'} == "${N8N_CI_IMAGE##*:}" ]]
"${compose[@]}" exec -T n8n n8n import:workflow --input=/fixture/workflow.json
# A CLI execution starts its own task broker; isolate it from the running server.
"${compose[@]}" run --rm --no-deps n8n execute --id=n8nCiSmoke2026 | tee "${RUNNER_TEMP:?}/n8n-ci-execution.log"
grep -Fq 'n8n-ci-smoke-ok' "$RUNNER_TEMP/n8n-ci-execution.log"
printf 'n8n %s is ready with PostgreSQL and executed the isolated fixture workflow\n' "${N8N_CI_IMAGE##*:}"
