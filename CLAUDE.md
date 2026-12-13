# EasyHoster

A minimal static HTML hosting solution with auto-generated index, folder-based categories, and Docker-based deployment.

## Purpose

Host self-contained HTML files (presentations, reports, notebooks) behind a clean index page. No CMS, no database, no build step — drop an HTML file in a folder and it appears on the index.

## Architecture

Two containers in basic mode, up to four in OIDC mode:

| Container       | Role                                                          |
|-----------------|---------------------------------------------------------------|
| `nginx`         | Serves static files and the generated index                   |
| `generator`     | Watches content volume, rebuilds `index.html` on file changes |
| `oauth2-proxy`  | (OIDC mode only) Handles SSO login flow and sessions; sits behind nginx, which asks it via `auth_request` |
| `redis`         | (OIDC mode only) Stores session data server-side to avoid cookie size limits |

Shared volume (`content/`) is the only data store. Generator writes `index.html` to the root of that volume; Nginx serves everything from it.

```
content/
  index.html              ← auto-generated, do not edit manually
  presentations/
    q1-review.html
    product-demo.html
  reports/
    annual-2025.html
  category/
    meta.json             ← optional: { "title": "Display Name", "order": 1 }
```

## Key Files

- `docker-compose.yml` — orchestration, env vars, volume mounts
- `docker-compose.oidc.yml` — OIDC overlay: adds oauth2-proxy + redis behind nginx, requires `GENERATOR_TOKEN`
- `docker-compose.oidc-nginx-proxy.yml` — combined OIDC + nginx-proxy overlay
- `nginx/nginx.conf` — security headers, rate limiting, file serving rules
- `nginx/Dockerfile` — minimal nginx:alpine image, non-root user
- `generator/generate.py` — directory walker + Jinja2 renderer + watchdog watcher
- `generator/access.py` — per-folder access control (OIDC mode): ACLs from `meta.json`, identity from oauth2-proxy
- `generator/branding.py` — site logo/banner (admin uploads): type checks, SVG allowlist sanitiser, storage in `content/.site/`
- `generator/shortlinks_server.py` — Flask API: short links, upload, mkdir, delete, `/api/access`, `/api/public` (public folders for the sign-in page), `/api/branding/<logo|banner>` (POST/DELETE, admins); internal `/_index` (per-user index) and `/_authz` (nginx `auth_request` target)
- `generator/templates/index.html.j2` — index page template (no external deps)
- `generator/requirements.txt` — watchdog, jinja2, flask, waitress (keep minimal); test-only deps in `requirements-dev.txt`
- `oauth2-proxy/sign_in.html` — branded OIDC sign-in page (Go template)
- `e2e/` — end-to-end security suite: Keycloak realm, compose overlay and pytest runner; run with `.github/scripts/e2e-security.sh`

## Content Rules

- **Folders = categories.** Only top-level folders are shown as categories. Empty folders appear in the index with a placeholder row.
- **`.html` files only** are linked in the index. All other file types are silently ignored by the generator.
- **Images and assets** (`.png`, `.jpg`, `.gif`, `.svg`, `.webp`, `.ico`, `.css`, `.js`, etc.) can be placed freely inside category folders. They are served by Nginx and can be referenced from HTML files using relative paths (e.g. `<img src="logo.png">`), but they never appear as index entries.
- **Filename humanization:** `my-report-2025.html` → "My Report 2025". Hyphens and underscores become spaces, title-cased.
- **`_`-prefixed HTML files** (e.g. `_example.html`) are "example" placeholders: shown in the index only while no regular HTML files exist in the folder. Hidden automatically once real content is added. Still served by Nginx if linked directly.
- **`meta.json` in a folder** (optional): `{ "title": "Custom Name", "order": 1, "hidden": false }`. `hidden` only removes the category from the index; its files are still served.
- **Folder access (OIDC mode only)** in `meta.json`: `"access"` is `public` | `authenticated` (default) | `group` (with `"groups": [...]`) | `private` (with `"users": [...]`); `"owner"` may change it. Admins (`OIDC_ADMIN_GROUP`) see and manage everything. Fails closed on malformed values, and when a folder once seen as group/private loses its `meta.json` (remembered in `content/.access-state.json`; write `"access": "authenticated"` to open it on purpose). Outside OIDC mode, group/private folders are left off the index (with a warning) but still served.
- Files at the content root (other than `index.html`) are not shown in the index.
- Dot-files are never listed (nginx never serves them). A page that is a symlink out of its own folder is not listed: its `<title>` may belong to a folder this one's viewers cannot open.
- **Site branding:** `content/.site/logo.<ext>` replaces the built-in navbar logo; `content/.site/banner.<ext>` (optional, none by default) is shown above the categories and on the OIDC sign-in page. Uploaded via the header's Branding button (OIDC admins / the Basic Auth user). nginx serves only these two, publicly, at `/_branding/logo` and `/_branding/banner` (try_files order = `branding.EXTENSIONS`); the rest of `.site/` is never served. `_branding` is a reserved folder name.
- Dot-folders (e.g. `.trash`, where deleted files go) are ignored by the generator and denied by nginx.
- Subdirectories deeper than one level are ignored.

## Running

```bash
# Development (local content dir)
CONTENT_DIR=./content SITE_TITLE="My Reports" docker compose up

# Production (external content dir, detached)
CONTENT_DIR=/data/reports SITE_TITLE="Reports" docker compose up -d

# OIDC / SSO mode (Keycloak, Google, Azure AD, etc.)
docker compose -f docker-compose.yml -f docker-compose.oidc.yml up -d

# Rebuild after code changes
docker compose build && docker compose up -d

# Update a deployment (git pull + image pull + restart oauth2-proxy, which
# only reads oauth2-proxy/sign_in.html at startup)
./update.sh
```

## Environment Variables

| Variable             | Default         | Description                                      |
|----------------------|-----------------|--------------------------------------------------|
| `CONTENT_DIR`        | `./content`     | Host path to the content directory               |
| `SITE_TITLE`         | `EasyHoster`    | Displayed in the index page title                |
| `HEADER_COLOR`       | `#16162a`       | Header/navbar background colour (any CSS colour) |
| `OPEN_NEW_TAB`       | `true`          | Open page links in a new tab (`false` to open in same tab) |
| `BASIC_AUTH`         | (unset)         | Set to `user:password` to enable HTTP Basic Auth |
| `OIDC_ISSUER_URL`   | (unset)         | OIDC provider URL (e.g. Keycloak realm URL)      |
| `OIDC_CLIENT_ID`    | (unset)         | OIDC client ID registered with provider          |
| `OIDC_CLIENT_SECRET` | (unset)        | OIDC client secret                               |
| `COOKIE_SECRET`      | (unset)        | Session cookie encryption key (`openssl rand -base64 24`) |
| `OIDC_COOKIE_SECURE` | `false`        | Set `true` when behind TLS                       |
| `OIDC_ALLOWED_GROUP` | (unset)        | Required OIDC group for access (e.g. `easyhoster-users`) |
| `OIDC_GROUPS_CLAIM`  | `groups`       | JWT claim containing group membership list       |
| `CONTENT_SANDBOX`    | `true`         | Set `false` to drop the hosted-page sandbox (breaks `fetch()` of own files, `localStorage`) |
| `TRUSTED_PROXIES`    | (unset)        | CIDRs allowed to set the client IP via `X-Forwarded-For`; `auto` = Docker networks nginx is attached to (default in both nginx-proxy overlays); unset elsewhere, including the plain OIDC overlay where nginx faces clients directly |
| `GENERATOR_TOKEN`    | (unset)        | OIDC mode: **required** by the overlay. Shared secret nginx injects as `X-Generator-Token` on calls to the generator; the generator rejects requests missing it, preventing other Docker-network containers spoofing identity headers. Characters `A-Za-z0-9+/=_-` only |
| `OIDC_ADMIN_GROUP`   | (unset)        | OIDC mode: members see every folder and can change any folder's access |
| `PUBLIC_FOLDERS`     | `admin`        | OIDC mode: who may set a folder to public — `admin`, `owner` or `off` |
| `APP_VERSION`        | `dev`          | Build arg of the generator image (CI passes `git describe --tags`); shown in the index footer and on the sign-in page |
| `OAUTH2_PROXY_URL`   | `http://oauth2-proxy:4180` | Where the generator asks oauth2-proxy who owns a session cookie |

## Security Posture

- Nginx runs as non-root (`nginx` user, uid 101)
- Generator runs as non-root (`appuser`, uid 1000)
- `server_tokens off` — no version disclosure
- Security headers on all responses: `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, `X-XSS-Protection: 0`; `Content-Security-Policy` on the generated index; on public sites hosted pages get a CSP `sandbox` (opaque origin) so their scripts cannot reach the index or the API. Skipped behind OIDC/`AUTH_GLOBAL` because sandboxed pages' subresource requests carry no session cookie — except pages in OIDC public folders, which need no cookie
- Containers run with `no-new-privileges`, bounded json-file logs, and healthchecks (nginx: `/healthz`)
- Rate limiting: 5 req/s per IP, burst 20; `/api/` additionally 10 req/min, burst 10 (credential brute force)
- No directory listing — only the generated `index.html` serves as navigation
- Only `.html` files are linked from the index; Nginx still serves any valid file path (for assets referenced by HTML files)
- Optional Basic Auth gates the entire site with a single env var
- Optional OIDC/SSO auth via oauth2-proxy (Keycloak, Google, Azure AD, any OIDC provider)
- `BASIC_AUTH` and `OIDC_ISSUER_URL` are mutually exclusive — setting both is an error
- `e2e/` proves the above end to end in CI (OIDC + real Keycloak): add a case there for any change to access rules, nginx locations or path handling

## Authentication Modes

Three mutually exclusive modes, controlled by environment variables:

| Mode | Env vars | Behaviour |
|------|----------|-----------|
| **No auth** | Neither `BASIC_AUTH` nor `OIDC_ISSUER_URL` | Site fully public, no upload UI, short links read-only (`/api/shortlinks` returns 403) |
| **Basic Auth** | `BASIC_AUTH=user:pass` (optionally `AUTH_GLOBAL=true`) | Upload requires credentials; optionally locks entire site |
| **OIDC** | `OIDC_ISSUER_URL` + client vars + `OIDC_ALLOWED_GROUP` | oauth2-proxy handles login; only users in the allowed group can access the site and upload |

### OIDC Setup

1. Register a client in your OIDC provider (e.g. Keycloak realm → Clients → Create)
2. Set the redirect URI to `http(s)://<your-host>/oauth2/callback`
3. Copy client ID and secret to `.env`
4. Generate a cookie secret: `openssl rand -base64 24`
5. Start with the OIDC overlay: `docker compose -f docker-compose.yml -f docker-compose.oidc.yml up -d`

In OIDC mode nginx is the front door on the configured `PORT` (default 4180) and proxies `/oauth2/*` to oauth2-proxy, which is not exposed. The credential modal is not shown; uploads rely on the OIDC session.

- `/api/*`: nginx `auth_request`s oauth2-proxy's `/oauth2/auth` and sets `X-Forwarded-User`/`-Email`/`-Preferred-Username`/`-Groups` from its response; client-supplied values are always discarded.
- Hosted files (`location /`): `auth_request /_authz` → generator, which reads the folder ACL and (unless public) asks oauth2-proxy for the cookie's identity (cached 30 s). 401 → oauth2-proxy sign-in page (`error_page 401 =403 /oauth2/sign_in`). `X-Folder-Access: public` makes nginx apply the CSP sandbox.
- `/` and `/index.html`: proxied to the generator's `/_index`, rendered per viewer from the cached context. Anonymous viewers get 401 → sign-in page, which lists public folders (collapsed) from `/api/public` (no `auth_request`; token-gated, public folders only). The `index.html` file on disk lists public folders only.
- `/api/delete`: admins and folder owners only; files are moved to `CONTENT_DIR/.trash/<stamp>/` (never served, never listed, not auto-purged).
- `/s/<code>`: generator checks the target folder's access with the cookie.

The generated snippets (`api_auth.conf`, `oidc_auth_location.conf`, `index_location.conf`, `content_auth.conf`, `generator_token.conf`, `signin_redirect.conf`) are written by `nginx/entrypoint.sh` and are empty or static-file defaults outside OIDC mode.

## Development Notes

- The generator uses **watchdog** for cross-platform file watching (works on macOS and Linux)
- Polling fallback is enabled for Docker volume compatibility (`ObservedWatch` with polling)
- The index template is **self-contained** — no CDN calls, no external fonts; the site works fully offline
- Generator regenerates immediately at startup, then on any `created`/`deleted`/`modified` event in the content dir
- To test the generator independently: `python generator/generate.py --content ./content --output ./content/index.html --title "Test"`

## Adding Content

1. Create a folder inside `CONTENT_DIR` for a new category (if needed)
2. Drop a `.html` file into the folder
3. The index updates within ~1 second automatically (no restart needed)

## What This Is Not

- Not a CMS — no editing interface
- Not a web app framework — no server-side rendering of content files
- Not a CDN — designed for internal/team use, not public traffic at scale
- Not a file manager — upload, new category, rename/move and delete (to `.trash`) only; no editing. Bulk work is done via filesystem/scp/rsync
