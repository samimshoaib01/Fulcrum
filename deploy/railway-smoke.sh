#!/bin/sh
set -eu

docker build --file Dockerfile.railway --tag fulcrum-railway:ci .
postgres=$(docker compose ps -q postgres)
network=$(docker inspect --format '{{range $name, $net := .NetworkSettings.Networks}}{{$name}}{{end}}' "$postgres")
container=$(docker run -d --rm --network "$network" -p 127.0.0.1::8000 \
    -e FULCRUM_DATABASE_URL=postgresql+psycopg://fulcrum@postgres:5432/fulcrum \
    -e FULCRUM_DATABASE_PASSWORD=fulcrum-dev \
    -e FULCRUM_REDIS_URL=redis://redis:6379/0 \
    -e FULCRUM_GEMINI_API_KEY=ci-invalid-key \
    -e FULCRUM_GROQ_API_KEY=ci-invalid-key \
    -e FULCRUM_OPENROUTER_API_KEY=ci-invalid-key fulcrum-railway:ci)
cleanup() {
    status=$?
    if [ "$status" -ne 0 ]; then
        docker logs "$container" || true
    fi
    docker rm -f "$container" >/dev/null 2>&1 || true
}
trap cleanup EXIT
addr=$(docker port "$container" 8000/tcp)
url="http://$addr"
curl --fail --retry 15 --retry-all-errors --retry-delay 1 --silent --show-error "$url/health" | grep -F '"redis":"ok"'
html=$(curl --fail --silent --show-error "$url/")
printf '%s\n' "$html" | grep -F Fulcrum
asset=$(printf '%s\n' "$html" | sed -n 's/.*src="\(\/assets\/[^"]*\.js\)".*/\1/p' | head -1)
test -n "$asset"
curl --fail --silent "$url$asset" >/dev/null
curl --fail --silent "$url/theme.js" | grep -F fulcrum.theme
curl --fail --silent --dump-header - --output /dev/null "$url/health" | grep -i "^strict-transport-security:"
for path in /docs /redoc /openapi.json /metrics; do
    test "$(curl --silent --output /dev/null --write-out '%{http_code}' "$url$path")" = 404
done
test "$(curl --silent --output /dev/null --write-out '%{http_code}' "$url/auth/workspaces")" = 401
