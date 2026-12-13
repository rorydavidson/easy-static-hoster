"""
Folder-level access control (OIDC mode only).

Each top-level category folder has an access mode, kept in its meta.json:

    "access": "public"         anyone, no sign-in needed
    "access": "authenticated"  any signed-in user (the default)
    "access": "group"          members of "groups": ["finance", ...]
    "access": "private"        the users in "users": ["alice@example.com"]

    "owner": "alice@example.com"   who may change the access (set by the UI
                                   when the folder is created there)

A meta.json with "groups" and/or "users" but no "access" key is treated as
restricted to those (a user matching either list gets in). Members of
OIDC_ADMIN_GROUP can see every folder and change any folder's access.

Group names are compared after stripping one leading "/", so Keycloak's
"Full group path" form ("/finance") and the short form ("finance") are
equivalent. Matching is exact: membership of "/finance/team" does not grant
"/finance". Users are matched case-insensitively against the email, user
name and preferred username oauth2-proxy reports.

Everything fails closed: an unreadable or malformed meta.json, an unknown
access mode, or a group/private folder with an empty list denies access to
everyone except admins until it is fixed.

A folder with no meta.json is open to any signed-in user, unless it was
once restricted (group or private): then losing its meta.json (a botched
rsync, a stray rm) makes it admin-only rather than open to everyone. The
folders seen restricted are kept in CONTENT_DIR/.access-state.json, so this
holds across restarts. Writing a meta.json with "access": "authenticated"
or "public" opens such a folder on purpose.
"""

import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote_to_bytes

log = logging.getLogger(__name__)

PUBLIC = "public"
AUTHENTICATED = "authenticated"
GROUP = "group"
PRIVATE = "private"
DENY = "deny"          # internal: malformed meta.json
MODES = (PUBLIC, AUTHENTICATED, GROUP, PRIVATE)


def normalize_group(name: str) -> str:
    name = name.strip()
    if name.startswith("/"):
        name = name[1:]
    return name


def normalize_user(name: str) -> str:
    return name.strip().lower()


def parse_groups_header(*values: str | None) -> frozenset[str]:
    """Turn one or more comma-separated group header values into a set."""
    groups: set[str] = set()
    for value in values:
        if not value:
            continue
        for part in value.split(","):
            part = normalize_group(part)
            if part:
                groups.add(part)
    return frozenset(groups)


def admin_group() -> str:
    return normalize_group(os.environ.get("OIDC_ADMIN_GROUP", ""))


# ── Identity ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Identity:
    user: str = ""
    email: str = ""
    preferred_username: str = ""
    groups: frozenset[str] = field(default_factory=frozenset)

    @property
    def names(self) -> frozenset[str]:
        return frozenset(
            n for n in (normalize_user(self.user), normalize_user(self.email),
                        normalize_user(self.preferred_username)) if n
        )

    @property
    def principal(self) -> str:
        """The name stored in meta.json for "only me" and ownership."""
        return normalize_user(self.email or self.preferred_username or self.user)

    @property
    def is_admin(self) -> bool:
        admin = admin_group()
        return bool(admin) and admin in self.groups


# ── Folder ACLs (meta.json) ──────────────────────────────────────────────────

@dataclass(frozen=True)
class Acl:
    mode: str = AUTHENTICATED
    groups: frozenset[str] = field(default_factory=frozenset)
    users: frozenset[str] = field(default_factory=frozenset)
    owner: str = ""


OPEN_ACL = Acl()
DENY_ACL = Acl(mode=DENY)


def _str_list(raw: object) -> list[str] | None:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        return raw
    return None


def acl_from_meta(meta: object) -> Acl:
    if not isinstance(meta, dict):
        return DENY_ACL
    groups = _str_list(meta.get("groups"))
    users = _str_list(meta.get("users"))
    owner = meta.get("owner", "")
    if groups is None or users is None or not isinstance(owner, str):
        return DENY_ACL
    g = frozenset(x for x in (normalize_group(v) for v in groups) if x)
    u = frozenset(x for x in (normalize_user(v) for v in users) if x)
    owner = normalize_user(owner)

    mode = meta.get("access")
    if mode is None:
        if "groups" in meta or "users" in meta:
            mode = GROUP if g else PRIVATE   # restricted to the lists given
            if not g and not u:
                return Acl(DENY, owner=owner)
            return Acl(mode, g, u, owner)
        return Acl(AUTHENTICATED, owner=owner)
    if mode not in MODES:
        return Acl(DENY, owner=owner)
    if mode == GROUP and not g:
        return Acl(DENY, owner=owner)
    if mode == PRIVATE and not u:
        return Acl(DENY, owner=owner)
    if mode == GROUP:
        return Acl(GROUP, g, frozenset(), owner)
    if mode == PRIVATE:
        return Acl(PRIVATE, frozenset(), u, owner)
    return Acl(mode, owner=owner)


# ── Folders seen restricted (fail closed when their meta.json goes) ─────────

STATE_FILENAME = ".access-state.json"   # dot-file: never served or indexed

# content dir → names of top-level folders last seen as group/private
_restricted: dict[str, set[str]] = {}
_state_lock = threading.Lock()
_warned_missing: set[str] = set()


def _restricted_folders(content_dir: Path) -> set[str]:
    """The persisted set for this content dir (caller holds _state_lock)."""
    key = str(content_dir)
    names = _restricted.get(key)
    if names is None:
        names = set()
        try:
            data = json.loads((content_dir / STATE_FILENAME).read_text(encoding="utf-8"))
            names = {n for n in data.get("restricted", []) if isinstance(n, str)}
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.warning("Cannot read %s, starting with no remembered restrictions: %s",
                        STATE_FILENAME, exc)
        _restricted[key] = names
    return names


def _remember_restricted(content_dir: Path, folder: str, restricted: bool) -> None:
    with _state_lock:
        names = _restricted_folders(content_dir)
        if (folder in names) == restricted:
            return
        if restricted:
            names.add(folder)
        else:
            names.discard(folder)
        _warned_missing.discard(folder)
        path = content_dir / STATE_FILENAME
        tmp = path.with_name(STATE_FILENAME + ".tmp")
        try:
            tmp.write_text(json.dumps({"restricted": sorted(names)}, indent=2) + "\n",
                           encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("Cannot save %s: %s", STATE_FILENAME, exc)


def _was_restricted(content_dir: Path, folder: str) -> bool:
    with _state_lock:
        return folder in _restricted_folders(content_dir)


def forget_state() -> None:
    """Drop the in-memory copy, so the next check reloads the file."""
    with _state_lock:
        _restricted.clear()
        _warned_missing.clear()


# meta.json path → (file identity, Acl). The identity includes the inode and
# ctime, not just mtime and size: swapping or moving folders whose meta.json
# files share a size and mtime (rsync, tar, cp -p) must not reuse the ACL
# the path had before. ctime cannot be set from user space, and a rename
# or rewrite of the file changes it.
_acl_cache: dict[str, tuple[tuple[int, ...], Acl]] = {}
_acl_lock = threading.Lock()


def folder_acl(content_dir: Path, folder: str) -> Acl:
    """The ACL of a top-level folder.

    Read through the same filesystem nginx serves from, so symlinked or
    case-insensitively matched folder names resolve to the same meta.json.
    """
    if not folder or folder in (".", ".."):
        return OPEN_ACL
    meta_path = content_dir / folder / "meta.json"
    try:
        st = meta_path.stat()
    except (FileNotFoundError, NotADirectoryError):
        # No meta.json, or a file at the content root
        if _was_restricted(content_dir, folder):
            with _state_lock:
                first = folder not in _warned_missing
                _warned_missing.add(folder)
            if first:
                log.warning("%s/ was restricted but has no meta.json now; only admins can "
                            "open it until access is set again", folder)
            return DENY_ACL
        return OPEN_ACL
    except OSError as exc:
        log.warning("Cannot stat %s, denying access: %s", meta_path, exc)
        return DENY_ACL

    key = str(meta_path)
    stamp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    with _acl_lock:
        cached = _acl_cache.get(key)
    if cached and cached[0] == stamp:
        return cached[1]

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as exc:
        # Cached like a good result: logged once, and a fix changes the mtime
        log.warning("Cannot parse %s, denying access to the folder: %s", meta_path, exc)
        meta = None
    acl = acl_from_meta(meta)
    if acl.mode in (GROUP, PRIVATE):
        _remember_restricted(content_dir, folder, True)
    elif acl.mode in (PUBLIC, AUTHENTICATED):
        _remember_restricted(content_dir, folder, False)
    if acl.mode == DENY and meta is not None:
        log.warning("%s: invalid access settings; only admins can open the folder", meta_path)
    with _acl_lock:
        if len(_acl_cache) > 4096:
            _acl_cache.clear()
        _acl_cache[key] = (stamp, acl)
    return acl


def can_access(identity: Identity | None, acl: Acl) -> bool:
    if acl.mode == PUBLIC:
        return True
    if identity is None:
        return False
    if identity.is_admin:
        return True
    if acl.mode == AUTHENTICATED:
        return True
    if acl.owner and acl.owner in identity.names:
        return True  # owners can never lock themselves out
    if acl.mode == DENY:
        return False
    return bool(acl.groups & identity.groups) or bool(acl.users & identity.names)


def can_manage(identity: Identity | None, acl: Acl) -> bool:
    """Admins can change any folder's access; owners can change their own."""
    if identity is None:
        return False
    if identity.is_admin:
        return True
    return bool(acl.owner) and acl.owner in identity.names


# ── Request paths ────────────────────────────────────────────────────────────

class BadPath(ValueError):
    pass


def top_folders_for_uri(content_dir: Path, request_uri: str | bytes) -> list[str]:
    """Top-level folder(s) a request URI would be served from.

    Mirrors nginx's normalisation of $request_uri (decode %XX once, merge
    slashes, resolve "." and ".."), working in bytes so non-UTF-8 names match
    the filesystem exactly. Also returns the top folder of the resolved real
    path when a symlink leads into another folder, so a link cannot be used
    to reach a restricted folder from an open one.
    """
    if isinstance(request_uri, str):
        request_uri = request_uri.encode("utf-8", "surrogateescape")
    path = request_uri.split(b"?", 1)[0]
    if not path.startswith(b"/"):
        raise BadPath("not an origin-form URI")
    raw = unquote_to_bytes(path)
    if b"\x00" in raw:
        raise BadPath("NUL in path")
    parts: list[bytes] = []
    for seg in raw.split(b"/"):
        if seg in (b"", b"."):
            continue
        if seg == b"..":
            if not parts:
                raise BadPath("path escapes the content root")
            parts.pop()
            continue
        parts.append(seg)
    if not parts:
        return []
    names = [os.fsdecode(p) for p in parts]
    folders = [names[0]]

    try:
        root = content_dir.resolve()
        rel = content_dir.joinpath(*names).resolve().relative_to(root)
    except (OSError, ValueError, RuntimeError):
        return folders  # outside the root: not a folder we govern
    if rel.parts and rel.parts[0] != folders[0]:
        folders.append(rel.parts[0])
    return folders


def uri_acls(content_dir: Path, request_uri: str | bytes) -> list[Acl] | None:
    """ACLs of every folder the URI touches; None for a malformed URI."""
    try:
        folders = top_folders_for_uri(content_dir, request_uri)
    except BadPath:
        return None
    return [folder_acl(content_dir, f) for f in folders]


def uri_is_public(content_dir: Path, request_uri: str | bytes) -> bool:
    acls = uri_acls(content_dir, request_uri)
    return bool(acls) and all(a.mode == PUBLIC for a in acls)


def uri_allowed(content_dir: Path, request_uri: str | bytes, identity: Identity | None) -> bool:
    """Every folder the URI touches must allow the user.

    A URI at the content root (no folder) needs a signed-in user. A malformed
    URI is refused for everyone, admins included.
    """
    acls = uri_acls(content_dir, request_uri)
    if acls is None:
        return False
    return all(can_access(identity, a) for a in acls or [OPEN_ACL])


# ── meta.json updates ────────────────────────────────────────────────────────

def write_access(content_dir: Path, folder: str, mode: str,
                 groups: list[str], users: list[str], owner_if_unset: str = "") -> Acl:
    """Atomically set a folder's access fields, keeping its other meta.json keys."""
    if mode not in MODES:
        raise ValueError("unknown access mode")
    meta_path = content_dir / folder / "meta.json"
    meta: dict = {}
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            raise ValueError("meta.json is not a JSON object")
    meta["access"] = mode
    meta.pop("groups", None)
    meta.pop("users", None)
    if mode == GROUP:
        meta["groups"] = sorted({normalize_group(g) for g in groups if normalize_group(g)})
        if not meta["groups"]:
            raise ValueError("choose at least one group")
    if mode == PRIVATE:
        meta["users"] = sorted({normalize_user(u) for u in users if normalize_user(u)})
        if not meta["users"]:
            raise ValueError("no user to restrict the folder to")
    if owner_if_unset and not meta.get("owner"):
        meta["owner"] = normalize_user(owner_if_unset)
    tmp = meta_path.with_name("meta.json.tmp")
    tmp.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, meta_path)
    return acl_from_meta(meta)


# ── Identity from oauth2-proxy ───────────────────────────────────────────────

class IdentityUnavailable(RuntimeError):
    """oauth2-proxy could not be reached or answered unexpectedly."""


_IDENTITY_TTL = 30.0
_identity_cache: dict[str, tuple[float, Identity | None]] = {}
_identity_lock = threading.Lock()


def oauth2_proxy_url() -> str:
    return os.environ.get("OAUTH2_PROXY_URL", "http://oauth2-proxy:4180").rstrip("/")


def identity_from_headers(headers, prefix: str) -> Identity:
    """Build an Identity from X-Auth-Request-* or X-Forwarded-* headers."""
    def get_all(name: str) -> list[str]:
        if hasattr(headers, "get_all"):
            return headers.get_all(name) or []
        return headers.getlist(name)  # werkzeug
    return Identity(
        user=(get_all(f"{prefix}-User") or [""])[0],
        email=(get_all(f"{prefix}-Email") or [""])[0],
        preferred_username=(get_all(f"{prefix}-Preferred-Username") or [""])[0],
        groups=parse_groups_header(*get_all(f"{prefix}-Groups")),
    )


def fetch_identity(cookie: str) -> Identity | None:
    """Ask oauth2-proxy who owns this session cookie.

    Returns None if the session is not valid. Results are cached for a short
    time per cookie so that a page with many assets costs one round trip.
    """
    if not cookie:
        return None
    key = hashlib.sha256(cookie.encode("utf-8", "surrogateescape")).hexdigest()
    now = time.monotonic()
    with _identity_lock:
        hit = _identity_cache.get(key)
        if hit and hit[0] > now:
            return hit[1]

    req = urllib.request.Request(
        f"{oauth2_proxy_url()}/oauth2/auth",
        headers={"Cookie": cookie},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            status, headers = resp.status, resp.headers
    except urllib.error.HTTPError as exc:
        status, headers = exc.code, exc.headers
    except Exception as exc:
        raise IdentityUnavailable(str(exc)) from exc

    if status in (200, 202):
        identity: Identity | None = identity_from_headers(headers, "X-Auth-Request")
        if not identity.names:
            identity = None
    elif status in (401, 403):
        identity = None
    else:
        raise IdentityUnavailable(f"oauth2-proxy answered {status}")

    with _identity_lock:
        if len(_identity_cache) > 4096:
            _identity_cache.clear()
        _identity_cache[key] = (now + _IDENTITY_TTL, identity)
    if identity is not None:
        _log_identity(identity)
    return identity


# principal → (groups, is_admin) last logged, so each change is logged once
_logged_identities: dict[str, tuple[frozenset[str], bool]] = {}


def _log_identity(identity: Identity) -> None:
    """Log a user's groups when first seen or when they change (diagnostics
    for "why am I not an admin?")."""
    state = (identity.groups, identity.is_admin)
    with _identity_lock:
        if _logged_identities.get(identity.principal) == state:
            return
        if len(_logged_identities) > 4096:
            _logged_identities.clear()
        _logged_identities[identity.principal] = state
    log.info("Signed-in user %s: groups [%s], admin: %s%s",
             identity.principal, ", ".join(sorted(identity.groups)) or "none",
             "yes" if identity.is_admin else "no",
             "" if admin_group() else " (OIDC_ADMIN_GROUP not set)")


def clear_caches() -> None:
    forget_state()
    with _acl_lock:
        _acl_cache.clear()
    with _identity_lock:
        _identity_cache.clear()
        _logged_identities.clear()
