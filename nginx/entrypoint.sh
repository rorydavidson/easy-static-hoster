#!/bin/sh
set -e

# AUTH modes (controlled by env vars):
#
#   BASIC_AUTH=user:pass               → upload endpoint requires credentials;
#                                        rest of site is public.
#
#   BASIC_AUTH=user:pass AUTH_GLOBAL=true → entire site requires credentials
#                                           (upload is also protected).
#
#   (unset)                            → site fully public, no upload button.

# TRUSTED_PROXIES: comma- or space-separated CIDRs of reverse proxies allowed
# to set X-Forwarded-For. Leave empty when clients connect to nginx directly.
# "auto" trusts only the Docker networks this container is attached to, i.e.
# the proxy in front of it. Trusting every private range would also trust
# LAN clients, who could then fake their IP to dodge the rate limits.
if [ "$TRUSTED_PROXIES" = "auto" ]; then
    TRUSTED_PROXIES=""
    for addr in $(ip -o -f inet addr show | awk '$2 != "lo" {print $4}'); do
        network=$(ipcalc -n "$addr" | cut -d= -f2)
        TRUSTED_PROXIES="$TRUSTED_PROXIES $network/${addr#*/}"
    done
    echo "Trusting X-Forwarded-For from Docker networks:$TRUSTED_PROXIES"
fi
: > /etc/nginx/real_ip.conf
if [ -n "$TRUSTED_PROXIES" ]; then
    for cidr in $(echo "$TRUSTED_PROXIES" | tr ',' ' '); do
        case "$cidr" in
            *[!0-9A-Fa-f.:/]*)
                echo "ERROR: invalid TRUSTED_PROXIES entry: $cidr" >&2
                exit 1
                ;;
        esac
        echo "set_real_ip_from $cidr;" >> /etc/nginx/real_ip.conf
    done
    printf 'real_ip_header X-Forwarded-For;\nreal_ip_recursive on;\n' >> /etc/nginx/real_ip.conf
fi

# Identity headers sent to the generator's /api/ endpoints. Outside OIDC mode
# they are always blanked so a client can never supply its own.
cat > /etc/nginx/api_auth.conf <<'EOF'
proxy_set_header X-Forwarded-User   "";
proxy_set_header X-Forwarded-Email  "";
proxy_set_header X-Forwarded-Groups "";
EOF
echo "" > /etc/nginx/oidc_auth_location.conf
echo "" > /etc/nginx/content_auth.conf
echo "" > /etc/nginx/generator_token.conf
echo "" > /etc/nginx/signin_redirect.conf
# The index is the static file the generator writes, except in OIDC mode
cat > /etc/nginx/index_location.conf <<'EOF'
location = / {
    try_files /index.html =503;
}
EOF

# Whether anonymous visitors can load hosted pages; decides the content sandbox below.
SITE_PUBLIC=true

# OIDC mode: oauth2-proxy handles auth; skip Basic Auth setup entirely.
if [ -n "$OIDC_ISSUER_URL" ]; then
    if [ -n "$BASIC_AUTH" ]; then
        echo "ERROR: BASIC_AUTH and OIDC_ISSUER_URL are mutually exclusive" >&2
        exit 1
    fi
    echo "" > /etc/nginx/global_auth.conf
    SITE_PUBLIC=false

    # Shared secret so the generator can reject requests that bypass nginx.
    if [ -n "$GENERATOR_TOKEN" ]; then
        # It is written into nginx config, so allow only base64/hex characters
        case "$GENERATOR_TOKEN" in
            *[!A-Za-z0-9+/=_-]*)
                echo "ERROR: GENERATOR_TOKEN may only contain A-Z a-z 0-9 + / = _ -" >&2
                exit 1
                ;;
        esac
        echo "proxy_set_header X-Generator-Token \"$GENERATOR_TOKEN\";" \
            > /etc/nginx/generator_token.conf
    else
        echo "WARNING: GENERATOR_TOKEN is not set; set it in production (openssl rand -hex 32)" >&2
    fi

    # Every /api/ request is checked against oauth2-proxy, and the user
    # identity comes from its answer. This fails closed: if oauth2-proxy is
    # missing (e.g. the OIDC overlay was not used) the API returns an error
    # instead of trusting whatever headers the client sent.
    cat > /etc/nginx/api_auth.conf <<'EOF'
auth_request /_oauth2_auth;
auth_request_set $auth_user      $upstream_http_x_auth_request_user;
auth_request_set $auth_email     $upstream_http_x_auth_request_email;
auth_request_set $auth_preferred $upstream_http_x_auth_request_preferred_username;
auth_request_set $auth_groups    $upstream_http_x_auth_request_groups;
proxy_set_header X-Forwarded-User               $auth_user;
proxy_set_header X-Forwarded-Email              $auth_email;
proxy_set_header X-Forwarded-Preferred-Username $auth_preferred;
proxy_set_header X-Forwarded-Groups             $auth_groups;
include /etc/nginx/generator_token.conf;
EOF

    # Where sign-in is needed (index, short links, hosted files) a 401 shows
    # oauth2-proxy's sign-in page; it returns the user to the original URL.
    echo "error_page 401 =403 /oauth2/sign_in;" > /etc/nginx/signin_redirect.conf

    # Per-user index: the generator filters categories by the viewer's
    # identity (asked of oauth2-proxy with the session cookie). Anonymous
    # visitors see public folders, or the sign-in page if there are none.
    cat > /etc/nginx/index_location.conf <<'EOF'
location = / {
    proxy_pass         http://generator:5000/_index;
    proxy_set_header   Host $host;
    include            /etc/nginx/generator_token.conf;
    include            /etc/nginx/signin_redirect.conf;
    proxy_read_timeout 10s;
}
location = /index.html {
    proxy_pass         http://generator:5000/_index;
    proxy_set_header   Host $host;
    include            /etc/nginx/generator_token.conf;
    include            /etc/nginx/signin_redirect.conf;
    proxy_read_timeout 10s;
}
EOF

    # Every hosted file is checked against its folder's access (meta.json).
    # The generator says when a folder is public, so it can be sandboxed.
    cat > /etc/nginx/content_auth.conf <<'EOF'
auth_request     /_authz;
auth_request_set $folder_access $upstream_http_x_folder_access;
EOF

    # The upstream is resolved per request (Docker's DNS) rather than at
    # startup, so nginx starts even if oauth2-proxy is not up yet.
    cat > /etc/nginx/oidc_auth_location.conf <<'EOF'
location = /_oauth2_auth {
    internal;
    resolver 127.0.0.11 valid=10s ipv6=off;
    set $oauth2_proxy oauth2-proxy:4180;
    proxy_pass http://$oauth2_proxy/oauth2/auth;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header X-Original-URI $request_uri;
    proxy_read_timeout 5s;
}

# Folder access check for hosted files; the session cookie travels with
# the subrequest
location = /_authz {
    internal;
    proxy_pass http://generator:5000/_authz;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header X-Original-URI $request_uri;
    include /etc/nginx/generator_token.conf;
    proxy_read_timeout 10s;
}

# oauth2-proxy's own endpoints: sign-in page, start, callback, sign-out
location /oauth2/ {
    resolver 127.0.0.11 valid=10s ipv6=off;
    set $oauth2_proxy oauth2-proxy:4180;
    proxy_pass http://$oauth2_proxy;
    # $http_host keeps a non-standard port, which the callback URL needs
    proxy_set_header Host                    $http_host;
    proxy_set_header X-Real-IP               $remote_addr;
    proxy_set_header X-Forwarded-For         $remote_addr;
    proxy_set_header X-Forwarded-Host        $http_host;
    proxy_set_header X-Forwarded-Proto       $forwarded_proto;
    # Where to return after signing in (the page that needed it)
    proxy_set_header X-Auth-Request-Redirect $request_uri;
    proxy_read_timeout 10s;
}
EOF
    echo "OIDC mode: sign-in via oauth2-proxy; per-folder access enforced"

elif [ -n "$BASIC_AUTH" ]; then
    USER=$(echo "$BASIC_AUTH" | cut -d: -f1)
    PASS=$(echo "$BASIC_AUTH" | cut -d: -f2-)

    if [ -z "$USER" ] || [ -z "$PASS" ]; then
        echo "BASIC_AUTH must be in 'user:password' format" >&2
        exit 1
    fi

    # Generate htpasswd entry using openssl (available in alpine)
    HASH=$(openssl passwd -apr1 "$PASS")
    echo "$USER:$HASH" > /etc/nginx/.htpasswd

    AUTH_DIRECTIVES='auth_basic "Restricted";\nauth_basic_user_file /etc/nginx/.htpasswd;\n'

    # Any value other than empty/false/0/no/off locks the site, so a typo
    # fails closed rather than exposing it
    case "$AUTH_GLOBAL" in
        ""|false|False|FALSE|0|no|off) AUTH_GLOBAL_ON=false ;;
        *) AUTH_GLOBAL_ON=true ;;
    esac

    if [ "$AUTH_GLOBAL_ON" = true ]; then
        # Lock the entire site via nginx
        printf '%b' "$AUTH_DIRECTIVES" > /etc/nginx/global_auth.conf
        SITE_PUBLIC=false
        echo "Global auth enabled for user: $USER"
    else
        # Site is public; upload credentials are validated per-request in the generator
        echo "" > /etc/nginx/global_auth.conf
        echo "Upload auth enabled for user: $USER (site is public)"
    fi
else
    # No credentials — global auth include is empty, upload endpoint disabled
    echo "" > /etc/nginx/global_auth.conf
fi

# Hosted pages are arbitrary HTML served from the same origin as the index
# and the API. A CSP sandbox gives each one an opaque origin, so its scripts
# cannot read the index (where Basic Auth credentials are typed) or call the
# API. The catch: browsers send no cookies with a sandboxed page's own image,
# CSS and script requests, and do not reliably send cached Basic Auth either,
# so behind OIDC or AUTH_GLOBAL every asset would fail. The sandbox is
# therefore only applied when the site is public.
CONTENT_CSP="sandbox allow-scripts allow-forms allow-modals allow-popups allow-popups-to-escape-sandbox allow-downloads allow-pointer-lock allow-presentation"
if [ "$SITE_PUBLIC" = true ] && [ "$CONTENT_SANDBOX" != "false" ]; then
    echo "default \"$CONTENT_CSP\";" > /etc/nginx/content_csp.conf
    echo "Hosted pages are sandboxed (set CONTENT_SANDBOX=false to disable)"
elif [ -n "$OIDC_ISSUER_URL" ] && [ "$CONTENT_SANDBOX" != "false" ]; then
    # OIDC: only pages in public folders, which need no session cookie
    # (the generator marks them; see $public_page_csp in nginx.conf)
    # shellcheck disable=SC2016  # a literal nginx variable
    echo 'default $public_page_csp;' > /etc/nginx/content_csp.conf
    echo "Pages in public folders are sandboxed (set CONTENT_SANDBOX=false to disable)"
else
    echo 'default "";' > /etc/nginx/content_csp.conf
fi

exec nginx -g "daemon off;"
