"""
EasyHoster shortlinks server — runs as a daemon thread inside the generator
container, now using Flask for better security and production readiness.

GET  /s/<code>         → 302 redirect to the mapped page
POST /api/shortlinks   → set or remove a short link (JSON body; same auth as upload)
POST /api/upload       → upload an HTML file to an existing category folder
                         (only active when BASIC_AUTH env var is set)
POST /api/mkdir        → create a category folder
POST /api/access       → change a folder's access (OIDC; admins and owners)
POST /api/branding/<logo|banner>   → upload the navbar logo or landing banner
DELETE /api/branding/<logo|banner> → remove it (navbar falls back to the default)
                         (admins: OIDC_ADMIN_GROUP in OIDC mode, the
                         BASIC_AUTH user in Basic Auth mode)
POST /api/move         → rename a file and/or move it to another folder
POST /api/delete       → move a file to CONTENT_DIR/.trash/ (Basic Auth
                         credentials; in OIDC mode admins and folder owners)

OIDC mode only, reached through nginx (never directly; GENERATOR_TOKEN):
GET  /_index           → the index, filtered to the categories the viewer
                         may see (see access.py)
GET  /_authz           → nginx auth_request target for every hosted file:
                         204 allowed, 401 sign in first, 403 no access
"""

import base64
import hmac
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote

from flask import Flask, request, jsonify, redirect, Response, make_response
from jinja2 import Environment, FileSystemLoader
from markupsafe import escape

import access
import branding

log = logging.getLogger(__name__)

CONTENT_DIR = Path(os.environ.get("CONTENT_DIR", "/content"))
PORT = 5000

UPLOAD_MAX_BYTES = 10 * 1024 * 1024  # 10 MB

# OIDC mode: oauth2-proxy handles authentication; uploads trust forwarded headers.
_OIDC_MODE = bool(os.environ.get("OIDC_ISSUER_URL", "").strip())

# Optional shared secret nginx sets on internal API requests. When set, only
# requests that carry the matching header (injected by nginx, not reachable from
# outside the container) are accepted in OIDC mode — prevents any other container
# on the Docker network from spoofing X-Forwarded-User to bypass auth.
_GENERATOR_TOKEN = os.environ.get("GENERATOR_TOKEN", "").strip()

# Upload is active when either Basic Auth or OIDC is configured.
_UPLOAD_ENABLED = _OIDC_MODE or bool(os.environ.get("BASIC_AUTH", "").strip())

# Allowed short codes: lowercase letters, digits, hyphens, underscores. 1–50 chars.
_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,49}$")

# File types accepted by the upload endpoint
_ALLOWED_SUFFIXES = {
    ".html",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
}

# Who may make a folder public (no sign-in) in OIDC mode:
#   admin (default) — members of OIDC_ADMIN_GROUP only
#   owner           — also the folder's owner
#   off             — nobody; "public" is not offered
def _public_policy() -> str:
    value = os.environ.get("PUBLIC_FOLDERS", "admin").strip().lower()
    return value if value in ("admin", "owner", "off") else "admin"


# Top-level names nginx routes elsewhere (/api/, /s/, oauth2-proxy's /oauth2/),
# so a category with one of these names could never be browsed
_RESERVED_FOLDERS = {"api", "s", "oauth2", "_branding"}

# Serialises read-modify-write of shortlinks.json across waitress threads
_shortlinks_lock = threading.Lock()

app = Flask(__name__)

TEMPLATE_DIR = Path(__file__).parent / "templates"
_jinja_env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)), autoescape=True)

# Latest full (unfiltered) index context, published by generate.render_index.
# The OIDC index is rendered per request from it, filtered per viewer.
_index_context: dict | None = None
_index_lock = threading.Lock()


# Called after the API changes folders or access, so the index is current
# before the browser reloads (the file watcher alone takes a few seconds)
_rebuild_hook = None


def set_rebuild_hook(fn) -> None:
    global _rebuild_hook
    _rebuild_hook = fn


def _rebuild_now() -> None:
    if _rebuild_hook is None:
        return
    try:
        _rebuild_hook()
    except Exception as exc:
        log.error("Index rebuild after API change failed: %s", exc)


def set_index_context(context: dict) -> None:
    global _index_context
    with _index_lock:
        _index_context = context


def _category_acl(cat: dict) -> access.Acl:
    return access.Acl(
        mode=cat.get("access", access.AUTHENTICATED),
        groups=frozenset(cat.get("groups") or ()),
        users=frozenset(cat.get("users") or ()),
        owner=cat.get("owner", ""),
    )


def filter_context(context: dict, identity: "access.Identity | None") -> dict:
    """Copy of an index context for one viewer (OIDC mode).

    Keeps only the categories the viewer may open and marks the ones whose
    access they may change. identity=None is an anonymous visitor: public
    categories only (also used for the static fallback index on disk).
    """
    categories = []
    for cat in context["categories"]:
        acl = _category_acl(cat)
        if not access.can_access(identity, acl):
            continue
        cat = dict(cat)
        cat["can_manage"] = access.can_manage(identity, acl)
        categories.append(cat)
    filtered = dict(context)
    filtered["categories"] = categories
    filtered["total_pages"] = sum(len(c["pages"]) for c in categories)
    filtered["signed_in"] = identity is not None
    filtered["user_name"] = identity.principal if identity else ""
    filtered["user_groups"] = sorted(identity.groups) if identity else []
    filtered["is_admin"] = bool(identity and identity.is_admin)
    filtered["admin_group"] = access.admin_group()
    filtered["public_folders"] = _public_policy()
    filtered["can_brand"] = bool(identity and identity.is_admin)
    # Anonymous visitors get a read-only index
    filtered["upload_enabled"] = context["upload_enabled"] and identity is not None
    return filtered


def render_index_html(context: dict) -> str:
    return _jinja_env.get_template("index.html.j2").render(**context)


def _is_inside_content_dir(path: Path) -> bool:
    return path.resolve().is_relative_to(CONTENT_DIR.resolve())

def load_shortlinks(content_dir: Path | None = None) -> dict:
    path = (content_dir or CONTENT_DIR) / "shortlinks.json"
    if not path.exists():
        return {}
    try:
        links = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("shortlinks.json parse error: %s", exc)
        return {}
    if not isinstance(links, dict):
        log.warning("shortlinks.json is not a JSON object; ignoring it")
        return {}
    return {k: v for k, v in links.items() if isinstance(v, str)}


def save_shortlinks(links: dict) -> None:
    """Atomically write shortlinks.json."""
    links_file = CONTENT_DIR / "shortlinks.json"
    tmp = links_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(links, indent=2) + "\n", encoding="utf-8")
    tmp.rename(links_file)


def _write_failed(exc: Exception, message: str):
    """500 for a failed write; says what to do when it is file ownership.

    The generator runs as uid 1000 and takes ownership of CONTENT_DIR only
    when it starts, so folders copied in later (scp, rsync) by another
    user cannot be changed from the UI until their owner is fixed.
    """
    if isinstance(exc, PermissionError):
        uid = os.getuid() if hasattr(os, "getuid") else 1000
        log.error("Permission denied writing to the content directory: run "
                  "`chown -R %d:%d` on CONTENT_DIR on the host (or restart the "
                  "generator, which does it at startup)", uid, uid)
        return jsonify({"error": f"{message}: the server cannot write to this folder. "
                                 f"Ask an administrator to give uid {uid} ownership of the "
                                 f"content directory (chown -R {uid}:{uid}) or restart the "
                                 f"generator."}), 500
    return jsonify({"error": message}), 500


def _internal_request_ok() -> bool:
    """In OIDC mode, require the shared secret nginx adds, when one is set."""
    if not _GENERATOR_TOKEN:
        return True
    token = request.headers.get("X-Generator-Token", "")
    return hmac.compare_digest(token.encode("utf-8"), _GENERATOR_TOKEN.encode("utf-8"))


def _api_identity() -> "access.Identity | None":
    """The user nginx authenticated via oauth2-proxy for /api/ (OIDC mode).

    nginx always overwrites these headers from oauth2-proxy's auth response.
    """
    if not _internal_request_ok():
        return None
    identity = access.identity_from_headers(request.headers, "X-Forwarded")
    return identity if identity.names else None


def _cookie_identity() -> "access.Identity | None":
    """The signed-in user, asked of oauth2-proxy with the session cookie.

    Used where anonymous visitors are allowed (index, hosted files, short
    links). Raises access.IdentityUnavailable if oauth2-proxy is down.
    """
    return access.fetch_identity(request.headers.get("Cookie", ""))


def _may_access_path(path: str) -> bool:
    """Folder check for a content path on /api/; always true outside OIDC mode."""
    if not _OIDC_MODE:
        return True
    return access.uri_allowed(CONTENT_DIR, "/" + quote(path.lstrip("/")), _api_identity())


def _check_upload_auth() -> bool:
    """Return True if the request is authenticated.

    In OIDC mode, oauth2-proxy has already validated the session; we just
    verify that the forwarded-user header is present (set by the proxy).
    In Basic Auth mode, the Authorization header is checked as before.
    """
    if _OIDC_MODE:
        return _api_identity() is not None
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
    except Exception:
        return False
    expected = os.environ.get("BASIC_AUTH", "")
    return hmac.compare_digest(decoded.encode("utf-8"), expected.encode("utf-8"))


@app.route('/s/', defaults={'code': ''})
@app.route('/s/<path:code>', methods=['GET'])
def redirect_shortlink(code):
    links = load_shortlinks()
    target = links.get(code)

    # A link into a folder the user cannot open looks like no link at all;
    # an anonymous visitor is sent to sign in first (nginx turns 401 into
    # the sign-in page and brings them back here afterwards)
    if target and _OIDC_MODE:
        if not _internal_request_ok():
            target = None
        else:
            uri = "/" + quote(target.lstrip("/"))
            if not access.uri_is_public(CONTENT_DIR, uri):
                try:
                    identity = _cookie_identity()
                except access.IdentityUnavailable:
                    return Response("Service unavailable\n", 503, mimetype="text/plain")
                if identity is None:
                    return Response("Sign-in required\n", 401, mimetype="text/plain")
                if not access.uri_allowed(CONTENT_DIR, uri, identity):
                    target = None

    if not target:
        resp = make_response(f"Short link '{escape(code)}' not found", 404)
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        return resp

    # URL-encode so non-ASCII chars are safe to send in a Latin-1 HTTP header.
    location = target if target.startswith("/") else f"/{target}"
    location = quote(location, safe="/:@!$&'()*+,;=")
    
    response = redirect(location, code=302)
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route('/api/shortlinks', methods=['POST'])
def handle_shortlink():
    if not _UPLOAD_ENABLED:
        return jsonify({"error": "short link editing not available"}), 403

    if not _check_upload_auth():
        return jsonify({"error": "invalid credentials"}), 401

    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"error": "invalid JSON"}), 400

    page_path = str(data.get("path", "")).strip().lstrip("/")
    code = str(data.get("code", "")).strip().lower()

    if not page_path:
        return jsonify({"error": "path is required"}), 400

    if code and not _CODE_RE.match(code):
        return jsonify({"error": "code must be lowercase letters, digits, hyphens or underscores"}), 400

    if not _may_access_path(page_path):
        return jsonify({"error": "you do not have access to that page"}), 403

    with _shortlinks_lock:
        links = load_shortlinks()

        # Remove any existing code that points to this page
        links = {k: v for k, v in links.items() if v.lstrip("/") != page_path}

        if code:
            if code in links:
                return jsonify({"error": f"'{code}' is already used by another page"}), 409
            links[code] = page_path

        try:
            save_shortlinks(links)
        except Exception as exc:
            log.error("Failed to write shortlinks.json: %s", exc)
            return jsonify({"error": "failed to save"}), 500

    action = f"set to '{code}'" if code else "removed"
    log.info("Shortlink for %s %s", page_path, action)
    return jsonify({"ok": True})


@app.route('/api/upload', methods=['POST'])
def handle_upload():
    if not _UPLOAD_ENABLED:
        return jsonify({"error": "upload not available"}), 403

    if not _check_upload_auth():
        return jsonify({"error": "invalid credentials"}), 401

    # ── Validate folder ───────────────────────────────────────────────────
    # URL-encoded by the index so non-ASCII names survive the HTTP header
    folder = unquote(request.headers.get("X-Folder", "").strip())
    if not folder or "/" in folder or "\\" in folder or folder in (".", ".."):
        return jsonify({"error": "invalid folder"}), 400

    folder_path = CONTENT_DIR / folder
    # Ensure it resolves inside CONTENT_DIR (no path traversal)
    try:
        if not _is_inside_content_dir(folder_path):
            return jsonify({"error": "invalid folder"}), 400
    except Exception:
        return jsonify({"error": "invalid folder"}), 400

    if not folder_path.is_dir():
        return jsonify({"error": f"folder '{folder}' not found"}), 400

    if not _may_access_path(folder + "/"):
        return jsonify({"error": f"folder '{folder}' not found"}), 400

    # ── Validate filename ─────────────────────────────────────────────────
    raw_name = unquote(request.headers.get("X-Filename", "").strip())
    filename = os.path.basename(raw_name)   # strip any path components
    if not filename or filename.startswith("."):
        return jsonify({"error": "invalid filename"}), 400
    if Path(filename).suffix.lower() not in _ALLOWED_SUFFIXES:
        return jsonify({"error": "only HTML and image files are allowed"}), 400

    # ── Read body ─────────────────────────────────────────────────────────
    if request.content_length is None or request.content_length == 0:
        return jsonify({"error": "empty file"}), 400
    if request.content_length > UPLOAD_MAX_BYTES:
        mb = UPLOAD_MAX_BYTES // 1024 // 1024
        return jsonify({"error": f"file too large (max {mb} MB)"}), 400

    data = request.get_data()

    # ── Write atomically ──────────────────────────────────────────────────
    dest = folder_path / filename
    existed = dest.exists()
    # Per-filename temp name, so foo.html and foo.png don't share one
    tmp = folder_path / f"{filename}.upload_tmp"
    try:
        tmp.write_bytes(data)
        tmp.rename(dest)
    except Exception as exc:
        log.error("Upload write failed: %s", exc)
        return _write_failed(exc, "failed to save file")

    verb = "Replaced" if existed else "Uploaded"
    log.info("%s %s in %s/", verb, filename, folder)
    return jsonify({"ok": True, "filename": filename, "folder": folder})


# Deleted files are moved here (a dot-dir: never served, never indexed),
# so a mistake can be undone from the server
TRASH_DIRNAME = ".trash"


def _split_page_path(rel: str) -> "tuple[str, str] | None":
    """'folder/file.ext' → (folder, file), or None if it is not exactly that.

    Neither part may be empty, start with a dot or contain a backslash, and
    the file must be a type uploads accept, so meta.json, shortlinks.json
    and dot-files stay out of reach of the file-management endpoints.
    """
    parts = rel.strip().lstrip("/").split("/")
    if len(parts) != 2 or any(not p or p.startswith(".") or "\\" in p for p in parts):
        return None
    if any(ord(c) < 32 or c == "\x7f" for c in parts[1]):
        return None
    if Path(parts[1]).suffix.lower() not in _ALLOWED_SUFFIXES:
        return None
    return parts[0], parts[1]


def _category_dir(folder: str) -> "Path | None":
    """The category folder's path if it is a real top-level folder, else None."""
    folder_path = CONTENT_DIR / folder
    try:
        if (folder_path.is_dir() and _is_inside_content_dir(folder_path)
                and folder_path.resolve().parent == CONTENT_DIR.resolve()):
            return folder_path
    except OSError:
        pass
    return None


def _repoint_shortlinks(old: str, new: "str | None") -> None:
    """Point short links for `old` at `new`, or drop them if new is None."""
    with _shortlinks_lock:
        links = load_shortlinks()
        updated = {}
        for k, v in links.items():
            if v.lstrip("/") != old:
                updated[k] = v
            elif new is not None:
                updated[k] = ("/" if v.startswith("/") else "") + new
        if updated != links:
            try:
                save_shortlinks(updated)
            except Exception as exc:
                log.error("Could not update short links to %s: %s", old, exc)


@app.route('/api/delete', methods=['POST'])
def handle_delete():
    """Delete a file in a category folder by moving it to .trash/.

    JSON body: {"path": "folder/file.html"}. Short links to the file are
    removed. Only file types the upload endpoint accepts can be deleted, so
    meta.json and other server files are out of reach.
    """
    if not _UPLOAD_ENABLED:
        return jsonify({"error": "delete not available"}), 403
    if not _check_upload_auth():
        return jsonify({"error": "invalid credentials"}), 401

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "invalid JSON"}), 400
    parsed = _split_page_path(str(data.get("path", "")))
    if parsed is None:
        return jsonify({"error": "invalid path"}), 400
    folder, filename = parsed
    rel = f"{folder}/{filename}"

    folder_path = _category_dir(folder)
    if folder_path is None:
        return jsonify({"error": "file not found"}), 404
    target = folder_path / filename

    if _OIDC_MODE:
        identity = _api_identity()
        acl = access.folder_acl(CONTENT_DIR, folder)
        if not access.can_access(identity, acl):
            return jsonify({"error": "file not found"}), 404
        if not access.can_manage(identity, acl):
            return jsonify({"error": "only the folder's owner or an admin can delete files"}), 403
        who = identity.principal if identity else "?"
    else:
        who = "basic-auth user"

    # A symlink is removed itself, never the file it points at
    if not (target.is_file() or target.is_symlink()):
        return jsonify({"error": "file not found"}), 404

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    trash_dir = CONTENT_DIR / TRASH_DIRNAME / stamp / folder
    try:
        trash_dir.mkdir(parents=True, exist_ok=True)
        os.replace(target, trash_dir / filename)
    except Exception as exc:
        log.error("Delete of %s failed: %s", rel, exc)
        return _write_failed(exc, "failed to delete")

    _repoint_shortlinks(rel, None)

    log.info("Deleted %s (moved to %s/%s/) by %s", rel, TRASH_DIRNAME, stamp, who)
    _rebuild_now()
    return jsonify({"ok": True, "path": rel})


# Serialises the exists-check and rename so two moves can't clobber a file
_move_lock = threading.Lock()


@app.route('/api/move', methods=['POST'])
def handle_move():
    """Rename a file, move it to another category folder, or both.

    JSON body: {"from": "folder/old.html", "to": "other/new.html"}. The file
    type cannot change and an existing file is never overwritten. Short links
    follow the file. OIDC: the source folder needs manage rights (a move is a
    delete there) and the destination needs access (as an upload would).
    """
    if not _UPLOAD_ENABLED:
        return jsonify({"error": "move not available"}), 403
    if not _check_upload_auth():
        return jsonify({"error": "invalid credentials"}), 401

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "invalid JSON"}), 400
    src = _split_page_path(str(data.get("from", "")))
    if src is None:
        return jsonify({"error": "invalid source path"}), 400
    dst = _split_page_path(str(data.get("to", "")))
    if dst is None:
        return jsonify({"error": "invalid name: it cannot start with a dot, and must be an HTML or image file"}), 400
    src_rel, dst_rel = "/".join(src), "/".join(dst)
    if Path(src[1]).suffix.lower() != Path(dst[1]).suffix.lower():
        return jsonify({"error": f"the file type cannot change (keep {Path(src[1]).suffix})"}), 400
    if src_rel == dst_rel:
        return jsonify({"error": "nothing to change"}), 400

    src_dir = _category_dir(src[0])
    if src_dir is None:
        return jsonify({"error": "file not found"}), 404
    dst_dir = _category_dir(dst[0])

    if _OIDC_MODE:
        identity = _api_identity()
        src_acl = access.folder_acl(CONTENT_DIR, src[0])
        if not access.can_access(identity, src_acl):
            return jsonify({"error": "file not found"}), 404
        if not access.can_manage(identity, src_acl):
            return jsonify({"error": "only the folder's owner or an admin can move or rename files"}), 403
        if dst_dir is not None and not access.can_access(identity, access.folder_acl(CONTENT_DIR, dst[0])):
            dst_dir = None
        who = identity.principal if identity else "?"
    else:
        who = "basic-auth user"
    if dst_dir is None:
        return jsonify({"error": f"folder '{dst[0]}' not found"}), 400

    source = src_dir / src[1]
    dest = dst_dir / dst[1]
    if not (source.is_file() or source.is_symlink()):
        return jsonify({"error": "file not found"}), 404
    # A relative symlink would point somewhere else from another folder
    if source.is_symlink() and src[0] != dst[0]:
        return jsonify({"error": "a symlink can be renamed but not moved to another folder"}), 400

    with _move_lock:
        # lexists: a dangling symlink still occupies the name
        if os.path.lexists(dest) and not (
                src[0] == dst[0] and src[1].lower() == dst[1].lower()
                and os.path.samefile(source, dest)):
            return jsonify({"error": f"'{dst_rel}' already exists"}), 409
        try:
            os.rename(source, dest)
        except Exception as exc:
            log.error("Move of %s to %s failed: %s", src_rel, dst_rel, exc)
            return _write_failed(exc, "failed to move the file")

    _repoint_shortlinks(src_rel, dst_rel)
    log.info("Moved %s to %s by %s", src_rel, dst_rel, who)
    _rebuild_now()
    return jsonify({"ok": True, "from": src_rel, "to": dst_rel})


@app.route('/api/mkdir', methods=['POST'])
def handle_mkdir():
    if not _UPLOAD_ENABLED:
        return jsonify({"error": "not available"}), 403

    if not _check_upload_auth():
        return jsonify({"error": "invalid credentials"}), 401

    raw_name = unquote(request.headers.get("X-Folder", "").strip())
    # Explicitly prevent slashes or backslashes in category creation
    if "/" in raw_name or "\\" in raw_name:
        return jsonify({"error": "invalid category name"}), 400

    folder_name = os.path.basename(raw_name)   # strip any path components
    if not folder_name or folder_name.startswith(".") or len(folder_name) > 100:
        return jsonify({"error": "invalid category name"}), 400
    if folder_name.lower() in _RESERVED_FOLDERS:
        return jsonify({"error": f"'{folder_name}' is reserved"}), 400

    folder_path = CONTENT_DIR / folder_name
    try:
        # Prevent path traversal (e.g., ../hacked) by parsing safely
        if not _is_inside_content_dir(folder_path):
            return jsonify({"error": "invalid category name"}), 400
    except Exception:
        return jsonify({"error": "invalid category name"}), 400

    if folder_path.exists():
        return jsonify({"error": f"'{folder_name}' already exists"}), 409

    try:
        folder_path.mkdir(parents=False, exist_ok=False)
    except Exception as exc:
        log.error("mkdir failed: %s", exc)
        return _write_failed(exc, "failed to create category")

    if _OIDC_MODE:
        identity = _api_identity()
        if identity is not None:
            try:
                access.write_access(CONTENT_DIR, folder_name, access.AUTHENTICATED,
                                    [], [], owner_if_unset=identity.principal)
            except Exception as exc:
                log.error("Could not record owner of %s/: %s", folder_name, exc)

    log.info("Created category: %s/", folder_name)
    _rebuild_now()
    return jsonify({"ok": True, "folder": folder_name})


@app.route('/api/access', methods=['POST'])
def handle_access():
    """Change a folder's access mode (OIDC mode; admins and folder owners).

    JSON body: {"folder": "...", "access": "private|group|authenticated|public",
                "groups": [...]}   ("groups" only for "group")
    "private" restricts the folder to the user making the change.
    """
    if not _OIDC_MODE:
        return jsonify({"error": "folder access needs OIDC sign-in"}), 403
    identity = _api_identity()
    if identity is None:
        return jsonify({"error": "invalid credentials"}), 401

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "invalid JSON"}), 400
    folder = str(data.get("folder", "")).strip()
    mode = str(data.get("access", "")).strip().lower()
    groups = data.get("groups") or []
    if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
        return jsonify({"error": "groups must be a list of names"}), 400

    if (not folder or "/" in folder or "\\" in folder or folder.startswith(".")
            or not (CONTENT_DIR / folder).is_dir()
            or not _is_inside_content_dir(CONTENT_DIR / folder)):
        return jsonify({"error": "folder not found"}), 404
    current = access.folder_acl(CONTENT_DIR, folder)
    if not access.can_access(identity, current):
        return jsonify({"error": "folder not found"}), 404
    if not access.can_manage(identity, current):
        return jsonify({"error": "only the folder's owner or an admin can change its access"}), 403

    if mode not in access.MODES:
        return jsonify({"error": "unknown access mode"}), 400
    if mode == access.PUBLIC:
        policy = _public_policy()
        if policy == "off" or (policy == "admin" and not identity.is_admin):
            return jsonify({"error": "you are not allowed to make folders public"}), 403
    if mode == access.GROUP and not identity.is_admin:
        # Non-admins may only share with groups they belong to themselves
        wanted = {access.normalize_group(g) for g in groups}
        if not wanted <= identity.groups:
            return jsonify({"error": "you can only choose groups you are a member of"}), 403

    try:
        acl = access.write_access(
            CONTENT_DIR, folder, mode, groups,
            [identity.principal] if mode == access.PRIVATE else [],
            owner_if_unset=identity.principal,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        log.error("Failed to write access for %s/: %s", folder, exc)
        return _write_failed(exc, "failed to save")

    log.info("Access for %s/ set to %s by %s", folder, mode, identity.principal)
    _rebuild_now()
    return jsonify({"ok": True, "access": acl.mode, "groups": sorted(acl.groups),
                    "users": sorted(acl.users)})


def _check_branding_admin():
    """None if the caller may change site branding, else an error response.

    OIDC: members of OIDC_ADMIN_GROUP only. Basic Auth: the BASIC_AUTH user,
    who already manages everything. No auth: nobody (edit content/.site/).
    """
    if not _UPLOAD_ENABLED:
        return jsonify({"error": "branding changes need sign-in to be configured"}), 403
    if _OIDC_MODE:
        identity = _api_identity()
        if identity is None:
            return jsonify({"error": "invalid credentials"}), 401
        if not identity.is_admin:
            return jsonify({"error": "only admins can change the site logo and banner"}), 403
        return None
    if not _check_upload_auth():
        return jsonify({"error": "invalid credentials"}), 401
    return None


@app.route('/api/branding/<kind>', methods=['POST', 'DELETE'])
def handle_branding(kind):
    """Upload (POST, raw body + X-Filename) or remove (DELETE) a logo/banner."""
    denied = _check_branding_admin()
    if denied is not None:
        return denied
    if kind not in branding.KINDS:
        return jsonify({"error": "unknown branding item"}), 404

    if request.method == 'DELETE':
        try:
            removed = branding.remove(CONTENT_DIR, kind)
        except Exception as exc:
            log.error("Failed to remove %s: %s", kind, exc)
            return jsonify({"error": "failed to remove"}), 500
        if removed:
            log.info("Site %s removed", kind)
            _rebuild_now()
        return jsonify({"ok": True, "removed": removed})

    filename = os.path.basename(unquote(request.headers.get("X-Filename", "").strip()))
    if request.content_length is None or request.content_length == 0:
        return jsonify({"error": "empty file"}), 400
    if request.content_length > branding.MAX_BYTES:
        mb = branding.MAX_BYTES // 1024 // 1024
        return jsonify({"error": f"image too large (max {mb} MB)"}), 400
    try:
        branding.save(CONTENT_DIR, kind, filename, request.get_data())
    except branding.BrandingError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        log.error("Failed to save %s: %s", kind, exc)
        return jsonify({"error": "failed to save"}), 500

    log.info("Site %s updated (%s)", kind, filename)
    _rebuild_now()
    return jsonify({"ok": True, "url": branding.public_url(CONTENT_DIR, kind)})


@app.route('/_index', methods=['GET'])
def oidc_index():
    """Per-user index (OIDC mode). nginx routes / and /index.html here.

    Anonymous visitors are sent to the sign-in page (401), which lists the
    public folders itself (from /api/public), so it is the one landing page.
    """
    if not _OIDC_MODE or not _internal_request_ok():
        return Response("Not found\n", 404, mimetype="text/plain")
    with _index_lock:
        context = _index_context
    if context is None:
        return Response("Starting up, please retry\n", 503, mimetype="text/plain")
    try:
        identity = _cookie_identity()
    except access.IdentityUnavailable as exc:
        log.error("Index: oauth2-proxy unavailable: %s", exc)
        return Response("Service unavailable\n", 503, mimetype="text/plain")
    if identity is None:
        return Response("Sign-in required\n", 401, mimetype="text/plain")
    view = filter_context(context, identity)
    resp = make_response(render_index_html(view), 200)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    # Differs per user: never let a shared cache keep it
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@app.route('/api/public', methods=['GET'])
def public_folders():
    """Public folders and their pages, for the sign-in page (OIDC mode).

    Needs no sign-in: it lists only what anyone may already open.
    """
    if not _OIDC_MODE or not _internal_request_ok():
        return jsonify({"error": "not found"}), 404
    with _index_lock:
        context = _index_context
    if context is None:
        return jsonify({"error": "starting up"}), 503
    view = filter_context(context, None)
    resp = jsonify({
        "open_new_tab": view.get("open_new_tab", True),
        "version": view.get("version", ""),
        "categories": [
            {
                "title": c["title"],
                "pages": [
                    {"title": p["title"], "path": p["path"], "modified": p["modified"]}
                    for p in c["pages"]
                ],
            }
            for c in view["categories"]
        ],
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route('/_authz', methods=['GET'])
def authz():
    """nginx auth_request target for hosted files (OIDC mode).

    X-Original-URI carries nginx's raw $request_uri; the session cookie comes
    with the subrequest. 204 allowed, 401 sign in first, 403 no access.
    X-Folder-Access: public lets nginx sandbox pages anyone can load.
    """
    if not _OIDC_MODE or not _internal_request_ok():
        return Response(status=403)
    # WSGI decodes headers as latin-1; encoding back gives nginx's raw bytes
    uri = request.headers.get("X-Original-URI", "").encode("latin-1", "replace")
    if access.uri_is_public(CONTENT_DIR, uri):
        resp = Response(status=204)
        resp.headers["X-Folder-Access"] = "public"
        return resp
    try:
        identity = _cookie_identity()
    except access.IdentityUnavailable as exc:
        log.error("Access check failed, oauth2-proxy unavailable: %s", exc)
        return Response(status=503)
    if identity is None:
        return Response(status=401)
    if access.uri_allowed(CONTENT_DIR, uri, identity):
        return Response(status=204)
    return Response(status=403)


def start(content_dir: Path | None = None) -> None:
    global CONTENT_DIR
    if content_dir is not None:
        CONTENT_DIR = content_dir

    links_file = CONTENT_DIR / "shortlinks.json"
    if not links_file.exists():
        try:
            links_file.write_text("{}\n", encoding="utf-8")
            log.info("Created empty shortlinks.json")
        except Exception as exc:
            log.warning("Could not create shortlinks.json: %s", exc)

    log.info("Shortlinks server starting on port %d with waitress", PORT)
    from waitress import serve
    if _OIDC_MODE:
        if access.admin_group():
            log.info("Folder admins: members of OIDC group '%s'", access.admin_group())
        else:
            log.warning("OIDC_ADMIN_GROUP is not set: nobody can change the access "
                        "of folders that have no owner")
    if _OIDC_MODE and not _GENERATOR_TOKEN:
        log.warning("GENERATOR_TOKEN is not set: any container on the Docker "
                    "network could forge identity headers to the generator")
    # Every hosted file is access-checked here in OIDC mode, so allow more
    # concurrent requests than waitress's default of 4
    serve(app, host="0.0.0.0", port=PORT, threads=16)
