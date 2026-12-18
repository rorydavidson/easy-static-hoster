#!/bin/sh
# Update a running deployment to the latest main: code and templates from
# git, images from Docker Hub, then restart what needs it and check that
# requests reach the right container.
#
# Run it from the checkout the stack was started from. It uses the same
# compose files as your plain `docker compose` commands, so if you run with
# overlays put them in .env, for example:
#   COMPOSE_FILE=docker-compose.yml:docker-compose.oidc.yml
#
# Usage: ./update.sh           update, then check
#        ./update.sh --check   check only
set -eu

cd "$(dirname "$0")"

if [ "${1:-}" != "--check" ]; then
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
fi

problems=0
ok()      { echo "ok    $1"; }
problem() { echo "FIX   $1"; problems=$((problems + 1)); }

version=$(docker compose exec -T generator printenv APP_VERSION 2>/dev/null || echo unknown)
echo "Running EasyHoster version: $version"
echo "(the same version is shown in the footer of the index and the sign-in page)"
echo

config=$(docker compose config 2>/dev/null || true)
oidc=no
echo "$config" | grep -q '^  oauth2-proxy:' && oidc=yes

if [ "$oidc" = yes ]; then
    # Since per-folder access (PR #6) nginx is the front door and asks
    # oauth2-proxy itself. A setup where traffic reaches oauth2-proxy first
    # (the older layout) puts the sign-in page in front of everything:
    # public folders, /api/public, the branding images.
    o2p=$(echo "$config" | awk '/^  oauth2-proxy:/{f=1;next} /^  [a-z]/{f=0} f')
    if echo "$o2p" | grep -q -- '--upstream=static://202'; then
        ok "oauth2-proxy runs behind nginx (upstream static://202)"
    else
        problem "oauth2-proxy proxies to an upstream itself: an old compose file or a
      docker-compose.override.yml still makes it the front door. Use the
      current docker-compose.oidc.yml unchanged."
    fi
    if echo "$o2p" | grep -qE '^    ports:|published:'; then
        problem "oauth2-proxy publishes a port. Only nginx should; remove the ports from
      oauth2-proxy and point your reverse proxy at nginx."
    else
        ok "oauth2-proxy publishes no port"
    fi
    if echo "$o2p" | grep -q 'VIRTUAL_HOST'; then
        problem "oauth2-proxy has VIRTUAL_HOST, so nginx-proxy routes visitors to it.
      Only nginx should have it (docker-compose.oidc-nginx-proxy.yml)."
    else
        ok "oauth2-proxy has no VIRTUAL_HOST"
    fi

    # An old container from an earlier project name can still be running
    # with the same VIRTUAL_HOST; nginx-proxy then sends some or all
    # visitors to it.
    vhost=$(docker compose exec -T nginx printenv VIRTUAL_HOST 2>/dev/null || true)
    if [ -n "$vhost" ]; then
        ours=$(docker compose ps -q nginx)
        for id in $(docker ps -q); do
            case "$ours" in "$id"*) continue ;; esac
            if docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$id" \
                    | grep -qx "VIRTUAL_HOST=$vhost"; then
                problem "container $(docker inspect -f '{{.Name}}' "$id" | tr -d /) also has
      VIRTUAL_HOST=$vhost, so nginx-proxy sends visitors to it too. Stop
      and remove it: docker rm -f $(docker inspect -f '{{.Name}}' "$id" | tr -d /)"
            fi
        done
    fi

    # nginx itself must answer /api/public with JSON, without sign-in
    body=$(docker compose exec -T nginx wget -qO- http://127.0.0.1:8080/api/public 2>/dev/null || true)
    case "$body" in
        '{'*) ok "nginx answers /api/public with the public folder list" ;;
        *)    problem "nginx does not answer /api/public with JSON. Pull and recreate it:
      docker compose pull nginx generator && docker compose up -d" ;;
    esac
fi

echo
if [ "$problems" -eq 0 ]; then
    echo "All checks passed. If visitors still see something different, compare with"
    echo "  curl -s https://<your-host>/api/public"
    echo "which must print the same JSON; if it prints the sign-in page, whatever is in"
    echo "front of this stack (reverse proxy, tunnel, load balancer) routes to the"
    echo "wrong container or port: it must go to nginx (port \${PORT:-4180} on the host)."
else
    echo "$problems problem(s) found; see FIX above."
    exit 1
fi
