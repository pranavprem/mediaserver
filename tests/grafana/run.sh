#!/usr/bin/env bash
# End-to-end test for the Grafana files embedded in docker-compose.yaml.
#
# Usage: tests/grafana/run.sh [--keep]
#
# Starts only the grafana service, exactly as docker-compose.yaml defines it,
# under its own Compose project with a throwaway data volume, and checks that
# Grafana itself reports the datasource and the dashboard as provisioned,
# again after a restart, and that a file it cannot write stops the container
# instead of starting Grafana without it.
#
# Needs Docker with Compose v2 and network access to pull grafana/grafana.
# Dummy stack variables come from tests/config-backup/test.env. --keep leaves
# the container and volume for inspection.
set -Eeuo pipefail

readonly PROJECT=grafana-test
readonly CONTAINER=grafana-test
readonly READONLY_VOLUME=grafana-test-readonly
readonly PORT=3998
readonly DASHBOARD_UID=verynas-mediaserver
readonly DATASOURCE_UID=prometheus
readonly START_TIMEOUT_SECONDS=180
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
readonly REPO_ROOT
readonly ENV_FILE="$REPO_ROOT/tests/config-backup/test.env"
KEEP=false
[ "${1:-}" = "--keep" ] && KEEP=true

export GRAFANA_PORT="127.0.0.1:$PORT"
unset GRAFANA_DATA

compose() {
  docker compose -p "$PROJECT" --env-file "$ENV_FILE" \
    -f "$REPO_ROOT/docker-compose.yaml" -f "$REPO_ROOT/tests/grafana/override.yaml" "$@"
}

cleanup() {
  $KEEP && return
  compose down -v --remove-orphans >/dev/null 2>&1 || true
  docker volume rm "$READONLY_VOLUME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

fail() {
  echo "FAIL: $*" >&2
  docker logs --tail 30 "$CONTAINER" >&2 2>/dev/null || true
  exit 1
}

pass() { echo "ok: $*"; }

# The admin login from the dummy env file; never a real credential.
admin_login() {
  local user password
  user="$(sed -n 's/^GRAFANA_ADMIN_USER=//p' "$ENV_FILE")"
  password="$(sed -n 's/^GRAFANA_ADMIN_PASSWORD=//p' "$ENV_FILE")"
  echo "${user:-admin}:$password"
}

api() { curl -fsS -m 10 -u "$(admin_login)" "http://127.0.0.1:$PORT$1"; }

wait_until_healthy() {
  local waited=0
  until curl -fsS -m 3 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; do
    [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" = "true" ] \
      || fail "the container stopped while starting"
    waited=$((waited + 2))
    [ "$waited" -lt "$START_TIMEOUT_SECONDS" ] || fail "Grafana did not answer within $START_TIMEOUT_SECONDS s"
    sleep 2
  done
}

check_provisioned() {
  local when="$1" dashboard datasource
  dashboard="$(api "/api/dashboards/uid/$DASHBOARD_UID")" || fail "$when: dashboard $DASHBOARD_UID is not there"
  echo "$dashboard" | grep -q '"provisioned":true' || fail "$when: the dashboard is not marked as provisioned"
  echo "$dashboard" | grep -q 'SSD Temperature (NVMe)' || fail "$when: the dashboard is not the embedded one"
  datasource="$(api "/api/datasources/uid/$DATASOURCE_UID")" || fail "$when: datasource $DATASOURCE_UID is not there"
  echo "$datasource" | grep -q '"url":"http://prometheus:9090"' || fail "$when: the datasource has the wrong URL"
  if docker logs "$CONTAINER" 2>&1 | grep -E "level=error.*provisioning\.(dashboard|datasources)"; then
    fail "$when: Grafana logged a provisioning error"
  fi
  pass "$when: datasource and dashboard are provisioned"
}

cd "$REPO_ROOT"
compose down -v --remove-orphans >/dev/null 2>&1 || true
docker volume rm "$READONLY_VOLUME" >/dev/null 2>&1 || true

compose up -d --no-deps grafana
[ "$(docker inspect -f '{{json .Config.Entrypoint}}' "$CONTAINER")" = '["/bin/sh","-ec"]' ] \
  || fail "the container does not run the compose file's entrypoint"
wait_until_healthy
check_provisioned "first start"

docker restart "$CONTAINER" >/dev/null
sleep 3
wait_until_healthy
check_provisioned "after a restart"

# A changed dashboard must reach Grafana by a plain `up`, which is all a
# Portainer redeploy does: the container has to be recreated.
edited="$(mktemp "${TMPDIR:-/tmp}/grafana-test-compose.XXXXXX")"
sed 's/"title": "SSD Temperature (NVMe)"/"title": "Edited By The Test"/' "$REPO_ROOT/docker-compose.yaml" > "$edited"
before="$(docker inspect -f '{{.Id}}' "$CONTAINER")"
docker compose -p "$PROJECT" --env-file "$ENV_FILE" --project-directory "$REPO_ROOT" \
  -f "$edited" -f "$REPO_ROOT/tests/grafana/override.yaml" up -d --no-deps grafana
rm -f "$edited"
[ "$(docker inspect -f '{{.Id}}' "$CONTAINER")" != "$before" ] \
  || fail "a changed dashboard did not recreate the container"
wait_until_healthy
api "/api/dashboards/uid/$DASHBOARD_UID" | grep -q 'Edited By The Test' \
  || fail "the changed dashboard is not the one Grafana serves"
pass "a changed dashboard recreates the container and is served"

# A file that cannot be written must stop the container: a Grafana that starts
# without its files looks healthy and shows nothing.
docker volume create "$READONLY_VOLUME" >/dev/null
if output="$(compose run --rm --no-deps -T \
  -v "$READONLY_VOLUME:/etc/grafana/provisioning/datasources:ro" grafana 2>&1)"; then
  fail "the container started although a file could not be written"
fi
echo "$output" | grep -q "datasources/prometheus.yml" || fail "the error does not name the file: $output"
echo "$output" | grep -q "HTTP Server Listen" && fail "Grafana started although a file could not be written"
pass "an unwritable file stops the container and the error names it"

echo "ALL PASSED"
