#!/usr/bin/env bash
# End-to-end test for the Grafana files embedded in docker-compose.yaml.
#
# Usage: tests/grafana/run.sh [--keep]
#
# Starts the grafana service exactly as docker-compose.yaml defines it, with
# the stack's Prometheus beside it, under its own Compose project with
# throwaway volumes, and checks that:
#   - Grafana reports the datasource, the dashboard and every alert rule as
#     provisioned, again after a restart, and a changed file recreates it;
#   - Grafana accepts a Slack and a Discord contact point and a switch between
#     them (with addresses that are not real hooks, and before anything can
#     fire, so nothing is sent to either);
#   - with an address set, an alert that really fires (Prometheus cannot reach
#     cadvisor here) is delivered to it, and emptying the address removes the
#     contact point and the route;
#   - the kind of address is recognised, and a bad one or a file that cannot be
#     written keeps Grafana from starting instead of starting without it.
#
# Takes about ten minutes: the alert has to stay true for five before it
# fires. Needs Docker with Compose v2 and network access to pull the images.
# Dummy stack variables come from tests/config-backup/test.env. --keep leaves
# the containers and volumes for inspection.
set -Eeuo pipefail

readonly PROJECT=grafana-test
readonly CONTAINER=grafana-test
readonly SINK_CONTAINER=grafana-test-alert-sink
readonly READONLY_VOLUME=grafana-test-readonly
readonly PORT=3998
readonly PROMETHEUS_TEST_PORT=3997
readonly DASHBOARD_UID=verynas-mediaserver
readonly DATASOURCE_UID=prometheus
readonly CONTACT_POINT=nas-alerts
readonly FIRING_RULE="Monitoring target down"
readonly SINK_ADDRESS="http://alert-sink:8080/alerts"
# Shaped like the real thing so the command recognises them; neither exists.
readonly DUMMY_SLACK_ADDRESS="https://hooks.slack.com/services/T000/B000/not-a-real-hook"
readonly DUMMY_DISCORD_ADDRESS="https://discord.com/api/webhooks/000/not-a-real-hook"
readonly START_TIMEOUT_SECONDS=180
readonly EVALUATION_TIMEOUT_SECONDS=180
# for: 5m, evaluated every minute, sent 30 s after it fires; the rest is slack.
readonly DELIVERY_TIMEOUT_SECONDS=600
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
readonly REPO_ROOT
readonly ENV_FILE="$REPO_ROOT/tests/config-backup/test.env"
readonly RUN_STAND_IN="$REPO_ROOT/tests/grafana/show-delivery.sh"
KEEP=false
[ "${1:-}" = "--keep" ] && KEEP=true

export GRAFANA_PORT="127.0.0.1:$PORT"
export PROMETHEUS_PORT="127.0.0.1:$PROMETHEUS_TEST_PORT"
unset GRAFANA_DATA PROMETHEUS_DATA GRAFANA_ALERT_WEBHOOK_URL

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

# The alert rules as the compose file ships them: the `- uid:` lines of the
# rules file only, since the contact point further down has one too.
shipped_rule_uids() {
  sed -n '/alerting\/rules\.yml <</,/^        GRAFANA_FILE$/ s/^              - uid: \(.*\)$/\1/p' \
    "$REPO_ROOT/docker-compose.yaml"
}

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

# Grafana with the given alert address ("" for none), the way a redeploy with
# a changed stack variable does it.
start_grafana_with_address() {
  GRAFANA_ALERT_WEBHOOK_URL="$1" compose up -d --no-deps grafana
  wait_until_healthy
}

check_provisioned() {
  local when="$1" dashboard datasource uid rule count=0
  dashboard="$(api "/api/dashboards/uid/$DASHBOARD_UID")" || fail "$when: dashboard $DASHBOARD_UID is not there"
  grep -q '"provisioned":true' <<<"$dashboard" || fail "$when: the dashboard is not marked as provisioned"
  grep -q 'SSD Temperature (NVMe)' <<<"$dashboard" || fail "$when: the dashboard is not the embedded one"
  datasource="$(api "/api/datasources/uid/$DATASOURCE_UID")" || fail "$when: datasource $DATASOURCE_UID is not there"
  grep -q '"url":"http://prometheus:9090"' <<<"$datasource" || fail "$when: the datasource has the wrong URL"
  for uid in $(shipped_rule_uids); do
    rule="$(api "/api/v1/provisioning/alert-rules/$uid")" || fail "$when: alert rule $uid is not there"
    grep -q '"provenance":"file"' <<<"$rule" || fail "$when: alert rule $uid is not marked as provisioned"
    count=$((count + 1))
  done
  [ "$count" -gt 0 ] || fail "$when: found no alert rules in the compose file"
  # Grafana writes the logger first: logger=provisioning.x t=... level=error
  if docker logs "$CONTAINER" 2>&1 | grep -E "logger=provisioning[^ ]* .*level=error"; then
    fail "$when: Grafana logged a provisioning error"
  fi
  pass "$when: datasource, dashboard and $count alert rules are provisioned"
}

# Every rule has run against Prometheus and none of them failed to.
check_rules_evaluate() {
  local expected waited=0 rules
  expected="$(shipped_rule_uids | wc -l | tr -d ' ')"
  while :; do
    rules="$(api "/api/prometheus/grafana/api/v1/rules")" || fail "Grafana does not list its alert rules"
    if grep -q '"health":"error"' <<<"$rules"; then
      fail "an alert rule could not be evaluated: $(grep -o '"lastError":"[^"]*"' <<<"$rules" | sort -u | head -3)"
    fi
    [ "$(grep -o '"health":"ok"' <<<"$rules" | wc -l | tr -d ' ')" = "$expected" ] && break
    waited=$((waited + 5))
    [ "$waited" -lt "$EVALUATION_TIMEOUT_SECONDS" ] \
      || fail "not all $expected alert rules were evaluated within $EVALUATION_TIMEOUT_SECONDS s"
    sleep 5
  done
  pass "all $expected alert rules evaluate against Prometheus without error"
}

# Answers are captured before they are searched: grep -q can close a pipe while
# its writer is still writing, which pipefail would report as a failure.
contact_point_kind() {
  local contact_points
  contact_points="$(api "/api/v1/provisioning/contact-points")" || fail "Grafana does not list its contact points"
  grep -o "{[^{}]*\"uid\":\"$CONTACT_POINT\"[^{}]*" <<<"$contact_points" | grep -o '"type":"[a-z]*"' | cut -d'"' -f4 || true
}

alerts_are_routed() {
  local policies
  policies="$(api "/api/v1/provisioning/policies")" || fail "Grafana does not show its notification policy"
  grep -q "\"receiver\":\"$CONTACT_POINT\"" <<<"$policies"
}

check_delivery_is() {
  local kind="$1" found
  found="$(contact_point_kind)"
  if [ "$kind" = off ]; then
    [ -z "$found" ] || fail "no address is set but the contact point is still there ($found)"
    alerts_are_routed && fail "no address is set but alerts are still routed to the contact point"
    return 0
  fi
  [ "$found" = "$kind" ] || fail "expected a $kind contact point, Grafana has: ${found:-none}"
  alerts_are_routed || fail "a $kind address is set but alerts are not routed to it"
}

wait_for_delivery() {
  local waited=0 received
  while :; do
    received="$(docker logs "$SINK_CONTAINER" 2>&1)" || fail "the stand-in receiver is gone"
    # alertname, not any mention: a "query failed" alert names the rule too.
    grep "^RECEIVED" <<<"$received" | grep "\"alertname\":\"$FIRING_RULE\"" | grep '"status":"firing"' >/dev/null && break
    waited=$((waited + 10))
    [ "$waited" -lt "$DELIVERY_TIMEOUT_SECONDS" ] \
      || fail "no firing \"$FIRING_RULE\" alert reached the address within $DELIVERY_TIMEOUT_SECONDS s"
    sleep 10
  done
}

# What the service's command decides for an address, without starting Grafana.
decide_for_address() {
  compose run --rm --no-deps -T -e "GRAFANA_ALERT_WEBHOOK_URL=$1" -v "$RUN_STAND_IN:/run.sh:ro" grafana 2>&1
}

check_kind() {
  local address="$1" kind="$2" output
  output="$(decide_for_address "$address")" || fail "the command failed for a $kind address: $output"
  grep -qx "KIND=$kind" <<<"$output" || fail "a $kind address was not recognised: $output"
  grep -qF "$address" <<<"$output" && fail "the address itself was written to the file or the log"
  return 0
}

cd "$REPO_ROOT"
compose down -v --remove-orphans >/dev/null 2>&1 || true
docker volume rm "$READONLY_VOLUME" >/dev/null 2>&1 || true

compose up -d --wait --no-deps prometheus alert-sink
start_grafana_with_address ""
[ "$(docker inspect -f '{{json .Config.Entrypoint}}' "$CONTAINER")" = '["/bin/sh","-ec"]' ] \
  || fail "the container does not run the compose file's entrypoint"
check_provisioned "first start"
check_delivery_is off
pass "without an address there is no contact point and no route"

# These two run first on purpose: no rule can fire in its first five minutes,
# so Grafana has nothing to send to the dummy addresses.
start_grafana_with_address "$DUMMY_SLACK_ADDRESS"
check_delivery_is slack
start_grafana_with_address "$DUMMY_DISCORD_ADDRESS"
check_delivery_is discord
start_grafana_with_address ""
check_delivery_is off
pass "Grafana accepts a Slack address, a switch to Discord, and emptying it again"

docker restart "$CONTAINER" >/dev/null
sleep 3
wait_until_healthy
check_provisioned "after a restart"
check_rules_evaluate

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
dashboard="$(api "/api/dashboards/uid/$DASHBOARD_UID")"
grep -q 'Edited By The Test' <<<"$dashboard" || fail "the changed dashboard is not the one Grafana serves"
pass "a changed dashboard recreates the container and is served"

# Setting the address is the whole setup: the alert Prometheus's missing
# targets cause has to arrive there by itself.
start_grafana_with_address "$SINK_ADDRESS"
check_delivery_is webhook
wait_for_delivery
pass "a firing alert is delivered to the address"

start_grafana_with_address ""
check_delivery_is off
pass "emptying the address removes the contact point and the route"

check_kind "$DUMMY_SLACK_ADDRESS" slack
check_kind "$DUMMY_DISCORD_ADDRESS" discord
check_kind "https://discordapp.com/api/webhooks/000/not-a-real-hook" discord
check_kind "https://ptb.discord.com/api/webhooks/000/not-a-real-hook" discord
check_kind "https://canary.discord.com/api/webhooks/000/not-a-real-hook" discord
check_kind "https://example.invalid/any/other/receiver" webhook
pass "Slack, Discord and other addresses are told apart, and none is written to the provisioning file"

# An address that cannot work must keep Grafana from starting and say which
# variable to fix, without repeating the secret.
for bad_address in \
  "hooks.slack.com/services/T000/B000/forgot-the-scheme" \
  "https://hooks.slack.com/services/T000/B000/pasted-with-a-space " \
  "https://"; do
  if output="$(decide_for_address "$bad_address")"; then
    fail "Grafana would have started with the address \"$bad_address\""
  fi
  grep -q "GRAFANA_ALERT_WEBHOOK_URL" <<<"$output" || fail "the error does not name the variable: $output"
  grep -qF "$bad_address" <<<"$output" && fail "the error repeats the address"
  grep -q "^KIND=" <<<"$output" && fail "Grafana would have started with a bad address"
done
pass "a bad address keeps Grafana from starting, names the variable and does not repeat it"

# A file that cannot be written must stop the container: a Grafana that starts
# without its files looks healthy and shows nothing.
docker volume create "$READONLY_VOLUME" >/dev/null
if output="$(compose run --rm --no-deps -T \
  -v "$READONLY_VOLUME:/etc/grafana/provisioning/datasources:ro" grafana 2>&1)"; then
  fail "the container started although a file could not be written"
fi
grep -q "datasources/prometheus.yml" <<<"$output" || fail "the error does not name the file: $output"
grep -q "HTTP Server Listen" <<<"$output" && fail "Grafana started although a file could not be written"
pass "an unwritable file keeps Grafana from starting and the error names it"

echo "ALL PASSED"
