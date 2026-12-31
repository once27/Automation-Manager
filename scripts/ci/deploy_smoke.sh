#!/usr/bin/env bash
# Starts the server stack (deploy/) from nothing, runs one job through it and stops it.
# For CI only: it makes deploy/.env and deploy/secrets/, and removes them and every
# volume of the stack at the end.
#
#   CI=true bash scripts/ci/deploy_smoke.sh
#
# Builds nothing. The images browserfleet-server, browserfleet-dashboard and
# browserfleet-worker must be here; a release pushes the first two after this check.
set -euo pipefail

host=fleet.test
project=browserfleet-server
worker_name=browserfleet-smoke-worker
site_port=8099
api_url="https://$host:8443"
dashboard_url="https://$host"
ca=deploy/secrets/tls/ca.crt
tls=(--noproxy '*' --cacert "$ca"
  --resolve "$host:443:127.0.0.1"
  --resolve "$host:8443:127.0.0.1"
  --resolve "$host:9443:127.0.0.1")

fail() {
  echo "smoke: $*" >&2
  exit 1
}
step() { printf '\n== %s\n' "$*"; }

compose() {
  docker compose -f deploy/compose.yaml --profile metrics --profile grafana "$@"
}

cd "$(dirname "${BASH_SOURCE[0]}")/../.."

# This removes data, so never beside a stack that somebody uses.
[ "${CI:-}" = "true" ] || fail "for CI only (set CI=true on a machine that is thrown away)"
if [ -e deploy/.env ] || [ -e deploy/secrets ]; then
  fail "deploy/.env or deploy/secrets exists; this script leaves them alone"
fi
[ -z "$(docker volume ls -q --filter "label=com.docker.compose.project=$project")" ] ||
  fail "volumes of the project $project exist; this script would delete them"
for image in browserfleet-server browserfleet-dashboard browserfleet-worker; do
  docker image inspect "$image" >/dev/null 2>&1 || fail "there is no image $image: build it first"
done

work=$(mktemp -d)
site_pid=""
cleanup() {
  status=$?
  set +e
  if [ "$status" -ne 0 ]; then
    step "failed: the state of the stack"
    compose ps -a
    compose logs --no-color --tail 100
    docker logs --tail 100 "$worker_name"
  fi
  docker rm -f "$worker_name" >/dev/null 2>&1
  [ -z "$site_pid" ] || kill "$site_pid"
  compose down -v --timeout 20
  rm -rf deploy/.env deploy/secrets "$work"
  exit "$status"
}

step "without its settings the stack is refused"
if docker compose -f deploy/compose.yaml config -q 2>"$work/config.txt"; then
  fail "compose accepted the stack without deploy/.env"
fi
grep -q "run deploy/setup.sh" "$work/config.txt" || fail "compose failed for another reason: $(cat "$work/config.txt")"

step "what the images hold"
for image in browserfleet-server browserfleet-dashboard; do
  found=$(docker run --rm --network none --entrypoint find "$image" /app \
    \( -path /app/.venv -o -name node_modules \) -prune -o \
    \( -name '.env*' -o -name work-log -o -name .git -o -name '*.key' -o -name '*.pem' \) -print)
  [ -z "$found" ] || fail "$image holds: $found"
done

step "a dashboard published beyond this machine without login does not start"
status=0
timeout 60 docker run --rm --network none -e BROWSERFLEET_DASHBOARD_BIND=0.0.0.0 \
  browserfleet-dashboard >"$work/entry.txt" 2>&1 || status=$?
[ "$status" -eq 1 ] || fail "it ended with status $status, not 1"
grep -q "Dashboard not started" "$work/entry.txt" || fail "it failed for another reason: $(cat "$work/entry.txt")"

if ! command -v htpasswd >/dev/null; then
  sudo apt-get update
  sudo apt-get install -y apache2-utils
fi

trap cleanup EXIT

step "without a certificate the proxy does not start"
bash deploy/setup.sh --host "$host" --monitoring
if compose run --rm --no-deps -T proxy nginx -t >"$work/proxy.txt" 2>&1; then
  fail "the proxy started without a certificate"
fi
grep -q "secrets/tls/server\." "$work/proxy.txt" || fail "it failed for another reason: $(cat "$work/proxy.txt")"

step "the stack starts on empty volumes"
bash deploy/setup.sh --host "$host" --eval-ca --monitoring
compose up -d --wait --wait-timeout 300 --no-build

# Retries a command for about three minutes.
wait_for() {
  what=$1
  shift
  for _ in $(seq 90); do
    "$@" >/dev/null 2>&1 && return 0
    sleep 2
  done
  fail "timed out waiting for $what"
}
reach() { curl -sS --fail --max-time 10 "${tls[@]}" "$@"; }
wait_for "the API through the proxy" reach "$api_url/health"
reach "$api_url/ready" >/dev/null || fail "the API is not ready"

step "the security headers, also on errors, each once"
# The dashboard, the API (200 and 404) and storage (the proxy's own 404).
for url in "$dashboard_url/jobs" "$api_url/health" "$api_url/docs" "https://$host:9443/minio/x" \
  "https://$host:9443/"; do
  curl -sS -D - -o /dev/null --max-time 10 "${tls[@]}" "$url" | tr -d '\r' >"$work/headers.txt"
  for header in 'x-content-type-options: nosniff' 'strict-transport-security: max-age=86400'; do
    [ "$(grep -ci "^${header%%:*}:" "$work/headers.txt")" = "1" ] &&
      grep -qix "$header" "$work/headers.txt" || fail "$url: wrong ${header%%:*}"
  done
done

step "a tenant, its keys, a workflow and a worker"
admin() { compose run --rm --no-deps -T admin "$@" | tr -d '\r'; }
key=$(admin bootstrap-tenant --tenant-name Demo --tenant-slug demo --key-name smoke \
  --scope workflow:write --scope job:read --scope job:write --scope worker:read |
  grep -o '^bf_.*')
dashboard_key=$(admin create-api-key --tenant-slug demo --name dashboard --expires-in-days 1 \
  --scope job:read --scope worker:read --scope workflow:read |
  grep -o '^bf_.*')
# As an operator does it: the key goes into deploy/.env and the dashboard is recreated.
echo "BROWSERFLEET_DASHBOARD_API_KEY=$dashboard_key" >> deploy/.env
compose up -d --wait --wait-timeout 300 --no-build

api() {
  path=$1
  shift
  curl -sS --fail-with-body --max-time 30 "${tls[@]}" \
    -H "Authorization: Bearer $key" -H "Content-Type: application/json" "$@" "$api_url$path"
}

# The checksum of the code in the worker image (ADR-0016).
checksum=$(docker run --rm --network none --entrypoint /app/.venv/bin/python browserfleet-worker \
  -m browserfleet_worker.workflows.checksum |
  awk '$1 == "demo_extraction" && $2 == "1.0.0" { print $3 }')
[ -n "$checksum" ] || fail "the worker image names no checksum for demo_extraction 1.0.0"
api /api/v1/workflows -X POST -d "$(jq -n --arg checksum "$checksum" '{
  name: "demo_extraction", version: "1.0.0", package_ref: "local/demo_extraction",
  entrypoint: "run", checksum: $checksum, result_access: "job_readers"}')" >/dev/null

admin provision-worker --tenant-slug demo --worker-name smoke --platform linux \
  --environment docker --max-concurrency 1 > "$work/provisioned.txt"
worker_id=$(sed -n 's/^Worker ID: //p' "$work/provisioned.txt")
credential=$(sed -n '/^Worker credential/{n;p;}' "$work/provisioned.txt")
if [ -z "$worker_id" ] || [ -z "$credential" ]; then
  fail "provision-worker printed no worker"
fi
jq -n --arg endpoint "wss://$host:8443/api/v1/workers/connect" \
  --arg credential "$credential" --arg id "$worker_id" '{
  endpoint: $endpoint, credential: $credential, worker_id: $id, worker_name: "smoke",
  platform: "linux", environment: "docker",
  capabilities: {browsers: ["chromium"], execution_modes: ["headless"],
                 session_modes: ["ephemeral"], max_concurrency: 1},
  resources: {cpu_cores: 2, memory_mb: 2048}}' > "$work/worker.json"
# Readable by the container's user. A throwaway credential on a throwaway machine.
chmod 444 "$work/worker.json"

python3 -m http.server "$site_port" --bind 0.0.0.0 \
  --directory workers/agent/tests/fixtures/demo_site >"$work/site.log" 2>&1 &
site_pid=$!

# Unprotected network: the demo pages are on this machine.
python3 workers/docker/run.py --config "$work/worker.json" --name "$worker_name" \
  --ca-file "$ca" --unprotected-network --add-host "$host:host-gateway"
online() { [ "$(api "/api/v1/workers/$worker_id" | jq -r .status)" = "ONLINE" ]; }
wait_for "the worker to be ONLINE" online

step "a demo job"
job_id=$(api /api/v1/jobs -X POST -d "$(jq -n --arg url "http://$host:$site_port/index.html" '{
  workflow: {name: "demo_extraction", version: "1.0.0"},
  execution: {mode: "headless", timeout_seconds: 60}, requirements: {},
  input: {url: $url}, retry_policy: {max_attempts: 1},
  artifacts: {screenshots: "always"}}')" | jq -r .id)
job_status() { api "/api/v1/jobs/$job_id" | jq -r .status; }
ended() {
  case "$(job_status)" in
    QUEUED | DISPATCHED | RUNNING | RETRY_PENDING | "") return 1 ;;
    *) return 0 ;;
  esac
}
wait_for "the job to end" ended
[ "$(job_status)" = "SUCCEEDED" ] ||
  fail "the job ended as $(job_status): $(api "/api/v1/jobs/$job_id/attempts")"
[ "$(api "/api/v1/jobs/$job_id" | jq -r .result.items_count)" = "3" ] || fail "the result is wrong"

screenshot_id() {
  api "/api/v1/jobs/$job_id/artifacts" |
    jq -er 'first(.items[] | select(.artifact_type == "screenshot") | .id)'
}
wait_for "the screenshot" screenshot_id

step "the screenshot, by a signed link and through the dashboard"
artifact_id=$(screenshot_id)
link=$(api "/api/v1/artifacts/$artifact_id/download-url" | jq -r .url)
case "$link" in
  "https://$host:9443/"*) ;;
  *) fail "the download link is not for the proxy's storage port" ;;
esac
reach -o "$work/direct.png" "$link"
[ "$(head -c 4 "$work/direct.png" | tail -c 3)" = "PNG" ] || fail "that is no PNG"
reach "$dashboard_url/jobs" > "$work/jobs.html"
grep -q "$job_id" "$work/jobs.html" || fail "the dashboard does not list the job"
reach -o "$work/dashboard.png" "$dashboard_url/jobs/$job_id/files/$artifact_id"
cmp "$work/direct.png" "$work/dashboard.png" || fail "the dashboard gave another file"
status=$(curl -sS -o /dev/null -w '%{http_code}' "${tls[@]}" "https://$host:9443/minio/health/live")
[ "$status" = "404" ] || fail "the proxy passes /minio/ on ($status)"

step "metrics"
prometheus_up() {
  curl -sS --fail --noproxy '*' -u "admin:$(cat deploy/secrets/monitoring/prometheus-password)" \
    http://127.0.0.1:9090/api/v1/targets |
    jq -e '.data.activeTargets | any(.labels.job == "browserfleet" and .health == "up")'
}
wait_for "Prometheus to scrape the exporter" prometheus_up
wait_for "Grafana" curl -sS --fail --noproxy '*' \
  -u "admin:$(cat deploy/secrets/monitoring/grafana-password)" http://127.0.0.1:3001/api/org

step "only the proxy, Prometheus and Grafana publish ports"
docker ps --filter "label=com.docker.compose.project=$project" \
  --format '{{.Label "com.docker.compose.service"}} {{.Ports}}' > "$work/ports.txt"
cat "$work/ports.txt"
others=$(grep -- '->' "$work/ports.txt" | grep -Ev '^(proxy|prometheus|grafana) ' || true)
[ -z "$others" ] || fail "these publish a port: $others"
for published in '127\.0\.0\.1:443->' '0\.0\.0\.0:8443->' '0\.0\.0\.0:9443->'; do
  grep -q "^proxy .*$published" "$work/ports.txt" || fail "the proxy does not publish $published"
done
grep -E '^(prometheus|grafana) ' "$work/ports.txt" | grep -q '0\.0\.0\.0' &&
  fail "Prometheus or Grafana is published beyond this machine"

step "no signed link in the proxy's log"
compose logs --no-color proxy > "$work/proxy.log"
grep -q '/api/v1/jobs' "$work/proxy.log" || fail "the proxy wrote no access log"
if grep -q 'X-Amz-' "$work/proxy.log"; then
  fail "the proxy logged a signed link"
fi

step "every service is still running, and none was restarted"
services=(postgres rabbitmq minio api scheduler publisher dashboard proxy metrics prometheus grafana)
for service in "${services[@]}"; do
  state=$(docker inspect --format '{{.State.Running}} {{.RestartCount}}' "$(compose ps -a -q "$service")")
  [ "$state" = "true 0" ] || fail "$service: running and restarts are $state"
done

exit_code() { docker inspect --format '{{.State.ExitCode}}' "$1"; }

step "stop: the exit codes"
docker stop --time 30 "$worker_name" >/dev/null
[ "$(exit_code "$worker_name")" = "0" ] || fail "the worker ended with $(exit_code "$worker_name")"
compose stop
for service in migrate api scheduler publisher proxy metrics dashboard; do
  expected=0
  # Node's server ends by the signal itself.
  [ "$service" != "dashboard" ] || expected=143
  code=$(exit_code "$(compose ps -a -q "$service")")
  [ "$code" = "$expected" ] || fail "$service ended with $code, not $expected"
done

step "started again, the job is still there"
compose up -d --wait --wait-timeout 300 --no-build
wait_for "the API through the proxy" reach "$api_url/health"
[ "$(job_status)" = "SUCCEEDED" ] || fail "the job is gone or changed"

step "the server stack passed"
