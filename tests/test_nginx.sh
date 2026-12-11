#!/bin/bash
# Tests NGINX routing on host port 80: which requests are forwarded and which get 403.
# Run against the running stack:  bash tests/test_nginx.sh
# Sends no API key, so nothing is created or deleted: a forwarded request is answered by
# the service (200/400/401), a rejected one by NGINX (403).

BASE="${1:-http://localhost}"
failures=0

check() {   # check <expected-status> <method> <path> [body]
    local expected="$1" method="$2" path="$3" body="$4" got
    if [ -n "$body" ]; then
        got=$(curl -s -o /dev/null -w "%{http_code}" -X "$method" -H "Content-Type: application/json" -d "$body" "$BASE$path")
    else
        got=$(curl -s -o /dev/null -w "%{http_code}" -X "$method" "$BASE$path")
    fi
    if [ "$got" = "$expected" ]; then
        echo "PASS  $method $path -> $got"
    else
        echo "FAIL  $method $path -> $got (expected $expected)"
        failures=$((failures + 1))
    fi
}

echo "---- forwarded"
check 400 POST   /register '{}'
check 200 GET    /exercises
check 200 GET    "/exercises?type=strength"
check 404 GET    /exercises/nope9
check 401 POST   /schedule/1/abc1 '{"date": "01/12/2026"}'
check 401 GET    /schedule/1/appts/1
check 401 PUT    /schedule/1/appts/1 '{"date": "01/12/2026"}'
check 401 DELETE /schedule/1/appts/1
check 401 POST   /trainers '{"name": "x", "user-id": 1, "not-avail": []}'
check 401 GET    /trainers/1/appts

echo "---- rejected by NGINX"
check 403 GET    /register
check 403 POST   /validate/0 '{"API-key": "x"}'
check 403 POST   /exercises '{"name": "x"}'
check 403 DELETE /exercises/abc1
check 403 PUT    /exercises/abc1 '{}'
check 403 GET    /schedule
check 403 GET    /schedule/1/abc1
check 403 PUT    /schedule/1/abc1 '{}'
check 403 POST   /schedule/1/appts/1 '{}'
check 403 GET    /trainers
check 403 GET    /trainers/avail-dates
check 403 POST   /trainers/1/appts '{"date": "01/12/2026"}'
check 403 PUT    /trainers/1/appts '{"add-date": "01/12/2026", "remove-date": null}'
check 403 POST   /kill/register
check 403 GET    /kill/nginx
check 403 GET    /
check 403 GET    /nope

echo
echo "$failures failure(s)"
[ "$failures" -eq 0 ]
