#!/bin/bash
# Tests /kill/<svc-name> through NGINX, automatic restart, and the 3:1 load balancing.
# Run from the project folder against the running stack:  bash tests/test_restart.sh
# Sends no API key, so nothing is created or deleted.

BASE="${1:-http://localhost}"
failures=0

code() { curl -s -o /dev/null -w "%{http_code}" "$@"; }

check() {   # check <name> <got> <expected>
    if [ "$2" = "$3" ]; then
        echo "PASS  $1 -> $2"
    else
        echo "FAIL  $1 -> $2 (expected $3)"
        failures=$((failures + 1))
    fi
}

restarts() { docker inspect -f '{{.RestartCount}}' "$(docker compose ps -q "$1")"; }
ip_of()    { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$(docker compose ps -q "$1")"; }
ips()      { for s in register trainer schedule schedule2; do printf "%s=%s " "$s" "$(ip_of $s)"; done; echo; }

wait_until() {   # wait_until <expected-status> <curl args...>: up to 30s
    local expected="$1"; shift
    for _ in $(seq 1 60); do
        [ "$(code "$@")" = "$expected" ] && return 0
        sleep 0.5
    done
    return 1
}

all_up() {
    wait_until 400 -X POST -H "Content-Type: application/json" -d '{}' "$BASE/register" &&
    wait_until 401 "$BASE/trainers/1/appts" &&
    wait_until 200 "$BASE/exercises"
}

split() {   # sends 40 GETs through NGINX and prints "<schedule count> <schedule2 count>"
    local tag="lb$RANDOM$RANDOM" start a b
    start=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    sleep 1
    for i in $(seq 1 40); do curl -s -o /dev/null "$BASE/exercises?$tag=$i"; done
    sleep 1
    a=$(docker compose logs --no-log-prefix --since "$start" schedule 2>&1 | grep -c "$tag=")
    b=$(docker compose logs --no-log-prefix --since "$start" schedule2 2>&1 | grep -c "$tag=")
    echo "$a $b"
}

echo "---- before"
all_up; check "all services reachable through NGINX" $? 0
check "40 requests split schedule/schedule2" "$(split)" "30 10"
echo "IPs: $(ips)"

for round in 1 2 3; do
    echo "---- round $round: kill everything through NGINX"
    before="$(restarts register) $(restarts trainer) $(restarts schedule) $(restarts schedule2)"
    check "GET /kill/register" "$(code "$BASE/kill/register")" 502
    check "GET /kill/trainer" "$(code "$BASE/kill/trainer")" 502
    check "GET /kill/schedule (1st)" "$(code "$BASE/kill/schedule")" 502
    check "GET /kill/schedule (2nd)" "$(code "$BASE/kill/schedule")" 502
    all_up; check "all services back through NGINX" $? 0
    after="$(restarts register) $(restarts trainer) $(restarts schedule) $(restarts schedule2)"
    expected=$(echo "$before" | awk '{print $1+1, $2+1, $3+1, $4+1}')
    check "each container restarted once (register trainer schedule schedule2)" "$after" "$expected"
    echo "IPs: $(ips)"
    # NGINX skips a crashed server for 10s (fail_timeout), then gives it its weight back
    # gradually over its next few requests. Wait, warm up, and only then measure.
    sleep 12
    for i in $(seq 1 8); do curl -s -o /dev/null "$BASE/exercises"; done
    check "40 requests split schedule/schedule2" "$(split)" "30 10"
done

echo
echo "$failures failure(s)"
[ "$failures" -eq 0 ]
