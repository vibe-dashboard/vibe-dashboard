#!/usr/bin/env bash
set -euo pipefail

service="${VKVD_COMPOSE_SERVICE:-code-vibe}"
timeout_seconds="${VKVD_DOCKER_TIMEOUT_SECONDS:-120}"
restart_cycles="${VKVD_RESTART_CYCLES:-0}"
if ! [[ "$restart_cycles" =~ ^[0-9]+$ ]]; then
  echo "VKVD_RESTART_CYCLES must be a nonnegative integer." >&2
  exit 1
fi
if ! [[ "$timeout_seconds" =~ ^[1-9][0-9]*$ ]]; then
  echo "VKVD_DOCKER_TIMEOUT_SECONDS must be a positive integer." >&2
  exit 1
fi

compose() {
  VKVD_CONTAINER_RUNTIME=sysbox-runc docker compose "$@"
}

inner() {
  compose exec -T --user vkuser "$service" \
    docker --host=unix:///var/run/docker.sock "$@"
}

wait_for_docker() {
  local deadline=$((SECONDS + timeout_seconds))
  until compose exec -T --user vkuser "$service" \
    timeout 8s docker --host=unix:///var/run/docker.sock info >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "Inner Docker did not become ready within ${timeout_seconds}s." >&2
      compose logs "$service" >&2
      return 1
    fi
    sleep 2
  done
}

wait_for_health() {
  local deadline=$((SECONDS + timeout_seconds))
  until compose exec -T "$service" /usr/local/bin/vkvd-healthcheck.sh >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "Workspace did not become healthy within ${timeout_seconds}s." >&2
      compose logs "$service" >&2
      return 1
    fi
    sleep 2
  done
}

wait_for_workload() {
  local deadline=$((SECONDS + timeout_seconds))
  until [ "$(inner inspect --format '{{.State.Running}}' "$workload" 2>/dev/null)" = true ] &&
    inner exec "$workload" test -f /data/ready >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "Existing inner workload did not recover within ${timeout_seconds}s." >&2
      inner logs "$workload" >&2 || true
      return 1
    fi
    sleep 2
  done
}

if ! docker info --format '{{json .Runtimes}}' | grep -q '"sysbox-runc"'; then
  echo "sysbox-runc is not registered in the active Docker context." >&2
  echo "Run ./scripts/setup-sysbox.sh first." >&2
  exit 1
fi

compose up -d "$service"

wait_for_docker
wait_for_health

compose exec -T --user vkuser "$service" \
  docker --host=unix:///var/run/docker.sock run --rm alpine:3.20 true

# Opt-in: this deliberately interrupts the selected service. Run against an
# isolated test deployment, never the live workspace.
if [ "$restart_cycles" -gt 0 ]; then
  marker="vkvd-restart-smoke-$(date +%s)-$$"
  workload="$marker-workload"
  volume="$marker-data"
  cleanup() {
    local result=$?
    trap - EXIT
    # Bound cleanup, including when a failed stop left the workspace down.
    timeout 20s env VKVD_CONTAINER_RUNTIME=sysbox-runc docker compose exec -T --user vkuser "$service" \
      docker --host=unix:///var/run/docker.sock rm -f "$workload" >/dev/null 2>&1 || \
      echo "Cleanup: remove inner container $workload when Docker is available." >&2
    timeout 20s env VKVD_CONTAINER_RUNTIME=sysbox-runc docker compose exec -T --user vkuser "$service" \
      docker --host=unix:///var/run/docker.sock volume rm "$volume" >/dev/null 2>&1 || \
      echo "Cleanup: remove inner volume $volume when Docker is available." >&2
    exit "$result"
  }
  trap cleanup EXIT
  compose exec -T "$service" sh -c 'test "$(stat -f -c %T /run)" = tmpfs'
  inner volume create "$volume" >/dev/null
  inner run --rm --volume "$volume:/data" alpine:3.20 \
    sh -c 'printf "%s\n" "$1" > /data/marker' sh "$marker"
  workload_id=$(inner run -d --name "$workload" --restart=unless-stopped --volume "$volume:/data" alpine:3.20 \
    sh -c 'trap "touch /data/graceful-stop; exit 0" TERM INT; touch /data/ready; while :; do sleep 1 & wait $!; done')
  for ((cycle = 1; cycle <= restart_cycles; cycle++)); do
    wait_for_workload
    inner exec "$workload" rm -f /data/graceful-stop /data/ready
    compose exec -T "$service" touch "/run/$marker"
    if ((cycle % 2 == 1)); then
      compose kill -s SIGKILL "$service"
      compose start "$service"
    else
      # Separate stop/start to examine shutdown before a new daemon starts.
      # A successful restart alone could hide an outer timeout/SIGKILL.
      outer_id=$(compose ps -q "$service")
      stopped_since=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
      compose stop "$service"
      test "$(docker inspect --format '{{.State.ExitCode}} {{.State.OOMKilled}}' "$outer_id")" = '0 false'
      shutdown_logs=$(compose logs --since "$stopped_since" "$service")
      if ! grep -q 'Daemon shutdown complete' <<< "$shutdown_logs"; then
        echo "Docker did not report a completed graceful shutdown." >&2
        printf '%s\n' "$shutdown_logs" >&2
        exit 1
      fi
      if grep -q 'killing.*dockerd.*SIGKILL' <<< "$shutdown_logs"; then
        echo "Supervisor forcibly killed Docker during graceful shutdown." >&2
        exit 1
      fi
      compose start "$service"
    fi
    wait_for_docker
    wait_for_health
    wait_for_workload
    compose exec -T "$service" test ! -e "/run/$marker"
    test "$(inner inspect --format '{{.Id}}' "$workload")" = "$workload_id"
    test "$(inner run --rm --volume "$volume:/data:ro" alpine:3.20 cat /data/marker)" = "$marker"
    if ((cycle % 2 == 0)); then
      inner exec "$workload" test -f /data/graceful-stop
    fi
    inner run --rm alpine:3.20 true
  done
fi

echo "Sysbox Docker-in-Docker smoke passed (${restart_cycles} restart cycles)"
