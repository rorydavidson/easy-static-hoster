#!/bin/sh
# Update a running deployment to the latest main: code and templates from
# git, images from Docker Hub, then restart what needs it.
#
# Run it from the checkout the stack was started from. It uses the same
# compose files as your plain `docker compose` commands, so if you run with
# overlays put them in .env, for example:
#   COMPOSE_FILE=docker-compose.yml:docker-compose.oidc.yml
#
# Usage: ./update.sh
set -eu

cd "$(dirname "$0")"

git pull --ff-only
docker compose pull
docker compose up -d --remove-orphans

# oauth2-proxy reads the sign-in page template (oauth2-proxy/sign_in.html,
# mounted from this checkout) only when it starts, and `up -d` does not
# recreate it when nothing but the template changed. Without this restart
# the old sign-in page, without newer features, keeps being served.
if docker compose ps --services --status running | grep -qx oauth2-proxy; then
    docker compose restart oauth2-proxy
fi

version=$(docker compose exec -T generator printenv APP_VERSION 2>/dev/null || echo unknown)
echo "Updated. Running EasyHoster version: $version"
echo "The same version should appear in the footer of the index and the sign-in page."
