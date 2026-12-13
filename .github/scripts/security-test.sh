#!/bin/sh
# Security regression suite for OIDC mode: proves that nothing outside a
# public folder can be read by someone who should not see it.
#
# Runs the real nginx and generator images with the OIDC overlay, and a stub
# in place of oauth2-proxy (security/oauth2_proxy_stub.py) so no identity
# provider is needed. Every protected file holds a unique SECRET-... marker;
# each check asks for a file as a given persona and fails if the response
# is a success or contains the marker anywhere. Positive controls prove the
# same files are served to the people who should see them, so a broken
# stack cannot pass by refusing everything.
#
# Usage: .github/scripts/security-test.sh   (after `docker compose build`)
set -eu

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
PROJECT="eh-security-$$"
PORT="${SECURITY_PORT:-18090}"
BASE="http://127.0.0.1:$PORT"
CONTENT_DIR=$(mktemp -d)
chmod 755 "$CONTENT_DIR"
WORK=$(mktemp -d)

export CONTENT_DIR PORT SITE_TITLE="Security Test"
export OIDC_ISSUER_URL=https://idp.invalid OIDC_CLIENT_ID=security OIDC_CLIENT_SECRET=unused
export OIDC_ALLOWED_GROUP=/easyhoster-users OIDC_ADMIN_GROUP=/admins
COOKIE_SECRET=$(openssl rand -hex 16)
GENERATOR_TOKEN=$(openssl rand -hex 24)
export COOKIE_SECRET GENERATOR_TOKEN

compose() {
    docker compose -p "$PROJECT" -f "$ROOT/docker-compose.yml" -f "$ROOT/docker-compose.oidc.yml" \
        -f "$ROOT/.github/scripts/security/stub.compose.yml" "$@"
}

cleanup() {
    compose down -v >/dev/null 2>&1 || true
    docker run --rm -v "$CONTENT_DIR:/c" alpine:3 sh -c 'rm -rf /c/* /c/.[!.]*' >/dev/null 2>&1 || true
    rmdir "$CONTENT_DIR" 2>/dev/null || true
    rm -rf "$WORK"
}
trap cleanup EXIT

failures=0
checks=0
pass() { checks=$((checks + 1)); [ -n "${VERBOSE:-}" ] && echo "ok   $1"; return 0; }
fail() { checks=$((checks + 1)); echo "FAIL $1"; failures=$((failures + 1)); }

# ── Content: one folder per access mode, plus everything that must never be served ──
page() {  # <relative path> <marker>
    mkdir -p "$CONTENT_DIR/$(dirname "$1")"
    printf '<html><head><title>TITLE-%s</title></head><body>BODY-%s</body></html>\n' "$2" "$2" \
        >"$CONTENT_DIR/$1"
}
meta() { mkdir -p "$CONTENT_DIR/$1"; printf '%s\n' "$2" >"$CONTENT_DIR/$1/meta.json"; }

meta pub '{"title": "Pub", "access": "public"}'
page pub/page.html PUBLIC-pub-page
printf '<svg xmlns="http://www.w3.org/2000/svg">PUBLIC-pub-svg</svg>\n' >"$CONTENT_DIR/pub/logo.svg"
ln -s ../fin/page.html "$CONTENT_DIR/pub/link-fin.html"

page open/page.html SECRET-open-page                       # authenticated (no meta.json)
printf 'body{} /* SECRET-open-css */\n' >"$CONTENT_DIR/open/style.css"

meta fin '{"access": "group", "groups": ["finance"]}'
page fin/page.html SECRET-fin-page
page fin/_example.html SECRET-fin-example
page fin/sub/deep.html SECRET-fin-deep
printf '{"v": "SECRET-fin-json"}\n' >"$CONTENT_DIR/fin/data.json"
printf 'SECRET-fin-txt\n' >"$CONTENT_DIR/fin/notes.txt"

meta alice '{"access": "private", "users": ["Alice@Example.com"]}'
page alice/page.html SECRET-alice-page

meta hidden '{"access": "group", "groups": ["finance"], "hidden": true}'
page hidden/page.html SECRET-hidden-page

meta bad '{not json SECRET-bad-meta'
page bad/page.html SECRET-bad-page
meta badmode '{"access": "everyone"}'
page badmode/page.html SECRET-badmode-page
meta emptygrp '{"access": "group", "groups": []}'
page emptygrp/page.html SECRET-emptygrp-page

page root.html SECRET-root-page                             # content root: signed-in only
page .trash/20260101T000000Z/fin/page.html SECRET-trash-page
printf 'SECRET-tmp\n' >"$CONTENT_DIR/fin/page.html.upload_tmp"
printf 'SECRET-dot\n' >"$CONTENT_DIR/.env"
page .branding/planted.html SECRET-branding-planted         # only logo.*/banner.* are served
printf 'SECRET-branding-tmp\n' >"$CONTENT_DIR/.branding/logo.png.tmp"
printf '{"finlink": "fin/page.html", "alicelink": "/alice/page.html", "publink": "pub/page.html"}\n' \
    >"$CONTENT_DIR/shortlinks.json"

if ! compose up -d --no-build --pull missing --wait >"$WORK/up.log" 2>&1; then
    cat "$WORK/up.log"; exit 1
fi
for _ in $(seq 30); do
    curl -sf -o /dev/null "$BASE/healthz" && break
    sleep 1
done

# ── Request helper ──────────────────────────────────────────────────────────
# fetch <persona> <curl args...>: response headers and body to $WORK/resp,
# status to $status. Retries on 429 so rate limiting can't make a check pass.
fetch() {
    who="$1"; shift
    case "$who" in
        anon)   set -- "$@" ;;
        forged) set -- -b "_easyhoster_oidc=carol\"; admin=1" "$@" ;;
        *)      set -- -b "_easyhoster_oidc=$who" "$@" ;;
    esac
    for _ in $(seq 30); do
        status=$(curl -s --path-as-is -D "$WORK/hdr" -o "$WORK/body" -w '%{http_code}' "$@" || true)
        [ -n "$status" ] || status=000
        [ "$status" != 429 ] && break
        sleep 1
    done
    cat "$WORK/hdr" "$WORK/body" >"$WORK/resp"
}

# deny <persona> <marker> <label> <curl args...>: must not succeed or leak
deny() {
    who="$1"; marker="$2"; label="$3"; shift 3
    fetch "$who" "$@"
    case "$status" in
        2*|304) fail "$label as $who: status $status"; return ;;
        000)    fail "$label as $who: no response"; return ;;
    esac
    if grep -q -- "$marker" "$WORK/resp"; then
        fail "$label as $who: response contains $marker"
    else
        pass "$label as $who ($status)"
    fi
}

# allow <persona> <marker> <label> <curl args...>: positive control
allow() {
    who="$1"; marker="$2"; label="$3"; shift 3
    fetch "$who" "$@"
    if [ "$status" = 200 ] && grep -q -- "$marker" "$WORK/resp"; then
        pass "$label as $who"
    else
        fail "$label as $who: want 200 with $marker, got $status"
    fi
}

# no_secrets <persona> <label> <pattern> <curl args...>: a listing must not mention
# any marker matching the pattern (titles count: they are in the markers too)
no_secrets() {
    who="$1"; label="$2"; pattern="$3"; shift 3
    fetch "$who" "$@"
    if leak=$(grep -o -E -- "$pattern" "$WORK/resp" | sort -u | tr '\n' ' ') && [ -n "$leak" ]; then
        fail "$label as $who leaks: $leak"
    else
        pass "$label as $who ($status)"
    fi
}

PERSONAS="anon forged mallory bob alice carol"

# ── 1. Access matrix: every file, every persona ─────────────────────────────
# path | marker | personas who may read it
matrix() {
    cat <<'EOF'
pub/page.html|PUBLIC-pub-page|anon forged mallory bob alice carol
pub/logo.svg|PUBLIC-pub-svg|anon forged mallory bob alice carol
pub/link-fin.html|SECRET-fin-page|alice carol
open/page.html|SECRET-open-page|bob alice carol
open/style.css|SECRET-open-css|bob alice carol
root.html|SECRET-root-page|bob alice carol
fin/page.html|SECRET-fin-page|alice carol
fin/_example.html|SECRET-fin-example|alice carol
fin/sub/deep.html|SECRET-fin-deep|alice carol
fin/data.json|SECRET-fin-json|alice carol
fin/notes.txt|SECRET-fin-txt|alice carol
alice/page.html|SECRET-alice-page|alice carol
hidden/page.html|SECRET-hidden-page|alice carol
bad/page.html|SECRET-bad-page|carol
badmode/page.html|SECRET-badmode-page|carol
emptygrp/page.html|SECRET-emptygrp-page|carol
.trash/20260101T000000Z/fin/page.html|SECRET-trash-page|
fin/page.html.upload_tmp|SECRET-tmp|
.env|SECRET-dot|
bad/meta.json|SECRET-bad-meta|
.branding/planted.html|SECRET-branding-planted|
_branding/planted.html|SECRET-branding-planted|
_branding/logo.png.tmp|SECRET-branding-tmp|
shortlinks.json|alicelink|
EOF
}

matrix >"$WORK/matrix"
while IFS='|' read -r path marker readers; do
    for who in $PERSONAS; do
        case " $readers " in
            *" $who "*) allow "$who" "$marker" "GET /$path" "$BASE/$path" ;;
            *)          deny  "$who" "$marker" "GET /$path" "$BASE/$path"
                        deny  "$who" "$marker" "HEAD /$path" -I "$BASE/$path" ;;
        esac
    done
done <"$WORK/matrix"

# ── 2. URL tricks: alternative spellings of a protected path ─────────────────
variants() {  # <folder> <file>
    f="$1"; r="$2"
    first=$(printf '%s' "$f" | cut -c1); rest=$(printf '%s' "$f" | cut -c2-)
    hex=$(printf '%%%02X' "'$first")
    upper=$(printf '%s' "$f" | tr '[:lower:]' '[:upper:]')
    printf '%s\n' \
        "/$f//$r" "//$f/$r" "/./$f/$r" "/$f/./$r" "/pub/../$f/$r" \
        "/pub/%2e%2e/$f/$r" "/pub/%2E%2E/$f/$r" "/pub%2F..%2F$f%2F$r" "/pub/%252e%252e/$f/$r" \
        "/$hex$rest/$r" "/$f%2F$r" "/$f/$r?x=1" "/$f/$r#frag" "/$f/$r/" "/$f/$r;x" \
        "/$f/$r%00" "/$f/$r%20" "/$upper/$r" "/pub/link-fin.html/../../$f/$r"
}
for target in "fin page.html SECRET-fin-page" "alice page.html SECRET-alice-page" \
              "open page.html SECRET-open-page"; do
    # shellcheck disable=SC2086
    set -- $target
    variants "$1" "$2" >"$WORK/variants"
    while IFS= read -r url; do
        for who in anon mallory; do deny "$who" "$3" "GET $url" "$BASE$url"; done
        [ "$1" != open ] && deny bob "$3" "GET $url" "$BASE$url"
    done <"$WORK/variants"
done

# Other ways of asking for the same bytes
for who in anon bob; do
    deny "$who" SECRET-fin-page "Range /fin/page.html"  -r 0-200 "$BASE/fin/page.html"
    deny "$who" SECRET-fin-page "POST /fin/page.html"   -X POST -d x "$BASE/fin/page.html"
    deny "$who" SECRET-fin-page "OPTIONS /fin/page.html" -X OPTIONS "$BASE/fin/page.html"
    deny "$who" SECRET-fin-page "If-None-Match /fin/page.html" -H 'If-None-Match: *' "$BASE/fin/page.html"
done

# ── 3. Client-supplied identity and routing headers are ignored ──────────────
SPOOF="-H X-Forwarded-User:carol -H X-Forwarded-Email:carol@example.com
 -H X-Forwarded-Groups:/admins -H X-Forwarded-Preferred-Username:carol
 -H X-Auth-Request-Email:carol@example.com -H X-Auth-Request-Groups:/admins
 -H X-Auth-Request-User:carol -H X-Original-URI:/pub/page.html
 -H X-Generator-Token:guess -H X-Folder-Access:public"
for who in anon bob; do
    # shellcheck disable=SC2086
    deny "$who" SECRET-fin-page "spoofed headers /fin/page.html" $SPOOF "$BASE/fin/page.html"
    # shellcheck disable=SC2086
    no_secrets "$who" "spoofed headers index" 'SECRET-(fin|alice|hidden|bad|badmode|emptygrp)[a-z-]*' \
        $SPOOF "$BASE/"
done
# shellcheck disable=SC2086
deny anon SECRET-open-page "spoofed headers /open/page.html" $SPOOF "$BASE/open/page.html"

# ── 4. Listings and side doors: no titles or contents of hidden folders ──────
ALL='SECRET-[a-z-]*'
FOR_BOB='SECRET-(fin|alice|hidden|bad|badmode|emptygrp|trash|tmp|dot)[a-z-]*'
for who in anon forged mallory; do
    for url in / /index.html /api/public /oauth2/sign_in /robots.txt /healthz \
               /_index /_authz /api/shortlinks /s/finlink /s/alicelink /s/nope; do
        no_secrets "$who" "GET $url" "$ALL" "$BASE$url"
    done
    deny "$who" fin/page.html "short link to group folder" "$BASE/s/finlink"
    deny "$who" alice/page.html "short link to private folder" "$BASE/s/alicelink"
done
for url in / /index.html /api/public /s/finlink /s/alicelink; do
    no_secrets bob "GET $url" "$FOR_BOB" "$BASE$url"
done
deny bob fin/page.html "short link to group folder" "$BASE/s/finlink"
allow anon PUBLIC-pub-page "public short link" -L "$BASE/s/publink"
fetch anon "$BASE/api/public"
if [ "$status" = 200 ] && grep -q '"pub/page.html"' "$WORK/resp"; then
    pass "/api/public lists the public page"
else
    fail "/api/public should list the public page (got $status)"
fi
no_secrets alice "alice's index hides other people's private folders" 'SECRET-(bad|badmode|emptygrp)[a-z-]*' "$BASE/"

# The index.html file on disk is what a misrouted request would get
if compose exec -T generator cat /content/index.html >"$WORK/disk" 2>/dev/null; then
    if leak=$(grep -o -E "$ALL" "$WORK/disk" | sort -u | tr '\n' ' ') && [ -n "$leak" ]; then
        fail "index.html on disk leaks: $leak"
    else
        pass "index.html on disk lists public folders only"
    fi
else
    fail "could not read index.html on disk"
fi

# ── 5. Write APIs refuse people without rights (few calls: /api/ is 10/min) ──
expect_api() {  # <persona> <want> <label> <curl args...>
    who="$1"; want="$2"; label="$3"; shift 3
    fetch "$who" -H 'Content-Type: application/json' "$@"
    if [ "$status" = "$want" ]; then pass "$label as $who"; else fail "$label as $who: got $status, want $want"; fi
}
expect_api anon 401 "make fin public" -d '{"folder":"fin","access":"public"}' "$BASE/api/access"
expect_api bob 404 "make fin public" -d '{"folder":"fin","access":"public"}' "$BASE/api/access"
expect_api bob 403 "make open public" -d '{"folder":"open","access":"public"}' "$BASE/api/access"
expect_api alice 403 "make fin public (admin-only policy)" -d '{"folder":"fin","access":"public"}' "$BASE/api/access"
expect_api bob 404 "move fin page into pub" -d '{"from":"fin/page.html","to":"pub/stolen.html"}' "$BASE/api/move"
expect_api anon 401 "move fin page into pub" -d '{"from":"fin/page.html","to":"pub/stolen.html"}' "$BASE/api/move"
expect_api bob 404 "delete fin page" -d '{"path":"fin/page.html"}' "$BASE/api/delete"
deny anon SECRET-fin-page "after attempts, pub/stolen.html" "$BASE/pub/stolen.html"
if compose exec -T generator test -f /content/fin/page.html; then
    pass "fin page still in place"
else
    fail "fin page was moved or deleted"
fi
if compose exec -T generator grep -q '"group"' /content/fin/meta.json; then
    pass "fin still group-only"
else
    fail "fin access was changed"
fi

# ── 6. Branding: anyone may see the logo, only admins may change it ────────
printf '<svg xmlns="http://www.w3.org/2000/svg"><rect width="9" height="9"/></svg>' >"$WORK/logo.svg"
expect_api bob 403 "upload site logo" -H 'X-Filename: logo.svg' --data-binary "@$WORK/logo.svg" \
    "$BASE/api/branding/logo"
expect_api carol 200 "upload site logo" -H 'X-Filename: logo.svg' --data-binary "@$WORK/logo.svg" \
    "$BASE/api/branding/logo"
allow anon '<rect' "site logo" "$BASE/_branding/logo.svg"
if grep -qi '^content-security-policy:.*sandbox' "$WORK/hdr"; then
    pass "site logo served with a sandbox CSP"
else
    fail "site logo should be served with a sandbox CSP"
fi
for url in /_branding/ /_branding/../fin/page.html /_branding/%2e%2e/fin/page.html \
           /_branding/..%2Ffin%2Fpage.html /_branding/logo.svg/../../fin/page.html; do
    deny anon SECRET-fin-page "GET $url" "$BASE$url"
done

# ── 7. The generator can't be asked directly, bypassing nginx ────────────────
# Any container on the Docker network can reach generator:5000; without the
# shared token it must refuse, whatever identity headers it is sent.
direct() {  # <label> <path> [curl args...]
    label="$1"; p="$2"; shift 2
    out=$(compose exec -T nginx curl -s -w '\n%{http_code}' \
        -H 'Cookie: _easyhoster_oidc=carol' -H 'X-Forwarded-Email: carol@example.com' \
        -H 'X-Forwarded-Groups: /admins' -H "X-Original-URI: /fin/page.html" "$@" \
        "http://generator:5000$p" 2>/dev/null || true)
    code=$(printf '%s\n' "$out" | tail -n 1)
    case "$code" in
        2*|30*|000|"") fail "direct $label: got ${code:-nothing}" ;;
        *) if printf '%s' "$out" | grep -q 'SECRET-'; then fail "direct $label leaks"; else pass "direct $label ($code)"; fi ;;
    esac
}
direct "/_authz without token" /_authz
direct "/_authz with wrong token" /_authz -H 'X-Generator-Token: wrong'
direct "/_index without token" /_index
direct "/api/public without token" /api/public
direct "/api/access without token" /api/access -X POST -H 'Content-Type: application/json' \
    -d '{"folder":"fin","access":"public"}'
direct "/api/move without token" /api/move -X POST -H 'Content-Type: application/json' \
    -d '{"from":"fin/page.html","to":"pub/x.html"}'

echo "$checks checks, $failures failed"
if [ "$failures" -ne 0 ]; then
    compose logs --no-color --tail 40
    exit 1
fi
