#!/usr/bin/env bash
# End-to-end test for gluetun-healer and the namespace-aware healthchecks.
#
# Usage: tests/gluetun-healer/run.sh [--keep]
#
# Needs only a local Docker. Everything runs inside one throwaway
# Docker-in-Docker container, so the stack under test cannot touch other
# containers on this machine and "rebooting the host" is just restarting that
# container. --keep leaves it running afterwards for inspection and keeps its
# image cache, which makes the next run much faster.
#
# What is real: docker-compose.yaml as committed (gluetun, the six containers
# that share its network, the healer's two socket proxies, the healer and its
# script),
# using the real images. What is not: gluetun gets a made-up WireGuard key and
# never connects, so override.yaml replaces its healthcheck with a switch the
# test controls. See override.yaml and other-project.yaml.
set -euo pipefail

SANDBOX=gluetun-healer-test
SANDBOX_VOLUME=gluetun-healer-test-data
TEST_DIR=tests/gluetun-healer
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
KEEP=false
[ "${1:-}" = "--keep" ] && KEEP=true

DEPENDENTS="qbittorrent sabnzbd prowlarr radarr sonarr bazarr"
GUARDED="qbittorrent sabnzbd prowlarr radarr sonarr"   # healthcheck checks eth0
OTHER_PROJECT="other-joined other-stateful other-always-unhealthy"   # labelled
LABELLED="$DEPENDENTS $OTHER_PROJECT"
STACK_SERVICES="gluetun $DEPENDENTS docker-socket-proxy healer-read-proxy healer-write-proxy gluetun-healer"
# name=published-port/path, as reached from the Docker host
ENDPOINTS="qbittorrent=8090/ sabnzbd=8081/ prowlarr=9696/ping radarr=7878/ping sonarr=8989/ping bazarr=6767/ other-joined=6970/"

WIREGUARD_PRIVATE_KEY="$(head -c 32 /dev/urandom | base64)"
failures=0

inner() { docker exec "$SANDBOX" docker "$@"; }
compose() {
  docker exec -w /work \
    -e WIREGUARD_PRIVATE_KEY="$WIREGUARD_PRIVATE_KEY" \
    -e GLUETUN_TEST_BUMP="${GLUETUN_TEST_BUMP:-0}" \
    -e GLUETUN_HEALER_RECREATE="${GLUETUN_HEALER_RECREATE:-0}" \
    "$SANDBOX" docker compose --env-file "$TEST_DIR/test.env" -f docker-compose.yaml -f "$TEST_DIR/override.yaml" "$@"
}
other_compose() { docker exec -w /work "$SANDBOX" docker compose -f "$TEST_DIR/other-project.yaml" "$@"; }

section() { printf '\n=== %s\n' "$*"; }
pass() { printf '  PASS  %s\n' "$*"; }
fail() { printf '  FAIL  %s\n' "$*"; failures=$((failures + 1)); }
info() { printf '  ....  %s\n' "$*"; }
check() { # check <description> <command...>
  local description="$1"; shift
  if "$@" >/dev/null 2>&1; then pass "$description"; else fail "$description"; fi
}
refute() {
  local description="$1"; shift
  if "$@" >/dev/null 2>&1; then fail "$description"; else pass "$description"; fi
}
expect_equal() { # expect_equal <description> <actual> <expected>
  if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (got '$2', expected '$3')"; fi
}
quiet() { # run a command, showing its output only if it fails
  local output
  if ! output="$("$@" 2>&1)"; then
    printf '%s\n' "$output"
    return 1
  fi
}
wait_until() { # wait_until <seconds> <command...>
  local limit="$1" started=$SECONDS; shift
  until "$@" >/dev/null 2>&1; do
    [ $((SECONDS - started)) -lt "$limit" ] || return 1
    sleep 1
  done
}

health() { inner inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$1"; }
status() { inner inspect --format '{{.State.Status}}' "$1"; }
container_id() { inner inspect --format '{{.Id}}' "$1"; }
started_at() { inner inspect --format '{{.State.StartedAt}}' "$1"; }
is_health() { [ "$(health "$1")" = "$2" ]; }
is_status() { [ "$(status "$1")" = "$2" ]; }
# The network namespace a container's main process is really in, read from
# the Docker host, so it also works for images without a shell.
namespace() { docker exec "$SANDBOX" sh -c "readlink /proc/\$(docker inspect --format '{{.State.Pid}}' $1)/ns/net"; }
shares_gluetun() { is_status "$1" running && [ "$(namespace "$1")" = "$(namespace gluetun)" ]; }
endpoint_of() {
  local endpoint
  for endpoint in $ENDPOINTS; do
    if [ "${endpoint%%=*}" = "$1" ]; then echo "${endpoint#*=}"; fi
  done
}
reachable() { docker exec "$SANDBOX" wget -q -T 3 -O /dev/null "http://127.0.0.1:$(endpoint_of "$1")"; }
recovered() { # recovered <names...>: on gluetun's namespace and, if published, answering
  local name
  for name in "$@"; do
    shares_gluetun "$name" || return 1
    if [ -n "$(endpoint_of "$name")" ]; then reachable "$name" || return 1; fi
  done
}
none_reachable() {
  local endpoint
  for endpoint in $ENDPOINTS; do ! reachable "${endpoint%%=*}" || return 1; done
}
all_guarded_are() {
  local name
  for name in $GUARDED; do is_health "$name" "$1" || return 1; done
}
healer_log_since() { # healer_log_since <timestamp|all>
  if [ "$1" = all ]; then inner logs gluetun-healer 2>&1; else inner logs --since "$1" gluetun-healer 2>&1; fi
}
count_log() { healer_log_since "$1" | grep -c "$2" || true; }
logged() { [ "$(count_log "$1" "$2")" -gt 0 ]; }
# Taken from the sandbox's clock, which is the one the log timestamps use.
now_stamp() { docker exec "$SANDBOX" date -u +%Y-%m-%dT%H:%M:%SZ; }
expect_each_healed_once() { # expect_each_healed_once <since> <action> <names...>
  local since="$1" action="$2" name; shift 2
  for name in "$@"; do
    expect_equal "$name: exactly one $action" "$(count_log "$since" "HEALING: $action $name ")" 1
  done
}
expect_recovery() { # expect_recovery <seconds> <what> <names...>
  local limit="$1" what="$2"; shift 2
  if wait_until "$limit" recovered "$@"; then
    pass "$what: every one shares gluetun's namespace and every published port answers"
  else
    fail "$what: not recovered within ${limit}s"
    inner ps -a --format '{{.Names}}\t{{.Status}}' | sed 's/^/        /'
    healer_log_since 3m | tail -n 15 | sed 's/^/        /'
  fi
}
# Seconds from gluetun's current start to the healer's last completed action.
report_healing_time() { # report_healing_time <since>
  local seconds
  seconds="$(docker exec "$SANDBOX" sh -c '
    to_epoch() { date -u -D "%Y-%m-%dT%H:%M:%S" -d "$(echo "$1" | cut -c1-19)" +%s; }
    last="$(docker logs --since "$0" gluetun-healer 2>&1 | grep " DONE: " | tail -n 1 | cut -d" " -f1)"
    [ -n "$last" ] || exit 0
    echo $(( $(to_epoch "$last") - $(to_epoch "$(docker inspect --format "{{.State.StartedAt}}" gluetun)") ))
  ' "$1")"
  info "healer finished ${seconds:-?}s after gluetun started (test timing: gluetun healthy after ~2s, poll every 3s)"
}
wait_for_sandbox() { wait_until 60 docker exec "$SANDBOX" docker info; }

cleanup() {
  if [ "$KEEP" = true ]; then
    echo "Sandbox left running: docker exec -it $SANDBOX sh   (remove: docker rm -f $SANDBOX; docker volume rm $SANDBOX_VOLUME)"
  else
    docker rm -f "$SANDBOX" >/dev/null 2>&1 || true
    docker volume rm "$SANDBOX_VOLUME" >/dev/null 2>&1 || true   # image cache
  fi
}
trap cleanup EXIT

section "Unit tests for the healer's decision logic"
if quiet docker run --rm -v "$REPO_ROOT:/repo:ro" python:3.13-alpine python3 "/repo/$TEST_DIR/unit_test.py"; then
  pass "unit tests"
else
  fail "unit tests"
fi

section "Set up: start the sandbox and the stack"
docker rm -f "$SANDBOX" >/dev/null 2>&1 || true
docker volume create "$SANDBOX_VOLUME" >/dev/null
# /run is a tmpfs so that restarting the sandbox clears the daemon's runtime
# state the way a real reboot does.
docker run -d --name "$SANDBOX" --privileged --tmpfs /run -e DOCKER_TLS_CERTDIR= -v "$SANDBOX_VOLUME:/var/lib/docker" docker:27-dind >/dev/null
wait_for_sandbox
# A volume kept by an earlier --keep run holds that run's containers.
docker exec "$SANDBOX" sh -c 'docker ps -aq | xargs -r docker rm -f; docker volume prune -af; docker network prune -f' >/dev/null
docker exec "$SANDBOX" sh -c 'mkdir -p /work /srv/test/config /srv/test/downloads/incomplete /srv/test/movies /srv/test/tv /srv/test/other && chown -R 1000:1000 /srv/test'
docker cp "$REPO_ROOT/docker-compose.yaml" "$SANDBOX:/work/docker-compose.yaml"
docker cp "$REPO_ROOT/tests" "$SANDBOX:/work/tests"
# shellcheck disable=SC2086 # service names are split on purpose
quiet compose up -d --quiet-pull $STACK_SERVICES
quiet other_compose up -d --quiet-pull
info "inner Docker $(inner version --format '{{.Server.Version}}'), Compose $(docker exec "$SANDBOX" docker compose version --short)"

section "1. Baseline"
check "the five dependents with the eth0 check report healthy" wait_until 120 all_guarded_are healthy
check "bazarr reports healthy" wait_until 60 is_health bazarr healthy
# shellcheck disable=SC2086
check "every labelled container shares gluetun's namespace and answers on its published port" wait_until 60 recovered $LABELLED
check "healer reports healthy" wait_until 30 is_health gluetun-healer healthy
expect_equal "healer has done nothing" "$(count_log all HEALING)" 0

section "2. What the healer can do with its default access"
healer() { inner exec gluetun-healer "$@"; }
docker_api() { # docker_api <proxy> <method> <path>: succeeds only on a 2xx answer
  healer python3 -c 'import http.client, sys
connection = http.client.HTTPConnection(sys.argv[1], timeout=10)
connection.request(sys.argv[2], sys.argv[3])
sys.exit(0 if 200 <= connection.getresponse().status < 300 else 1)' "$@"
}
expect_equal "runs as an unprivileged user" "$(healer id -u)" 65534
refute "cannot write to its root filesystem" healer touch /healer-was-here
refute "has no route to the internet" healer wget -q -T 4 -O /dev/null http://1.1.1.1
check "read proxy: can list containers" docker_api healer-read-proxy:2375 GET /containers/json
refute "read proxy: refuses a restart" docker_api healer-read-proxy:2375 POST /containers/other-mislabelled/restart
check "write proxy: can restart a container" docker_api healer-write-proxy:2375 POST "/containers/other-mislabelled/restart?t=1"
refute "write proxy: refuses listing containers" docker_api healer-write-proxy:2375 GET /containers/json
refute "write proxy: refuses inspect" docker_api healer-write-proxy:2375 GET /containers/gluetun/json
refute "write proxy: refuses creating a container" docker_api healer-write-proxy:2375 POST /containers/create
refute "write proxy: refuses exec" docker_api healer-write-proxy:2375 POST /containers/gluetun/exec
refute "write proxy: refuses removing a container" docker_api healer-write-proxy:2375 DELETE "/containers/other-mislabelled?force=1"
refute "write proxy: refuses renaming a container" docker_api healer-write-proxy:2375 POST "/containers/other-mislabelled/rename?name=x"
refute "write proxy: refuses pulling an image" docker_api healer-write-proxy:2375 POST "/images/create?fromImage=alpine"
refute "write proxy: refuses listing volumes" docker_api healer-write-proxy:2375 GET /volumes
# The proxy matches allowed paths by prefix, so check that a path which starts
# like an allowed one cannot be used to reach another endpoint.
refute "write proxy: a path dressed up as a start does not reach create" docker_api healer-write-proxy:2375 POST "/containers/x/start/../../../containers/create?name=smuggled"
refute "write proxy: nor with the dots encoded" docker_api healer-write-proxy:2375 POST "/containers/x/start/%2e%2e/%2e%2e/%2e%2e/containers/create?name=smuggled"
refute "no container was created by those requests" inner inspect smuggled
refute "the healer cannot reach Dozzle's proxy or anything else outside its own network" healer wget -q -T 4 -O /dev/null http://docker-socket-proxy:2375/_ping
check "the container used for these checks is still there" is_status other-mislabelled running

section "3. gluetun restarts (the incident)"
since="$(now_stamp)"
unlabelled_before="$(started_at other-unlabelled)"
mislabelled_before="$(started_at other-mislabelled)"
sidecar_before="$(started_at other-sidecar)"
inner restart gluetun >/dev/null
# shellcheck disable=SC2086
expect_recovery 90 "after docker restart gluetun" $LABELLED
report_healing_time "$since"
sleep 20   # several more polls: nothing may be restarted a second time
# shellcheck disable=SC2086
expect_each_healed_once "$since" restart $LABELLED
refute "unlabelled container was left alone (still on the old namespace)" shares_gluetun other-unlabelled
expect_equal "labelled sidecar of a container that is not gluetun was not restarted" "$(started_at other-sidecar)" "$sidecar_before"
expect_equal "unlabelled container was not restarted" "$(started_at other-unlabelled)" "$unlabelled_before"
expect_equal "labelled container with its own network was not restarted" "$(started_at other-mislabelled)" "$mislabelled_before"
check "a container that is unhealthy for an unrelated reason is still unhealthy, and was restarted only once" is_health other-always-unhealthy unhealthy
check "healer reports healthy" wait_until 30 is_health gluetun-healer healthy
inner restart other-unlabelled >/dev/null   # put it back for the next sections

section "4. gluetun restarts and never becomes healthy"
since="$(now_stamp)"
inner exec gluetun touch /tmp/force-unhealthy
inner restart gluetun >/dev/null
check "published ports stop answering" wait_until 10 none_reachable
check "dependents with the eth0 check turn unhealthy" wait_until 60 all_guarded_are unhealthy
info "bazarr, whose healthcheck this branch leaves alone, reports: $(health bazarr)"
info "curl localhost inside orphaned sonarr still answers: HTTP $(inner exec sonarr curl -s -o /dev/null -w '%{http_code}' http://localhost:8989/ping || true)"
inner restart gluetun >/dev/null; sleep 5
inner restart gluetun >/dev/null   # a crash-looping gluetun must not drag dependents along
check "healer reports unhealthy once containers have waited past ALERT_AFTER_SECONDS" wait_until 90 is_health gluetun-healer unhealthy
expect_equal "healer did nothing while gluetun was unhealthy" "$(count_log "$since" HEALING)" 0
check "healer logged what it is waiting for" logged "$since" WAITING
check "ports are still dead (nothing recovered behind the gate)" none_reachable
since="$(now_stamp)"
inner exec gluetun rm /tmp/force-unhealthy
# shellcheck disable=SC2086
expect_recovery 90 "after gluetun finally turns healthy" $LABELLED
# shellcheck disable=SC2086
expect_each_healed_once "$since" restart $LABELLED
check "dependents report healthy again" wait_until 90 all_guarded_are healthy
check "healer reports healthy again" wait_until 30 is_health gluetun-healer healthy

section "5. A dependent whose start failed while gluetun was down, and one stopped on purpose"
since="$(now_stamp)"
inner stop gluetun >/dev/null
inner restart sonarr >/dev/null 2>&1 || true      # fails: nothing to join
inner stop radarr >/dev/null                      # deliberate
check "sonarr is exited after the failed restart" is_status sonarr exited
info "sonarr start error: $(inner inspect --format '{{.State.Error}}' sonarr | cut -c1-48)"
sleep 10
expect_equal "healer did nothing while gluetun was stopped" "$(count_log "$since" HEALING)" 0
check "healer counts the still-running dependents as unrecovered while gluetun is stopped" logged "$since" "WAITING: prowlarr .*gluetun is exited"
inner start gluetun >/dev/null
check "sonarr is started again, shares gluetun's namespace and answers" wait_until 60 recovered sonarr
expect_each_healed_once "$since" start sonarr
sleep 15
check "radarr, stopped on purpose, is still stopped" is_status radarr exited
expect_equal "healer never started or restarted radarr" "$(count_log "$since" "HEALING: [a-z]* radarr ")" 0
inner start radarr >/dev/null
# shellcheck disable=SC2086
expect_recovery 90 "after starting radarr by hand" $LABELLED

section "6. gluetun is replaced by a deploy; recreate switch off (the default)"
since="$(now_stamp)"
old_gluetun="$(container_id gluetun)"
# A changed setting makes Compose recreate gluetun, as a new image would.
# shellcheck disable=SC2086
GLUETUN_TEST_BUMP=1 quiet compose up -d $STACK_SERVICES
check "gluetun is a new container" test "$(container_id gluetun)" != "$old_gluetun"
# shellcheck disable=SC2086
expect_recovery 120 "this stack's dependents (recreated by Compose itself)" $DEPENDENTS
expect_equal "healer did not touch this stack's dependents" "$(healer_log_since "$since" | grep -cE "HEALING: [a-z]+ (${DEPENDENTS// /|}) " || true)" 0
check "healer says the other project's containers need recreating, and how to allow it" wait_until 30 logged "$since" "BLOCKED: other-joined .*GLUETUN_HEALER_RECREATE=1"
expect_equal "healer did not restart them (a restart would leave them exited)" "$(count_log "$since" "HEALING: [a-z]* other-")" 0
refute "the other project's container is unreachable" reachable other-joined
check "healer reports unhealthy, so the stuck containers are visible" wait_until 90 is_health gluetun-healer unhealthy

section "7. Same situation with GLUETUN_HEALER_RECREATE=1"
inner exec other-stateful sh -c 'echo kept > /data-anonymous/marker; echo kept > /data-named/marker; echo kept > /data-bound/marker'
anonymous_volume() { inner inspect --format '{{range .Mounts}}{{if eq .Destination "/data-anonymous"}}{{.Name}}{{end}}{{end}}' other-stateful; }
anonymous_before="$(anonymous_volume)"
unlabelled_before="$(container_id other-unlabelled)"
sidecar_id_before="$(container_id other-sidecar)"
since="$(now_stamp)"
# shellcheck disable=SC2086
GLUETUN_TEST_BUMP=1 GLUETUN_HEALER_RECREATE=1 quiet compose up -d $STACK_SERVICES
check "write proxy now passes every /containers call (the cost of the switch)" wait_until 30 docker_api healer-write-proxy:2375 GET /containers/json
# shellcheck disable=SC2086
expect_recovery 120 "after the healer recreated the other project's containers" $LABELLED
# shellcheck disable=SC2086
expect_each_healed_once "$since" recreate $OTHER_PROJECT
expect_equal "recreated container kept its environment" "$(inner exec other-stateful printenv MARKER)" kept
expect_equal "kept its anonymous volume" "$(anonymous_volume)" "$anonymous_before"
expect_equal "kept the data in all three mounts" "$(inner exec other-stateful cat /data-anonymous/marker /data-named/marker /data-bound/marker | tr '\n' ' ')" "kept kept kept "
expect_equal "kept its compose project label" "$(inner inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' other-stateful)" otherstack
expect_equal "kept its restart policy" "$(inner inspect --format '{{.HostConfig.RestartPolicy.Name}}' other-stateful)" unless-stopped
expect_equal "kept its init setting" "$(inner inspect --format '{{.HostConfig.Init}}' other-stateful)" true
expect_equal "left no parked copies behind" "$(inner ps -a --format '{{.Names}}' | grep -c replaced-by-gluetun-healer || true)" 0
expect_equal "unlabelled container was not recreated" "$(container_id other-unlabelled)" "$unlabelled_before"
expect_equal "labelled sidecar of a container that is not gluetun was not recreated" "$(container_id other-sidecar)" "$sidecar_id_before"
check "a container that is unhealthy for an unrelated reason is running again and still unhealthy" wait_until 30 is_health other-always-unhealthy unhealthy
stateful_before="$(container_id other-stateful)"
quiet other_compose up -d
expect_equal "its own project's Compose still accepts the recreated container as current" "$(container_id other-stateful)" "$stateful_before"
check "healer reports healthy" wait_until 30 is_health gluetun-healer healthy
sleep 15
# shellcheck disable=SC2086
expect_each_healed_once "$since" recreate $OTHER_PROJECT

section "8. Every container force-recreated (Portainer's manual redeploy), switch on"
quiet other_compose up -d --force-recreate unlabelled   # back onto the current gluetun
since="$(now_stamp)"
# shellcheck disable=SC2086
GLUETUN_TEST_BUMP=1 GLUETUN_HEALER_RECREATE=1 quiet compose up -d --force-recreate $STACK_SERVICES
# shellcheck disable=SC2086
expect_recovery 180 "after a forced recreate of the whole stack" $LABELLED
# shellcheck disable=SC2086
expect_each_healed_once "$since" recreate $OTHER_PROJECT
expect_equal "data survived a second recreate" "$(inner exec other-stateful cat /data-anonymous/marker)" kept

section "9. Host reboot (clean daemon stop, then a hard kill)"
for kind in clean hard; do
  if [ "$kind" = clean ]; then docker stop -t 30 "$SANDBOX" >/dev/null; else docker kill "$SANDBOX" >/dev/null; fi
  docker start "$SANDBOX" >/dev/null
  wait_for_sandbox
  since="$(now_stamp)"
  # shellcheck disable=SC2086
  expect_recovery 180 "after a $kind reboot" $LABELLED
  check "dependents report healthy" wait_until 120 all_guarded_are healthy
  check "healer reports healthy" wait_until 60 is_health gluetun-healer healthy
  info "healer actions after the $kind reboot: $(count_log "$since" HEALING)"
done

section "Result"
if [ "$failures" -eq 0 ]; then
  echo "All checks passed."
else
  echo "$failures check(s) failed."
  exit 1
fi
