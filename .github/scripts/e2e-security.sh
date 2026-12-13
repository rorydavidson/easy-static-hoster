#!/bin/sh
# End-to-end security suite: starts the stack in OIDC mode against a
# throwaway Keycloak (e2e/) and proves that private, group-restricted, admin
# and config files cannot be fetched anonymously or by the wrong users.
#
# Usage: .github/scripts/e2e-security.sh [pytest args...]
#        (after building the nginx and generator images, as in CI)
set -eu

cd "$(dirname "$0")/../.."

PROJECT="eh-e2e-$$"
CONTENT_DIR=$(mktemp -d)
# mktemp makes it 0700; nginx runs as a different uid and must traverse it
chmod 755 "$CONTENT_DIR"

export CONTENT_DIR
export SITE_TITLE="E2E Security"
export PORT="${E2E_PORT:-18443}"
export OIDC_ISSUER_URL="http://keycloak:8080/realms/easyhoster"
export OIDC_CLIENT_ID="easyhoster"
export OIDC_CLIENT_SECRET="easyhoster-e2e-client-secret"   # matches e2e/keycloak/realm.json
export OIDC_ALLOWED_GROUP="easyhoster-users"
export OIDC_ADMIN_GROUP="easyhoster-admins"
# Fresh secrets per run
COOKIE_SECRET=$(openssl rand -hex 16)
GENERATOR_TOKEN=$(openssl rand -hex 32)
export COOKIE_SECRET GENERATOR_TOKEN

compose() {
    docker compose -p "$PROJECT" -f docker-compose.yml -f docker-compose.oidc.yml \
        -f e2e/docker-compose.e2e.yml "$@"
}

cleanup() {
    status=$?
    if [ "$status" -ne 0 ]; then
        echo "--- container logs ---"
        compose logs --no-color --tail 80 nginx generator oauth2-proxy 2>/dev/null || true
    fi
    compose --profile test down -v >/dev/null 2>&1 || true
    # The generator chowns the content dir to uid 1000, so remove it from a container
    docker run --rm -v "$CONTENT_DIR:/c" alpine:3 sh -c 'rm -rf /c/* /c/.[!.]*' >/dev/null 2>&1 || true
    rmdir "$CONTENT_DIR" 2>/dev/null || true
    exit "$status"
}
trap cleanup EXIT

compose --profile test build runner
compose up -d --no-build --wait --wait-timeout 300
compose --profile test run --rm runner "$@"
