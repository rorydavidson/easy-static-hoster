# Easy Static Hoster

A minimal self-hosted page for serving static HTML files — presentations, reports, notebooks — with an auto-generated index organised by folder.

Drop an HTML file into a folder. It appears on the index within seconds. No CMS, no database, no build step.

I created this after the number of artefacts that get created by different GenAI tools (Claude, Gemini, etc) as HTML files, and realised it would be handy to have a simple way to host them that is secure. Enjoy.

---

## How it works

Two Docker containers share a content directory on your host machine (two more are added in OIDC mode):

- **generator** — watches the content directory and rebuilds `index.html` whenever files change
- **nginx** — serves the index and all static files (HTML, images, CSS, etc.)
- **oauth2-proxy** *(OIDC mode only)* — handles SSO login via Keycloak, Google, Azure AD, etc. (behind nginx, which asks it about every request)
- **redis** *(OIDC mode only)* — stores session data server-side so cookies stay small (required for users with many OIDC groups)

The index groups pages by top-level folder (each folder = one category) and shows the last-modified date beside each page name. Empty categories appear in the index immediately with a placeholder row — no file required.

---

## Requirements

- [Docker](https://docs.docker.com/get-docker/) with Compose (v2)

That's it. No other dependencies needed on the host.

---

## Quick start

Pre-built images are published to Docker Hub

```bash
git clone <this repo>
cd easyhoster
docker compose pull   # pulls rorydavidson/easy-static-hoster-nginx and -generator
docker compose up -d
```

Open [http://localhost:8080](http://localhost:8080). You'll see the example pages included in `content/`.

### Building locally

```bash
docker compose up --build
```

---

## Adding your own pages

Create a folder inside the content directory for each category, then drop HTML files into it:

```
content/
  presentations/
    q1-review.html
    product-demo.html
    logo.png          ← images and assets are fine here
  reports/
    annual-2025.html
```

The index updates automatically within ~2 seconds. No restart needed.

**Page titles** are read from the HTML `<title>` tag inside each file. If no `<title>` is found, the filename is humanised as a fallback: `my-report-2025.html` → **My Report 2025**.

**Empty categories** are shown on the index immediately with a *"No pages yet"* placeholder. Upload a file or add one directly to make the placeholder disappear.

**Example / placeholder files** — any HTML file whose name begins with `_` (e.g. `_example.html`, `_getting-started.html`) is treated as a placeholder. It appears in the index only while the folder has no other HTML files. The moment a real page is added the `_` file disappears from the index automatically, though it is still served by nginx if linked to directly.

---

## Short links

Every page on the index can have a short, memorable URL — e.g. `/s/q1` instead of `/presentations/Q1 2025 Review.html`.

### Creating or editing a short link

Click the **chain-link icon** (🔗) that appears on the right of any row when you hover over it. A small popover opens:

1. Type a code — lowercase letters, digits, hyphens, and underscores only (e.g. `q1`, `annual-report`, `demo_2025`)
2. In Basic Auth mode, enter your credentials (OIDC mode uses your SSO session)
3. Click **Save** — the badge `/s/your-code` appears on the row immediately

The change is written to `shortlinks.json` in your content directory with no restart needed.

Editing short links needs the same auth as uploads, so the chain-link icon only appears when `BASIC_AUTH` or OIDC is configured. With no auth, existing short links still redirect and you can edit `shortlinks.json` by hand.

### Copying a short link

Click the `/s/code` badge on any row to copy the full URL to your clipboard. The badge flashes green to confirm.

### Removing a short link

Open the popover with the chain-link icon and click **Remove**.

### Short link rules

| Rule | Detail |
|------|--------|
| Starts with a letter or digit | No leading hyphens/underscores |
| Lowercase only | Uppercase is auto-lowercased in the popover |
| 1–50 characters | Letters `a–z`, digits `0–9`, `-`, `_` |
| One code per page | Saving a new code replaces the old one |
| Codes are unique | A code already used by another page is rejected |

### Direct URL

```
https://your-host/s/my-code  →  302  →  the full page URL
```

Short link mappings are stored in `content/shortlinks.json` and survive container restarts.

---

## Uploading files

When authentication is configured (`BASIC_AUTH` or OIDC), an **Upload** button appears next to each category heading.

### How it works

1. Click **Upload** next to a category
2. **Basic Auth mode:** a credentials dialog appears — enter your username and password
3. **OIDC mode:** no credentials needed — your SSO session handles auth automatically
4. Choose a file from your computer
5. The file is uploaded into that category folder and the index refreshes automatically

If a file with the same name already exists it is replaced.

### Credentials on every upload (Basic Auth mode)

Credentials are asked for **on every upload**, not cached. The dialog is a custom UI element — the browser never sees a `WWW-Authenticate` challenge, so there is nothing for it to cache or auto-fill. The credentials are held in a short-lived JS closure for the duration of the single request and cleared immediately after, whether the upload succeeds or fails.

In OIDC mode, the oauth2-proxy session cookie handles authentication transparently — no credential prompt is shown.

### Restrictions

- Accepted file types: `.html`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.svg`, `.webp`, `.ico`
- Maximum file size: 10 MB
- Files with non-ASCII characters in their names (e.g. em dashes) are handled correctly

---

## Deleting files

When upload is available, each page row also has a **bin** icon. Clicking it asks for confirmation (and, in Basic Auth mode, credentials), then:

- moves the file to `CONTENT_DIR/.trash/<UTC timestamp>/<folder>/<file>` rather than erasing it, so a mistake can be undone by moving it back
- removes any short link pointing at it
- rebuilds the index

In OIDC mode only admins and the folder's owner see the button and may delete; others get 403 (or 404 if they cannot see the folder). A symlink is deleted as a link; its target is untouched. `.trash` is never served by nginx and never listed, but **it is not emptied automatically** — clear it out with a cron job if disk matters, e.g. `find /data/reports/.trash -mindepth 1 -maxdepth 1 -mtime +30 -exec rm -rf {} +`.

---

## Creating categories

When authentication is configured (`BASIC_AUTH` or OIDC), a **+ New category** button appears in the top-right of the header.

### How it works

1. Click **+ New category**
2. **Basic Auth mode:** enter the category name, your username, and your password in one step
3. **OIDC mode:** enter only the category name — your SSO session handles auth
4. The folder is created and the index refreshes automatically

You can also create folders directly on the filesystem — they appear on the index within ~2 seconds and are immediately ready to accept uploads.

---

## Site logo and landing banner

Admins can replace the built-in navbar logo and add an optional banner above the categories. Click **Branding** in the header (OIDC: members of `OIDC_ADMIN_GROUP` only; Basic Auth: the `BASIC_AUTH` user, who enters their credentials in the dialog).

- **Navbar logo:** replaces the default folder icon next to the site title. **Remove** goes back to the default. It is drawn on the header colour, so a light logo on a transparent background works best.
- **Landing banner:** none by default. Shown above the categories on the index and above the card on the OIDC sign-in page.
- SVG, PNG, JPEG, WebP or GIF, up to 2 MB. Raster files must really be the type their name says. SVGs are rebuilt from an allowlist of drawing elements, so scripts, event handlers, `<foreignObject>`, `<style>` and links to anything outside the file are dropped; files with a DOCTYPE or entities are refused.
- Files are stored in `content/.site/` (`logo.<ext>`, `banner.<ext>`). Without sign-in configured there is no Branding button, but you can drop files there by hand.
- They are served publicly at `/_branding/logo` and `/_branding/banner` (so the sign-in page can show them, even in OIDC mode) with a CSP `sandbox`, so an SVG opened directly runs nothing. Nothing else in `.site/` is reachable. With `AUTH_GLOBAL=true` they are behind the site password like everything else.

---

## Configuration

Copy `.env.example` to `.env` and edit as needed:

```bash
cp .env.example .env
```

| Variable       | Default       | Description                                        |
|----------------|---------------|----------------------------------------------------|
| `CONTENT_DIR`  | `./content`   | Path to your content directory on the host         |
| `SITE_TITLE`   | `EasyHoster`  | Title shown in the index header                    |
| `HEADER_COLOR` | `#16162a`     | Header background colour — any CSS colour value (e.g. `#2e7d32`, `darkslateblue`) |
| `OPEN_NEW_TAB` | `true`        | Open page links in a new tab — set to `false` to open in the same tab |
| `PORT`         | `8080`        | Host port to expose                                |
| `BASIC_AUTH`   | *(unset)*     | Credentials for upload — set to `username:password`. Also enables the upload and new-category buttons. |
| `AUTH_GLOBAL`  | *(unset)*     | Set to `true` to lock the **entire site** with the same credentials (requires `BASIC_AUTH`). |
| `CONTENT_SANDBOX` | `true`     | On public sites, hosted pages are served with a `Content-Security-Policy: sandbox` header so their scripts cannot touch the index or the upload API. Set to `false` if a page needs `fetch()` of its own files, `localStorage`, or iframes of other hosted pages. Not applied with `AUTH_GLOBAL`, nor with OIDC except for public folders (see Security). |
| `TRUSTED_PROXIES` | *(unset)*  | Comma-separated CIDRs of reverse proxies allowed to set the client IP via `X-Forwarded-For`. Leave unset when nginx is exposed directly. `auto` trusts only the Docker networks nginx is attached to. The nginx-proxy overlays default to `auto`. |

**OIDC variables** (used with `docker-compose.oidc.yml` — mutually exclusive with `BASIC_AUTH`):

| Variable             | Default     | Description                                                  |
|----------------------|-------------|--------------------------------------------------------------|
| `OIDC_ISSUER_URL`   | *(unset)*   | OIDC provider URL (e.g. Keycloak realm URL)                  |
| `OIDC_CLIENT_ID`    | *(unset)*   | Client ID registered with your OIDC provider                 |
| `OIDC_CLIENT_SECRET` | *(unset)*  | Client secret from your OIDC provider                        |
| `COOKIE_SECRET`      | *(unset)*  | Session cookie encryption key — generate with `openssl rand -base64 24` |
| `OIDC_COOKIE_SECURE` | `false`    | Set to `true` when running behind TLS                        |
| `OIDC_ALLOWED_GROUP` | *(unset)*  | **Required.** OIDC group a user must belong to for access (e.g. `easyhoster-users`) |
| `OIDC_GROUPS_CLAIM`  | `groups`   | JWT claim containing the user's group list (change if your provider uses a different claim name) |
| `GENERATOR_TOKEN`    | *(unset)*  | **Required.** Shared secret between nginx and the generator — generate with `openssl rand -hex 32` |
| `OIDC_ADMIN_GROUP`   | *(unset)*  | Members see every folder and can change any folder's access |
| `PUBLIC_FOLDERS`     | `admin`    | Who may make a folder public: `admin`, `owner` or `off` |

### Auth modes at a glance

| Mode | Env vars | Site | Upload / New category / Short link editing |
|------|----------|------|----------------------|
| No auth | *(none)* | public | hidden |
| Basic Auth | `BASIC_AUTH` | public (or locked with `AUTH_GLOBAL=true`) | credentials on every action |
| OIDC / SSO | `OIDC_ISSUER_URL` + client vars + `OIDC_ALLOWED_GROUP` | SSO login required (must be in allowed group) | session-based (no prompt) |

`BASIC_AUTH` and `OIDC_ISSUER_URL` are mutually exclusive — setting both is an error.

Example `.env` for a team reports site (public browsing, upload protected):

```env
CONTENT_DIR=/data/reports
SITE_TITLE=Acme Reports
PORT=8080
BASIC_AUTH=admin:correct-horse-battery-staple
```

Example `.env` for a fully locked-down site:

```env
CONTENT_DIR=/data/reports
SITE_TITLE=Acme Reports
BASIC_AUTH=admin:correct-horse-battery-staple
AUTH_GLOBAL=true
```

Example `.env` for OIDC / SSO (e.g. Keycloak):

```env
CONTENT_DIR=/data/reports
SITE_TITLE=Acme Reports
OIDC_ISSUER_URL=https://keycloak.example.com/realms/myrealm
OIDC_CLIENT_ID=easy-hoster
OIDC_CLIENT_SECRET=your-client-secret
COOKIE_SECRET=<output of: openssl rand -base64 24>
OIDC_COOKIE_SECURE=true
OIDC_ALLOWED_GROUP=easyhoster-users
```

---

## Pointing at an existing directory

If your HTML files already live somewhere on disk, just point `CONTENT_DIR` at that path:

```bash
CONTENT_DIR=/Users/alice/presentations docker compose up -d
```

EasyHoster will read from that directory and write `index.html` into it. Everything else in the directory is left untouched.

---

## Optional: category display names and ordering

Add a `meta.json` file to any folder to control how it appears on the index:

```json
{
  "title": "Q1 2025 Reports",
  "order": 1,
  "hidden": false
}
```

| Field    | Default              | Description                                  |
|----------|----------------------|----------------------------------------------|
| `title`  | humanized folder name| Display name shown on the index              |
| `order`  | `999`                | Sort order (lower numbers appear first)      |
| `hidden` | `false`              | Set to `true` to hide the category from the index. Its files are still served to anyone with the URL, so this is not access control. |
| `access` | `authenticated`      | OIDC mode only: who can see the folder and open its files. See [Folder access](#folder-access-oidc-mode). |
| `groups` | —                    | OIDC mode, `"access": "group"`: the groups allowed in |
| `users`  | —                    | OIDC mode, `"access": "private"`: the users allowed in (emails) |
| `owner`  | set by the UI        | OIDC mode: the user who may change the folder's access (besides admins) |

---

## Security

- Security headers on all responses (`X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`)
- Content-Security-Policy on the generated index page (blocks external scripts and requests to other hosts)
- **Hosted page sandbox** (public sites only): hosted HTML runs on the same origin as the index and the upload API, so a hostile or compromised page could otherwise read credentials typed into the index or call the API. A CSP `sandbox` gives each page an opaque origin instead. Scripts, forms, popups and downloads still work; what breaks is `fetch()`/XHR of the page's own data files, `localStorage`/cookies, and iframes of other hosted pages. Set `CONTENT_SANDBOX=false` if you rely on those. The sandbox is skipped behind OIDC or `AUTH_GLOBAL`, because browsers send no session cookie with a sandboxed page's own images, CSS and scripts, so they would fail to load. In those modes anything you host can act with the viewer's session, so only host pages from people you trust.
- Rate limiting: 5 req/s per real client IP (burst 20), and 10 req/min (burst 10) on `/api/` to slow password guessing
- No directory listing — the generated index is the only navigation
- `meta.json`, `shortlinks.json` and temporary upload files are blocked from being served directly
- Site logo and banner: only these two files are served from the private `content/.site/` folder, uploads are type-checked and SVGs sanitised, and they are served with a CSP sandbox
- Nginx version not disclosed in headers or error pages
- Both containers run as non-root users
- **Upload auth (Basic Auth)**: credentials validated server-side on every request via `Authorization: Basic` header — the browser never issues a `WWW-Authenticate` challenge so credentials are never cached
- **Global auth (Basic Auth)**: set `AUTH_GLOBAL=true` to lock the entire site behind HTTP Basic Auth (nginx-enforced)
- **OIDC / SSO**: oauth2-proxy handles the login flow via Keycloak, Google, Azure AD, or any OIDC-compatible provider — session-based, no credentials in the browser
- **Per-folder access (OIDC)**: every hosted file is checked against its folder's access setting (public, signed-in users, groups, or private) before nginx serves it; the index only lists what the viewer may open. Checks fail closed: a broken `meta.json` or an unreachable oauth2-proxy denies access
- **Generator token (OIDC)**: `GENERATOR_TOKEN` is a shared secret nginx adds to its requests to the generator, so no other container on the Docker network can forge a user's identity

EasyHoster is designed for internal or small-team use. If you expose it publicly, use `AUTH_GLOBAL=true`, enable OIDC, or put it behind a reverse proxy that handles TLS.

---

## Running behind a reverse proxy (nginx-proxy)

Use the included `docker-compose.nginx-proxy.yml` override when running behind [nginx-proxy](https://github.com/nginx-proxy/nginx-proxy).

### One-time setup

```bash
# Create the shared network that nginx-proxy uses (once per host)
docker network create nginx-proxy
```

### `.env` additions

```env
VIRTUAL_HOST=reports.example.com

# Optional — auto-TLS with acme-companion
# LETSENCRYPT_HOST=reports.example.com
# LETSENCRYPT_EMAIL=you@example.com
```

### Start with the overlay

```bash
docker compose -f docker-compose.yml -f docker-compose.nginx-proxy.yml up -d --build
```

### What the overlay does

| Change | Why |
|--------|-----|
| Adds `VIRTUAL_HOST` / `VIRTUAL_PORT` env vars to the nginx service | nginx-proxy reads these to know which hostname maps to which container |
| Attaches the nginx container to the shared `nginx-proxy` Docker network | nginx-proxy can only route to containers it can reach on its network |

### What's already handled for you

- **Short link redirects** issue relative `Location` headers (`/presentations/file.html`), so the browser resolves them against the public URL — no changes needed.
- **The copy-to-clipboard button** uses `window.location.origin` (browser-side), which already knows the public scheme and hostname — no changes needed.
- **Rate limiting** uses the real client IP via `X-Forwarded-For` — not the proxy's container IP. The overlay sets `TRUSTED_PROXIES=auto`, so nginx accepts that header only from the Docker networks it is attached to (where nginx-proxy lives), not from LAN clients; override it in `.env` if your proxy lives elsewhere.

> **Note:** The `PORT` host-port mapping stays active even when behind nginx-proxy (nginx-proxy routes via the Docker network, not the published port). Set `PORT=127.0.0.1:8080` in `.env` to restrict direct access to localhost only. This matters because the published port may present clients with a private Docker gateway IP, which `TRUSTED_PROXIES` trusts.

---

## OIDC / SSO authentication

Use the `docker-compose.oidc.yml` overlay to protect the entire site with an OIDC provider such as [Keycloak](https://www.keycloak.org/), Google, or Azure AD.

### How it works

nginx is the front door. For every request it asks the generator whether the viewer may open that file, and the generator answers from the folder's access setting and the viewer's identity, which it gets from [oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/) using the session cookie. A visitor who needs to sign in sees a branded sign-in page with the site logo and a **Sign in** button; after logging in with your OIDC provider they return to the page they asked for. Users who authenticate but are not in `OIDC_ALLOWED_GROUP` are treated as not signed in. Upload and category creation work without a credential prompt. For every `/api/` request nginx asks oauth2-proxy to confirm the session and takes the user's identity from that answer, so identity headers sent by a client are never trusted. If oauth2-proxy is not running, everything except public folders is refused rather than falling back to no auth.

### Folder access (OIDC mode)

Each category has one of four access levels. Admins and the folder's owner change it with the **Access** button beside the category name; it is stored in the folder's `meta.json`.

| Access | `meta.json` | Who can see the folder and open its files |
|--------|-------------|-------------------------------------------|
| **Only me** | `"access": "private", "users": ["alice@example.com"]` | The listed users (matched on email or username, case-insensitive) |
| **Groups** | `"access": "group", "groups": ["finance"]` | Members of any listed group |
| **Signed-in users** | `"access": "authenticated"` (or no `access` key) | Anyone who can sign in (in `OIDC_ALLOWED_GROUP`) — the default, and how every folder behaved before |
| **Public** | `"access": "public"` | Anyone with the link, no sign-in. Signed-out visitors see the sign-in page, which lists public folders below the **Sign in** button as collapsible sections |

- **Admins** (members of `OIDC_ADMIN_GROUP`) can see every folder and change any folder's access.
- **Owners**: a folder created with **New category** records its creator as `owner`. The owner can always open it (so they can't lock themselves out) and can change its access. Folders created on the filesystem have no owner until an admin sets their access.
- **Choosing groups**: owners can only pick groups they belong to; admins can type any group name.
- **Public folders** are restricted by `PUBLIC_FOLDERS`: `admin` (default — only admins can make a folder public), `owner` (owners too) or `off` (never). Pages in public folders get the hosted-page sandbox (see [Security](#security)) because they need no session cookie.
- Group names match with or without Keycloak's leading `/` (`/finance` = `finance`). Matching is exact: membership of `/finance/team` does **not** grant `/finance`.
- A `meta.json` that cannot be parsed, an unknown access value, or a group/private folder with an empty list locks the folder to admins until it is fixed.
- **Landing page**: a signed-out visitor to `/` always gets the sign-in page. It fetches `/api/public` (no session needed) and lists each public folder collapsed, with its page count; expanding one shows its pages. Nothing is shown when there are no public folders. A file that is a symlink into another folder is never listed, so a public folder cannot leak the title of a restricted page.
- Short links into a folder behave like its files: anonymous visitors are asked to sign in, and users without access get "not found".
- Access is only enforced in OIDC mode. In other modes, folders set to group or private are left off the index and a warning is logged, but their files are still served to anyone with the URL.

Changes take effect immediately for file access; the index updates within a second.

### Provider setup (Keycloak example)

1. Create a realm (or use an existing one)
2. Go to **Clients** → **Create client**:
   - **Client ID:** `easy-hoster` (or any name)
   - **Client type:** `OpenID Connect`
   - **Client authentication:** **ON** (this makes it a confidential client with a secret)
   - **Valid Redirect URIs:** `http(s)://<your-host>/oauth2/callback`
3. Go to the **Credentials** tab and copy the **Client Secret**
4. Create a **group** (e.g. `easyhoster-users`) under **Groups** and add the users who should have access. Optionally create an admin group (e.g. `easyhoster-admins`) and groups to share folders with (e.g. `finance`)
5. Add a groups mapper to the client's **dedicated scope** (this ensures the `groups` claim is always included in the ID token):
   - Go to **Clients** → your client → **Client Scopes** tab
   - Click on the **dedicated scope** (named `easy-hoster-dedicated` — it matches your client ID)
   - Click **Configure a new mapper** (or **Add mapper** → **By configuration**)
   - Choose **Group Membership**
   - Set **Name** to `groups`, **Token Claim Name** to `groups`
   - Turn **OFF** "Full group path" (so groups appear as `easyhoster-users`, not `/easyhoster-users`). Folder access accepts either form, but `OIDC_ALLOWED_GROUP` and `OIDC_ADMIN_GROUP` must match what the token contains
   - Ensure **Add to ID token** is **ON**
   - Click **Save**

### `.env` additions

```env
OIDC_ISSUER_URL=https://keycloak.example.com/realms/myrealm
OIDC_CLIENT_ID=easy-hoster
OIDC_CLIENT_SECRET=your-client-secret
COOKIE_SECRET=<output of: openssl rand -base64 24>
OIDC_COOKIE_SECURE=true   # set false for local development without TLS
OIDC_ALLOWED_GROUP=easyhoster-users
GENERATOR_TOKEN=<output of: openssl rand -hex 32>   # required
OIDC_ADMIN_GROUP=easyhoster-admins   # optional: sees and manages every folder
PUBLIC_FOLDERS=admin                 # optional: admin | owner | off
```

### Start with the overlay

```bash
docker compose -f docker-compose.yml -f docker-compose.oidc.yml up -d --build
```

The site is served by nginx on the configured `PORT` (default `4180`, as before). oauth2-proxy is not exposed to the host; nginx forwards `/oauth2/*` to it. Put a TLS-terminating proxy in front for production and set `OIDC_COOKIE_SECURE=true`; if that proxy reports client IPs, set `TRUSTED_PROXIES` to its address.

> **Upgrading from an earlier version:** oauth2-proxy used to sit in front of nginx. It now sits behind it, so the published port belongs to nginx and `GENERATOR_TOKEN` is required. The redirect URI (`/oauth2/callback`) is unchanged.

### Public folders on the sign-in page

Signed-out visitors land on the sign-in page, which lists folders whose access is **Public** (set by an admin from a folder's access menu, or `"access": "public"` in its `meta.json`; see `PUBLIC_FOLDERS`). If a public folder does not show there:

0. Run `./update.sh --check` on the server; fix any `FIX` line first.
1. Check the footer of the sign-in page shows a version (`… · v1.1-…`). If it doesn't, oauth2-proxy is serving an old template: run `docker compose restart oauth2-proxy` (or `./update.sh`).
2. `curl -s https://<your-host>/api/public` should list the folder. If it is missing, check the folder's `meta.json` has `"access": "public"` and no `"hidden": true`, and that the folder is directly under `CONTENT_DIR`.
3. If `/api/public` answers 401 or 404, nginx or the generator image is older than the sign-in page: `docker compose pull && docker compose up -d`.

### OIDC + nginx-proxy

If you also run behind nginx-proxy, use the additional `docker-compose.oidc-nginx-proxy.yml` overlay. It attaches nginx to the nginx-proxy network and tells oauth2-proxy its public callback URL.

```bash
docker compose \
  -f docker-compose.yml \
  -f docker-compose.oidc.yml \
  -f docker-compose.oidc-nginx-proxy.yml \
  up -d --build
```

Add `VIRTUAL_HOST` to `.env` as with a normal nginx-proxy deployment:

```env
VIRTUAL_HOST=reports.example.com
```

> **Note:** Do not combine `docker-compose.nginx-proxy.yml` with `docker-compose.oidc.yml` directly — use `docker-compose.oidc-nginx-proxy.yml` instead, which also sets oauth2-proxy's public callback URL.

---

## Updating

From the checkout the stack runs from:

```bash
./update.sh
```

It runs `git pull`, `docker compose pull` and `docker compose up -d`, then restarts oauth2-proxy if it is running. That restart matters in OIDC mode: oauth2-proxy reads the sign-in page template (`oauth2-proxy/sign_in.html`, mounted from the checkout) only when it starts, and `up -d` leaves it running when only the template changed, so the old sign-in page would keep being served. The script uses your plain `docker compose` setup, so if you run with overlays, list them in `.env`:

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.oidc.yml
```

It then checks the running setup and prints `FIX` lines for anything wrong; `./update.sh --check` runs only the checks. In OIDC mode nginx must be the front door: if oauth2-proxy proxies to an upstream itself, publishes a port, has `VIRTUAL_HOST`, or an old container elsewhere still has the same `VIRTUAL_HOST`, visitors get the sign-in page for everything, including public folders and `/api/public`. That is the layout before per-folder access, and an old `docker-compose.override.yml` or copied compose file can keep it alive.

The version it prints (e.g. `1.1-60-gabc1234`) is also shown in the footer of the index and of the sign-in page, so you can check which build a browser is seeing. On the sign-in page, the version and the public folder list both come from the generator: if neither shows, see the troubleshooting note under [OIDC / SSO authentication](#oidc--sso-authentication).

## Common commands

```bash
# Start (foreground)
docker compose up --build

# Start (background)
docker compose up -d --build

# Stop
docker compose down

# View logs
docker compose logs -f

# Rebuild after code changes
docker compose build && docker compose up -d
```

### Tests and CI

Every pull request runs `.github/workflows/ci.yml`: the Python tests, shellcheck and `docker compose config` on every overlay, both image builds, an `nginx -t` check of each auth mode, a smoke test of the running stack, and two security suites (a fast one with a stubbed identity provider, and an end-to-end one against a real Keycloak). The last four are plain scripts you can run locally after building:

```bash
docker compose build
sh .github/scripts/check-nginx-modes.sh rorydavidson/easy-static-hoster-nginx:latest
sh .github/scripts/smoke-test.sh
sh .github/scripts/security-test.sh
sh .github/scripts/e2e-security.sh            # extra args go to pytest, e.g. -k traversal
```

**Security tests.** `security-test.sh` starts the OIDC stack with a stub in place of oauth2-proxy (`.github/scripts/security/`), so no identity provider is needed. It fills a content folder with one folder per access mode (plus hidden, malformed, nested, symlinked, root-level, trashed and temporary files), each file holding a unique `SECRET-…` marker. It then asks for every file as six personas: anonymous, a forged cookie, a user outside `OIDC_ALLOWED_GROUP`, two ordinary users and an admin. Any success, or any response containing a marker, where the persona shouldn't have access is a failure. It also tries about 20 path spellings (`//`, `%2e%2e`, `%2F`, case, `;`, `%00`, symlink hops), range and conditional requests, spoofed identity headers, the listings (`/`, `/api/public`, the sign-in page, the `index.html` on disk), short links, the write APIs, and calling the generator directly without its token. Positive controls check that the same files reach the people who should see them, so a broken stack can't pass by refusing everything. `generator/tests/test_security.py` covers the same ground in pytest, without Docker. Set `VERBOSE=1` to list every check.

**End-to-end security tests.** `e2e-security.sh` (`e2e/`) starts the stack in OIDC mode against a throwaway Keycloak with four users (one per finance and support group, an admin, and one outside `OIDC_ALLOWED_GROUP`) and checks, by content and not only status code, that:

- private, group-restricted, admin-only and malformed-ACL folders are served only to the right people, and never to anonymous visitors;
- `meta.json`, `shortlinks.json`, dot-files and temp files are never served, to anyone;
- path traversal, encoding tricks and symlinks cannot reach a restricted file or leave the content root;
- the index and short links reveal nothing about folders the viewer cannot open;
- forged identity headers, and requests that bypass nginx to reach the generator, are refused;
- after files or folders are moved, renamed or swapped, or a `meta.json` is changed, visibility follows the folder the file is in now.

---

## Project structure

```
easyhoster/
├── docker-compose.yml
├── docker-compose.oidc.yml              ← overlay for OIDC / SSO
├── docker-compose.oidc-nginx-proxy.yml  ← overlay for OIDC + nginx-proxy
├── docker-compose.nginx-proxy.yml       ← overlay for nginx-proxy (no OIDC)
├── .env.example
├── content/                        ← your HTML files go here
│   ├── shortlinks.json             ← short link mappings (auto-created)
│   ├── presentations/
│   └── reports/
├── generator/
│   ├── generate.py                 ← index builder + file watcher
│   ├── shortlinks_server.py        ← /s/<code> redirects + upload, mkdir and access APIs
│   ├── access.py                   ← per-folder access control (OIDC mode)
│   ├── branding.py                 ← site logo/banner storage and upload checks
│   ├── entrypoint.sh               ← fixes volume ownership, drops to non-root
│   ├── templates/
│   │   └── index.html.j2           ← index page template
│   └── Dockerfile
├── nginx/
│   ├── nginx.conf
│   ├── favicon.ico                 ← baked into the image
│   ├── entrypoint.sh               ← writes auth config, starts nginx
│   └── Dockerfile
└── oauth2-proxy/
    └── sign_in.html                ← branded OIDC sign-in page template
```
