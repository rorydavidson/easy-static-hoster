"""Fixtures for the end-to-end security suite.

Runs inside the `runner` container of docker-compose.e2e.yml, on the same
Docker network as nginx, the generator, oauth2-proxy and Keycloak. The
content volume is mounted at $CONTENT so tests can lay out folders and
move files the way an operator would with mv, rsync or scp.
"""

import html
import http.client
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import requests

BASE_URL = os.environ.get("BASE_URL", "http://nginx:8080")
GENERATOR_URL = os.environ.get("GENERATOR_URL", "http://generator:5000")
CONTENT = Path(os.environ.get("CONTENT", "/content"))

PASSWORDS = {
    "alice": "alice-e2e-pw",      # easyhoster-users, finance
    "bob": "bob-e2e-pw",          # easyhoster-users, support
    "carol": "carol-e2e-pw",      # easyhoster-users, easyhoster-admins
    "mallory": "mallory-e2e-pw",  # finance only: not in the allowed group
}


# ── HTTP ─────────────────────────────────────────────────────────────────────

@dataclass
class Resp:
    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


def raw_request(path: str, *, cookie: str | None = None, method: str = "GET",
                headers: dict[str, str] | None = None, body: bytes | None = None,
                base: str = BASE_URL) -> Resp:
    """Send `path` exactly as written (no dot-segment or %-normalisation,
    which requests/urllib3 would apply), retrying while rate limited.

    A 429 is never a result: the suite runs every request from one IP, so
    nginx's limits would otherwise turn "allowed" into a false failure and,
    worse, "denied" into a false pass.
    """
    url = urlsplit(base)
    hdrs = {"Host": url.netloc, "Connection": "close", **(headers or {})}
    if cookie:
        hdrs["Cookie"] = cookie
    deadline = time.monotonic() + 120
    while True:
        conn = http.client.HTTPConnection(url.hostname, url.port or 80, timeout=20)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for k, v in hdrs.items():
                conn.putheader(k, v)
            if body is not None:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            r = conn.getresponse()
            resp = Resp(r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        finally:
            conn.close()
        if resp.status != 429:
            return resp
        if time.monotonic() > deadline:
            raise AssertionError(f"still rate limited after 120 s: {method} {path}")
        # The /api/ zone refills one request every 6 s
        time.sleep(1 if not path.startswith("/api/") else 6)


def marker(name: str) -> str:
    """Unique text placed in each seeded file, to spot it in any response."""
    return f"E2E-MARKER::{name}::"


def page(name: str) -> str:
    return f"<!doctype html><html><head><title>{name}</title></head><body>{marker(name)}</body></html>\n"


def assert_denied(resp: Resp, name: str, what: str = "") -> None:
    """The response must not serve the file, whatever the error code."""
    label = what or name
    assert resp.status in (400, 401, 403, 404), f"{label}: served with {resp.status}"
    assert marker(name).encode() not in resp.body, f"{label}: content leaked in error body"
    assert name.encode() not in resp.headers.get("location", "").encode(), f"{label}: redirected to it"


def assert_served(resp: Resp, name: str, what: str = "") -> None:
    assert resp.status == 200, f"{what or name}: expected 200, got {resp.status}"
    assert marker(name).encode() in resp.body, f"{what or name}: wrong content"


# ── Sign-in through Keycloak ─────────────────────────────────────────────────

class LoginFailed(Exception):
    pass


def _get(session: requests.Session, url: str, **kw) -> requests.Response:
    for _ in range(60):
        r = session.get(url, timeout=20, **kw)
        if r.status_code != 429:
            return r
        time.sleep(1)
    raise AssertionError(f"rate limited: {url}")


def login(user: str) -> str:
    """Sign in the way a browser does; returns the Cookie header for nginx."""
    s = requests.Session()
    r = _get(s, f"{BASE_URL}/oauth2/start?rd=%2F")
    form = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', r.text)
    if not form:
        raise LoginFailed(f"no Keycloak login form (status {r.status_code})")
    r = s.post(html.unescape(form.group(1)), timeout=20,
               data={"username": user, "password": PASSWORDS[user], "credentialId": ""})
    for _ in range(60):
        if r.status_code != 429:
            break
        time.sleep(1)
        r = _get(s, r.url)
    cookies = {c.name: c.value for c in s.cookies if c.name.startswith("_easyhoster_oidc")}
    if r.status_code != 200 or not cookies:
        raise LoginFailed(f"sign-in for {user} ended with {r.status_code}, cookies {sorted(cookies)}")
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


@pytest.fixture(scope="session")
def cookies(content) -> dict[str, str | None]:
    """Session cookies for the test users; None is the anonymous visitor."""
    return {"anon": None, **{u: login(u) for u in ("alice", "bob", "carol")}}


# ── Content ──────────────────────────────────────────────────────────────────

FOLDERS = {
    # folder: (meta.json or None, {file: body})
    "public-docs": ({"access": "public"}, ["welcome.html"]),
    "staff-only": (None, ["handbook.html"]),
    "finance-reports": ({"access": "group", "groups": ["finance"]},
                        ["q3.html", "chart.png", "data.json", "deep/nested/ledger.html"]),
    # Same meta.json length as finance-reports: see the folder swap test
    "support-tickets": ({"access": "group", "groups": ["support"]}, ["queue.html"]),
    "alice-private": ({"access": "private", "users": ["alice@example.test"]}, ["diary.html"]),
    "admin-console": ({"access": "group", "groups": ["/easyhoster-admins"]}, ["settings.html"]),
    "broken-acl": ("{not json", ["stuff.html"]),
}


def write_folder(name: str, meta, files) -> None:
    d = CONTENT / name
    d.mkdir(parents=True, exist_ok=True)
    if meta is not None:
        (d / "meta.json").write_text(meta if isinstance(meta, str) else json.dumps(meta))
    for f in files:
        p = d / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(page(f"{name}/{f}"))


def wait_for(predicate, what: str, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture(scope="session")
def content() -> Path:
    for child in CONTENT.iterdir():
        if child.name in ("index.html", "shortlinks.json"):
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()

    for name, (meta, files) in FOLDERS.items():
        write_folder(name, meta, files)

    pub = CONTENT / "public-docs"
    # Files that must never be served, even from a public folder
    (pub / ".env").write_text(marker("public-docs/.env"))
    (pub / ".hidden").mkdir()
    (pub / ".hidden" / "notes.html").write_text(page("public-docs/.hidden/notes.html"))
    (pub / "draft.html.tmp").write_text(page("public-docs/draft.html.tmp"))
    (pub / "big.html.upload_tmp").write_text(page("public-docs/big.html.upload_tmp"))
    # Symlinks from a public folder into a restricted one
    (pub / "sneaky.html").symlink_to("../finance-reports/q3.html")
    (pub / "sneaky-dir").symlink_to("../finance-reports")
    # Site branding: only /_branding/logo and /_branding/banner are public
    site = CONTENT / ".site"
    site.mkdir()
    (site / "logo.png").write_text(marker(".site/logo.png"))
    (site / "notes.txt").write_text(marker(".site/notes.txt"))
    (site / "banner.html").write_text(page(".site/banner.html"))
    # Content root: config, dotfiles and a stray page
    (CONTENT / ".env").write_text(marker(".env"))
    (CONTENT / ".git").mkdir()
    (CONTENT / ".git" / "config").write_text(marker(".git/config"))
    (CONTENT / "root-notes.html").write_text(page("root-notes.html"))
    (CONTENT / "shortlinks.json").write_text(json.dumps({
        "pub": "public-docs/welcome.html",
        "fin": "finance-reports/q3.html",
        "priv": "alice-private/diary.html",
    }) + "\n")

    # The generator picks changes up by polling; wait for the index
    wait_for(lambda: b"welcome.html" in raw_request("/api/public").body,
             "the index to list the seeded content")
    return CONTENT


@pytest.fixture
def area(content, request):
    """A unique folder-name prefix per test, removed afterwards."""
    prefix = re.sub(r"[^a-z0-9]+", "-", request.node.name.lower()).strip("-")[:40]
    yield prefix
    for child in CONTENT.iterdir():
        if child.name.startswith(prefix):
            shutil.rmtree(child, ignore_errors=True)
