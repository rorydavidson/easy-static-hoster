"""Security regressions: nothing outside a public folder is readable by
anyone it was not shared with, however it is asked for.

The end-to-end version (real nginx, every path spelling over HTTP) is
.github/scripts/security-test.sh; these tests pin the generator's decisions
so a regression shows up without Docker.
"""
import json
import os
import posixpath
from urllib.parse import unquote

import pytest

import access
import shortlinks_server
# Fixtures are shared with test_access (pytest finds them by name here)
from test_access import (  # noqa: F401
    ALICE, BOB, CAROL, TOKEN, _env, as_user, authz, client, content, cookie,
    cookie_identity,
)

ANON = None
PERSONAS = {"anon": ANON, "bob": BOB, "alice": ALICE, "carol": CAROL}

# folder → personas who may read its files (see the content fixture)
READERS = {
    "pub":    {"anon", "bob", "alice", "carol"},
    "open":   {"bob", "alice", "carol"},
    "fin":    {"alice", "carol"},
    "mine":   {"alice", "carol"},
    "legacy": {"bob", "carol"},
    "owned":  {"bob", "carol"},        # owner + admin
    "bad":    {"carol"},               # malformed meta.json: admins only
}


@pytest.fixture
def tree(content):
    """The shared fixture plus assets, nested files and symlinks."""
    for folder in READERS:
        d = content / folder
        d.mkdir(exist_ok=True)
        (d / "page.html").write_text(f"<title>T-{folder}</title>")
        (d / "data.json").write_text("{}")
        (d / "img.png").write_bytes(b"\x89PNG")
        (d / "sub").mkdir(exist_ok=True)
        (d / "sub" / "deep.html").write_text("x")
    (content / "root.html").write_text("x")
    (content / "hidden").mkdir()
    (content / "hidden" / "meta.json").write_text(
        json.dumps({"access": "group", "groups": ["finance"], "hidden": True}))
    (content / "hidden" / "page.html").write_text("<title>T-hidden</title>")
    os.symlink("../fin/page.html", content / "pub" / "to-fin.html")
    os.symlink("../mine", content / "pub" / "mine-dir")
    os.symlink("page.html", content / "pub" / "to-self.html")
    return content


def _allowed(client, uri, who):
    return authz(client, uri, who).status_code == 204  # nginx then serves the file


# ── Every file, every persona ────────────────────────────────────────────────

@pytest.mark.parametrize("folder", sorted(READERS))
@pytest.mark.parametrize("name", ["page.html", "data.json", "img.png", "sub/deep.html"])
@pytest.mark.parametrize("who", sorted(PERSONAS))
def test_access_matrix(client, tree, cookie_identity, folder, name, who):
    expected = who in READERS[folder]
    assert _allowed(client, f"/{folder}/{name}", None if who == "anon" else who) is expected


@pytest.mark.parametrize("who,expected", [("anon", False), ("bob", True), ("carol", True)])
def test_content_root_needs_sign_in(client, tree, cookie_identity, who, expected):
    assert _allowed(client, "/root.html", None if who == "anon" else who) is expected


def test_hidden_only_hides_from_index(client, tree, cookie_identity):
    assert not _allowed(client, "/hidden/page.html", None)
    assert not _allowed(client, "/hidden/page.html", "bob")
    assert _allowed(client, "/hidden/page.html", "alice")


# ── Alternative spellings never widen access ─────────────────────────────────

def _spellings(folder, name="page.html"):
    up = folder.upper()
    return [
        f"/{folder}//{name}", f"//{folder}/{name}", f"/./{folder}/{name}", f"/{folder}/./{name}",
        f"/pub/../{folder}/{name}", f"/pub/%2e%2e/{folder}/{name}", f"/pub/%2E%2E/{folder}/{name}",
        f"/pub%2F..%2F{folder}%2F{name}", f"/%{ord(folder[0]):02x}{folder[1:]}/{name}",
        f"/{folder}%2F{name}", f"/{folder}/{name}?x=/pub/page.html", f"/{folder}/{name}/",
        f"/{up}/{name}", f"/pub/to-self.html/../../{folder}/{name}",
        f"/{folder}/{name}%00", f"/pub/..%2f{folder}/{name}", f"/pub/%252e%252e/{folder}/{name}",
        f"/pub/sub/../../{folder}/{name}", f"/../{folder}/{name}", f"/pub/../../{folder}/{name}",
    ]


def _nginx_serves(tree, uri):
    """The real file nginx would send for a URI (decode once, normalise), or None."""
    raw = unquote(uri.split("?", 1)[0])
    if "\x00" in raw:
        return None
    rel = posixpath.normpath("/" + raw).lstrip("/")
    target = tree / rel
    return target.resolve() if rel and target.is_file() else None


@pytest.mark.parametrize("folder", ["fin", "mine", "open", "bad"])
@pytest.mark.parametrize("who", ["anon", "bob"])
def test_path_spellings_never_widen_access(client, tree, cookie_identity, folder, who):
    """authz may only say yes where nginx would not serve the restricted file.

    Some spellings are allowed but harmless: /FIN/ is a different, missing
    folder on a case-sensitive filesystem (and reads fin/meta.json on a
    case-insensitive one), and %252e%252e is a literal folder name in pub.
    """
    if who in READERS[folder]:
        pytest.skip("persona may read this folder")
    secret = (tree / folder).resolve()
    for uri in _spellings(folder):
        if _allowed(client, uri, None if who == "anon" else who):
            served = _nginx_serves(tree, uri)
            assert served is None or secret not in served.parents, uri


def test_case_variant_reads_the_same_meta_json(tree):
    """On a case-insensitive filesystem /FIN/ must get fin's ACL, not the default.

    folder_acl looks meta.json up through the filesystem, so it does: simulate
    one by making FIN an alias of fin.
    """
    os.symlink("fin", tree / "FIN")
    assert access.folder_acl(tree, "FIN").mode == access.GROUP


@pytest.mark.parametrize("uri", ["/pub/to-fin.html", "/pub/mine-dir/page.html",
                                 "/pub/mine-dir/../../fin/page.html"])
def test_symlinks_out_of_a_public_folder(client, tree, cookie_identity, uri):
    assert not _allowed(client, uri, None)
    assert not _allowed(client, uri, "bob")
    assert _allowed(client, uri, "carol")


def test_symlink_to_same_folder_still_public(client, tree, cookie_identity):
    assert _allowed(client, "/pub/to-self.html", None)


def test_malformed_uris_refused_even_for_admins(client, tree, cookie_identity):
    for uri in ["/../fin/page.html", "/fin/page.html%00", "fin/page.html", ""]:
        assert not _allowed(client, uri, "carol"), uri


# ── Client-supplied identity is never trusted ────────────────────────────────

SPOOFED = {
    "X-Forwarded-User": "carol", "X-Forwarded-Email": "carol@example.com",
    "X-Forwarded-Groups": "admins", "X-Forwarded-Preferred-Username": "carol",
    "X-Auth-Request-Email": "carol@example.com", "X-Auth-Request-Groups": "admins",
    "X-Auth-Request-User": "carol",
}


def test_authz_ignores_identity_headers(client, tree, cookie_identity):
    cookie(client, None)
    r = client.get("/_authz", headers={"X-Original-URI": "/fin/page.html",
                                       "X-Generator-Token": TOKEN, **SPOOFED})
    assert r.status_code != 200


@pytest.mark.parametrize("path", ["/_authz", "/_index", "/api/public"])
@pytest.mark.parametrize("token", [None, "", "wrong", TOKEN + "x"])
def test_internal_endpoints_need_the_token(client, tree, cookie_identity, path, token):
    cookie(client, "carol")
    headers = {"X-Original-URI": "/fin/page.html", **SPOOFED}
    if token is not None:
        headers["X-Generator-Token"] = token
    r = client.get(path, headers=headers)
    assert r.status_code in (401, 403, 404)
    assert b"T-fin" not in r.data


# ── Listings never name what the viewer can't open ──────────────────────────

RESTRICTED_TITLES = [b"T-fin", b"T-mine", b"T-bad", b"T-hidden", b"T-open", b"T-legacy", b"T-owned"]


def _set_context(tree, monkeypatch):
    import generate
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://idp.invalid")
    monkeypatch.setattr(generate, "oidc_logout_url", lambda: "")
    ctx = generate.build_context(tree, "T")
    shortlinks_server.set_index_context(ctx)
    return ctx


def test_public_listing_and_disk_index(client, tree, monkeypatch):
    ctx = _set_context(tree, monkeypatch)
    r = client.get("/api/public", headers={"X-Generator-Token": TOKEN})
    assert r.status_code == 200
    paths = [p["path"] for c in r.get_json()["categories"] for p in c["pages"]]
    assert paths and all(p.startswith("pub/") for p in paths)
    assert "pub/to-fin.html" not in paths
    for title in RESTRICTED_TITLES:
        assert title not in r.data
    # What generate.py writes to content/index.html in OIDC mode
    disk = shortlinks_server.render_index_html(shortlinks_server.filter_context(ctx, None)).encode()
    for title in RESTRICTED_TITLES + [b"fin/", b"mine/", b"hidden/"]:
        assert title not in disk, title


def test_anonymous_index_is_sign_in(client, tree, cookie_identity, monkeypatch):
    _set_context(tree, monkeypatch)
    cookie(client, None)
    r = client.get("/_index", headers={"X-Generator-Token": TOKEN, **SPOOFED})
    assert r.status_code == 401
    for title in RESTRICTED_TITLES:
        assert title not in r.data


@pytest.mark.parametrize("who,hidden", [
    ("bob", [b"T-fin", b"T-mine", b"T-bad", b"T-hidden"]),
    ("alice", [b"T-bad", b"T-legacy", b"T-owned", b"T-hidden"]),
])
def test_signed_in_index_hides_other_folders(client, tree, cookie_identity, monkeypatch, who, hidden):
    _set_context(tree, monkeypatch)
    cookie(client, who)
    html = client.get("/_index", headers={"X-Generator-Token": TOKEN}).data
    for title in hidden:
        assert title not in html, title


# ── Short links and write APIs ───────────────────────────────────────────────

def test_short_links_into_restricted_folders(client, tree, cookie_identity):
    (tree / "shortlinks.json").write_text(json.dumps({"f": "fin/page.html", "p": "pub/page.html"}))
    h = {"X-Generator-Token": TOKEN}
    cookie(client, None)
    r = client.get("/s/f", headers=h)
    assert r.status_code == 401 and b"fin" not in r.data
    cookie(client, "bob")
    r = client.get("/s/f", headers=h)
    assert r.status_code == 404 and b"fin" not in r.data
    cookie(client, None)
    assert client.get("/s/p", headers=h).status_code == 302


@pytest.mark.parametrize("endpoint,body", [
    ("/api/move", {"from": "fin/page.html", "to": "pub/stolen.html"}),
    ("/api/move", {"from": "mine/page.html", "to": "pub/stolen.html"}),
    ("/api/delete", {"path": "fin/page.html"}),
    ("/api/access", {"folder": "fin", "access": "public"}),
    ("/api/shortlinks", {"path": "fin/page.html", "code": "leak"}),
])
def test_write_apis_cannot_expose_restricted_files(client, tree, endpoint, body):
    for identity in (None, BOB):
        r = client.post(endpoint, headers=as_user(identity), json=body)
        assert r.status_code in (401, 403, 404), (endpoint, identity)
    assert (tree / "fin" / "page.html").exists() and (tree / "mine" / "page.html").exists()
    assert not (tree / "pub" / "stolen.html").exists()
    assert json.loads((tree / "fin" / "meta.json").read_text())["access"] == "group"


def test_upload_cannot_be_used_to_overwrite_restricted_files(client, tree):
    r = client.post("/api/upload", headers={**as_user(BOB), "X-Folder": "fin",
                                            "X-Filename": "page.html"}, data=b"pwned")
    assert r.status_code in (400, 403, 404)
    assert (tree / "fin" / "page.html").read_text() == "<title>T-fin</title>"


def test_owner_cannot_move_files_into_folder_they_cannot_see(client, tree):
    # Bob owns "owned" but is not in finance: he cannot drop files into fin
    r = client.post("/api/move", headers=as_user(BOB),
                    json={"from": "owned/page.html", "to": "fin/planted.html"})
    assert r.status_code in (400, 403, 404)
    assert not (tree / "fin" / "planted.html").exists()
