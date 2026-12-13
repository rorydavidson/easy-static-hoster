import json
import os

import pytest

import access
import shortlinks_server
from access import Acl, Identity
from shortlinks_server import app


ALICE = Identity(user="alice-sub", email="Alice@Example.com", preferred_username="alice",
                 groups=frozenset({"users", "finance"}))
BOB = Identity(user="bob-sub", email="bob@example.com", groups=frozenset({"users", "sales"}))
CAROL = Identity(email="carol@example.com", groups=frozenset({"users", "admins"}))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("OIDC_ADMIN_GROUP", "/admins")
    monkeypatch.delenv("PUBLIC_FOLDERS", raising=False)
    access.clear_caches()
    yield
    access.clear_caches()


@pytest.fixture
def content(tmp_path):
    c = tmp_path / "content"
    c.mkdir()
    for name, meta in {
        "open": None,
        "pub": {"access": "public"},
        "fin": {"access": "group", "groups": ["/finance"]},
        "mine": {"access": "private", "users": ["ALICE@example.com"]},
        "legacy": {"groups": ["sales"]},
        "owned": {"access": "group", "groups": ["nobody"], "owner": "bob@example.com"},
    }.items():
        (c / name).mkdir()
        (c / name / "page.html").write_text("<title>x</title>")
        if meta is not None:
            (c / name / "meta.json").write_text(json.dumps(meta))
    (c / "bad").mkdir()
    (c / "bad" / "meta.json").write_text("{not json")
    return c


# ── ACL parsing ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("meta,mode", [
    ({}, access.AUTHENTICATED),
    ({"title": "x"}, access.AUTHENTICATED),
    ({"access": "public"}, access.PUBLIC),
    ({"access": "group", "groups": ["a"]}, access.GROUP),
    ({"access": "group", "groups": []}, access.DENY),
    ({"access": "private", "users": []}, access.DENY),
    ({"access": "everyone"}, access.DENY),
    ({"groups": "a"}, access.GROUP),
    ({"groups": [1]}, access.DENY),
    ({"groups": []}, access.DENY),
    ({"users": ["a@b"]}, access.PRIVATE),
    ([], access.DENY),
    (None, access.DENY),
])
def test_acl_from_meta(meta, mode):
    assert access.acl_from_meta(meta).mode == mode


def test_group_names_normalised():
    acl = access.acl_from_meta({"access": "group", "groups": ["/finance", " sales "]})
    assert acl.groups == {"finance", "sales"}
    assert access.parse_groups_header("/a,b", "/c") == {"a", "b", "c"}


# ── Decisions ────────────────────────────────────────────────────────────────

def test_can_access_matrix():
    pub = Acl(access.PUBLIC)
    auth = Acl(access.AUTHENTICATED)
    fin = Acl(access.GROUP, groups=frozenset({"finance"}))
    mine = Acl(access.PRIVATE, users=frozenset({"alice@example.com"}))
    deny = Acl(access.DENY)
    assert access.can_access(None, pub)
    assert not access.can_access(None, auth)
    assert access.can_access(BOB, auth)
    assert access.can_access(ALICE, fin) and not access.can_access(BOB, fin)
    assert access.can_access(ALICE, mine) and not access.can_access(BOB, mine)
    assert not access.can_access(BOB, deny)
    # Admins see everything, including broken folders
    assert access.can_access(CAROL, fin) and access.can_access(CAROL, mine)
    assert access.can_access(CAROL, deny)


def test_subgroup_does_not_grant_parent():
    sub = Identity(email="d@x", groups=frozenset({"finance/team"}))
    assert not access.can_access(sub, Acl(access.GROUP, groups=frozenset({"finance"})))


def test_owner_always_has_access_and_can_manage():
    acl = Acl(access.GROUP, groups=frozenset({"nobody"}), owner="bob@example.com")
    assert access.can_access(BOB, acl)
    assert access.can_manage(BOB, acl)
    assert not access.can_manage(ALICE, acl)
    assert access.can_manage(CAROL, acl)
    assert not access.can_manage(None, acl)
    assert not access.can_manage(BOB, Acl())  # no owner: admins only


def test_no_admin_group_configured(monkeypatch):
    monkeypatch.delenv("OIDC_ADMIN_GROUP")
    assert not CAROL.is_admin


# ── URI → folder ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("uri,folders", [
    ("/fin/page.html", ["fin"]),
    ("/fin/page.html?x=1", ["fin"]),
    ("//fin//page.html", ["fin"]),
    ("/./fin/page.html", ["fin"]),
    ("/pub/../fin/page.html", ["fin"]),
    ("/pub/%2e%2e/fin/page.html", ["fin"]),
    ("/pub%2F..%2Ffin%2Fpage.html", ["fin"]),
    ("/", []),
])
def test_top_folders(content, uri, folders):
    assert access.top_folders_for_uri(content, uri) == folders


@pytest.mark.parametrize("uri", ["/../etc/passwd", "relative", "/a%00b"])
def test_bad_uris_denied(content, uri):
    with pytest.raises(access.BadPath):
        access.top_folders_for_uri(content, uri)
    assert not access.uri_allowed(content, uri, CAROL)
    assert not access.uri_is_public(content, uri)


def test_symlink_into_restricted_folder(content):
    os.symlink("../fin/page.html", content / "pub" / "link.html")
    assert access.top_folders_for_uri(content, "/pub/link.html") == ["pub", "fin"]
    assert not access.uri_is_public(content, "/pub/link.html")
    assert not access.uri_allowed(content, "/pub/link.html", BOB)
    assert access.uri_allowed(content, "/pub/link.html", ALICE)


def test_uri_decisions(content):
    assert access.uri_is_public(content, "/pub/page.html")
    assert access.uri_allowed(content, "/pub/page.html", None)
    assert not access.uri_allowed(content, "/open/page.html", None)
    assert access.uri_allowed(content, "/open/page.html", BOB)
    assert access.uri_allowed(content, "/legacy/page.html", BOB)
    assert not access.uri_allowed(content, "/legacy/page.html", ALICE)
    assert not access.uri_allowed(content, "/bad/page.html", BOB)
    assert access.uri_allowed(content, "/mine/page.html", ALICE)


def test_acl_cache_follows_file_changes(content):
    assert access.folder_acl(content, "open").mode == access.AUTHENTICATED
    (content / "open" / "meta.json").write_text('{"access": "public"}')
    assert access.folder_acl(content, "open").mode == access.PUBLIC
    (content / "open" / "meta.json").write_text('{"access": "private", "users": ["x@y"]}')
    assert access.folder_acl(content, "open").mode == access.PRIVATE


def test_acl_cache_not_fooled_by_swapped_folders(content):
    """Swapping two folders whose meta.json files have the same size and
    mtime (e.g. restored by rsync or tar) must not keep the old ACLs."""
    (content / "team-a").mkdir()
    (content / "team-b").mkdir()
    (content / "team-a" / "meta.json").write_text('{"access": "group", "groups": ["finance"]}')
    (content / "team-b" / "meta.json").write_text('{"access": "group", "groups": ["sales!!"]}')
    stamp = 1_700_000_000_000_000_000
    for name in ("team-a", "team-b"):
        os.utime(content / name / "meta.json", ns=(stamp, stamp))
    assert access.folder_acl(content, "team-a").groups == {"finance"}
    assert access.folder_acl(content, "team-b").groups == {"sales!!"}

    (content / "team-a").rename(content / "swap")
    (content / "team-b").rename(content / "team-a")
    (content / "swap").rename(content / "team-b")

    assert access.folder_acl(content, "team-a").groups == {"sales!!"}
    assert access.folder_acl(content, "team-b").groups == {"finance"}
    assert access.uri_allowed(content, "/team-b/page.html", ALICE)
    assert not access.uri_allowed(content, "/team-a/page.html", ALICE)


def test_write_access_keeps_other_keys(content):
    (content / "open" / "meta.json").write_text('{"title": "Open", "order": 2, "groups": ["x"]}')
    access.write_access(content, "open", access.PRIVATE, [], ["Bob@Example.com"], "bob@example.com")
    meta = json.loads((content / "open" / "meta.json").read_text())
    assert meta == {"title": "Open", "order": 2, "access": "private",
                    "users": ["bob@example.com"], "owner": "bob@example.com"}
    # Owner is never overwritten
    access.write_access(content, "open", access.AUTHENTICATED, [], [], "carol@example.com")
    meta = json.loads((content / "open" / "meta.json").read_text())
    assert meta["owner"] == "bob@example.com" and "users" not in meta
    with pytest.raises(ValueError):
        access.write_access(content, "open", access.GROUP, [], [], "")


# ── Flask routes ─────────────────────────────────────────────────────────────

TOKEN = "test-token"


@pytest.fixture
def client(content, monkeypatch):
    app.config["TESTING"] = True
    monkeypatch.setattr(shortlinks_server, "CONTENT_DIR", content)
    monkeypatch.setattr(shortlinks_server, "_OIDC_MODE", True)
    monkeypatch.setattr(shortlinks_server, "_UPLOAD_ENABLED", True)
    monkeypatch.setattr(shortlinks_server, "_GENERATOR_TOKEN", TOKEN)
    monkeypatch.setattr(shortlinks_server, "_rebuild_hook", None)
    with app.test_client() as c:
        yield c


def as_user(identity, token=TOKEN):
    """Headers nginx would set on /api/ after oauth2-proxy's auth check."""
    h = {"X-Generator-Token": token}
    if identity:
        h.update({
            "X-Forwarded-User": identity.user,
            "X-Forwarded-Email": identity.email,
            "X-Forwarded-Groups": ",".join(identity.groups),
        })
    return h


@pytest.fixture
def cookie_identity(monkeypatch):
    """Make fetch_identity return whoever the test says owns the cookie."""
    users = {"alice": ALICE, "bob": BOB, "carol": CAROL}
    monkeypatch.setattr(access, "fetch_identity", lambda cookie: users.get(cookie.split("=")[-1]))


def cookie(client, who):
    """Set (or clear) the session cookie; the test client drops Cookie headers."""
    if who:
        client.set_cookie("_easyhoster_oidc", who)
    else:
        client.delete_cookie("_easyhoster_oidc")


def authz(client, uri, who=None, token=TOKEN):
    headers = {"X-Original-URI": uri, "X-Generator-Token": token}
    cookie(client, who)
    return client.get("/_authz", headers=headers)


def test_authz(client, cookie_identity):
    r = authz(client, "/pub/page.html")
    assert r.status_code == 204 and r.headers["X-Folder-Access"] == "public"
    assert authz(client, "/open/page.html").status_code == 401
    assert authz(client, "/open/page.html", "bob").status_code == 204
    assert "X-Folder-Access" not in authz(client, "/open/page.html", "bob").headers
    assert authz(client, "/fin/page.html", "bob").status_code == 403
    assert authz(client, "/fin/page.html", "alice").status_code == 204
    assert authz(client, "/fin/page.html", "carol").status_code == 204
    assert authz(client, "/pub/../fin/page.html", "bob").status_code == 403


def test_authz_requires_token(client, cookie_identity):
    assert authz(client, "/pub/page.html", token="wrong").status_code == 403


def test_authz_fails_closed_when_oauth2_proxy_down(client, monkeypatch):
    def boom(cookie):
        raise access.IdentityUnavailable("down")
    monkeypatch.setattr(access, "fetch_identity", boom)
    assert authz(client, "/open/page.html", "bob").status_code == 503
    assert authz(client, "/pub/page.html").status_code == 204


def _context(content):
    import generate
    return generate.build_context(content, "T")


def test_index_filtered_per_user(client, content, cookie_identity, monkeypatch):
    import generate
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://idp.invalid")
    monkeypatch.setattr(generate, "oidc_logout_url", lambda: "")
    shortlinks_server.set_index_context(_context(content))

    def index(who=None, **kw):
        cookie(client, who)
        return client.get("/_index", headers={"X-Generator-Token": TOKEN}, **kw)

    # Anonymous visitors land on the sign-in page, which lists public folders
    assert index().status_code == 401

    bob = index("bob")
    assert bob.headers["Cache-Control"] == "private, no-store"
    html = bob.get_data(as_text=True)
    assert 'href="/open/page.html"' in html and 'href="/fin/page.html"' not in html
    assert 'href="/mine/page.html"' not in html
    assert 'data-folder="owned"' in html          # bob owns it: Access button
    assert "Public<small>" not in html             # public needs admin by default

    carol = index("carol").get_data(as_text=True)
    assert 'href="/fin/page.html"' in carol and 'href="/mine/page.html"' in carol
    assert "Public<small>" in carol

    cookie(client, "carol")
    assert client.get("/_index").status_code == 404


def test_index_anonymous_without_public_folders_must_sign_in(client, content, cookie_identity):
    (content / "pub" / "meta.json").unlink()
    shortlinks_server.set_index_context(_context(content))
    r = client.get("/_index", headers={"X-Generator-Token": TOKEN})
    assert r.status_code == 401


def post_access(client, identity, folder, mode, groups=None, token=TOKEN):
    return client.post("/api/access", headers=as_user(identity, token),
                       json={"folder": folder, "access": mode, "groups": groups or []})


def test_access_api_permissions(client, content, monkeypatch):
    assert post_access(client, None, "open", "private").status_code == 401
    assert post_access(client, BOB, "open", "private", token="wrong").status_code == 401
    # No owner: only admins
    assert post_access(client, BOB, "open", "private").status_code == 403
    # Cannot see it: looks absent
    assert post_access(client, BOB, "fin", "public").status_code == 404
    assert post_access(client, BOB, "nope", "public").status_code == 404
    assert post_access(client, BOB, "../x", "public").status_code == 404
    # Owner may change, but only to their own groups, and not to public
    assert post_access(client, BOB, "owned", "group", ["finance"]).status_code == 403
    assert post_access(client, BOB, "owned", "public").status_code == 403
    assert post_access(client, BOB, "owned", "group", ["/sales"]).status_code == 200
    assert access.folder_acl(content, "owned").groups == {"sales"}
    assert post_access(client, BOB, "owned", "private").status_code == 200
    assert access.folder_acl(content, "owned").users == {"bob@example.com"}
    assert post_access(client, BOB, "owned", "sideways").status_code == 400
    # Admin can do anything, including public and any group
    assert post_access(client, CAROL, "fin", "public").status_code == 200
    assert access.folder_acl(content, "fin").mode == access.PUBLIC
    assert post_access(client, CAROL, "fin", "group", ["whatever"]).status_code == 200
    assert post_access(client, CAROL, "fin", "group", []).status_code == 400


@pytest.mark.parametrize("policy,bob_ok,carol_ok", [
    ("owner", 200, 200), ("admin", 403, 200), ("off", 403, 403), ("junk", 403, 200),
])
def test_public_policy(client, monkeypatch, policy, bob_ok, carol_ok):
    monkeypatch.setenv("PUBLIC_FOLDERS", policy)
    assert post_access(client, BOB, "owned", "public").status_code == bob_ok
    assert post_access(client, CAROL, "open", "public").status_code == carol_ok


def test_mkdir_records_owner(client, content):
    r = client.post("/api/mkdir", headers={**as_user(BOB), "X-Folder": "bobs"})
    assert r.status_code == 200
    acl = access.folder_acl(content, "bobs")
    assert acl.owner == "bob@example.com" and acl.mode == access.AUTHENTICATED


def test_upload_and_shortlinks_respect_access(client, content):
    up = {**as_user(BOB), "X-Folder": "fin", "X-Filename": "a.html"}
    assert client.post("/api/upload", headers=up, data=b"x").status_code == 400
    up = {**as_user(ALICE), "X-Folder": "fin", "X-Filename": "a.html"}
    assert client.post("/api/upload", headers=up, data=b"x").status_code == 200
    r = client.post("/api/shortlinks", headers=as_user(BOB),
                    json={"path": "fin/page.html", "code": "f"})
    assert r.status_code == 403
    r = client.post("/api/shortlinks", headers=as_user(ALICE),
                    json={"path": "fin/page.html", "code": "f"})
    assert r.status_code == 200


def test_shortlink_redirect_respects_access(client, content, cookie_identity):
    (content / "shortlinks.json").write_text(json.dumps({"f": "fin/page.html", "p": "pub/page.html"}))
    h = {"X-Generator-Token": TOKEN}
    assert client.get("/s/p", headers=h).status_code == 302
    assert client.get("/s/f", headers=h).status_code == 401
    cookie(client, "bob")
    assert client.get("/s/f", headers=h).status_code == 404
    cookie(client, "alice")
    assert client.get("/s/f", headers=h).status_code == 302


def test_fetch_identity_parses_oauth2_proxy_headers(monkeypatch):
    class Resp:
        status = 202
        def __init__(self):
            from email.message import Message
            m = Message()
            m["X-Auth-Request-User"] = "sub-1"
            m["X-Auth-Request-Email"] = "a@b.c"
            m["X-Auth-Request-Groups"] = "/finance,/users"
            self.headers = m
        def __enter__(self): return self
        def __exit__(self, *a): return False
    calls = []
    def fake_urlopen(req, timeout):
        calls.append(req.headers)
        return Resp()
    monkeypatch.setattr(access.urllib.request, "urlopen", fake_urlopen)
    ident = access.fetch_identity("_easyhoster_oidc=abc")
    assert ident.email == "a@b.c" and ident.groups == {"finance", "users"}
    access.fetch_identity("_easyhoster_oidc=abc")
    assert len(calls) == 1  # cached
    assert access.fetch_identity("") is None


def test_restricted_folders_left_off_index_without_oidc(content, monkeypatch):
    import generate
    monkeypatch.delenv("OIDC_ISSUER_URL", raising=False)
    folders = {c["folder"] for c in generate.build_context(content, "T")["categories"]}
    assert "fin" not in folders and "mine" not in folders and "legacy" not in folders
    assert {"open", "pub", "bad"} <= folders


def test_user_menu_shows_groups_and_admin_status(client, content, cookie_identity, monkeypatch):
    import generate
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://idp.invalid")
    monkeypatch.setattr(generate, "oidc_logout_url", lambda: "")
    shortlinks_server.set_index_context(_context(content))

    def menu(who):
        cookie(client, who)
        return client.get("/_index", headers={"X-Generator-Token": TOKEN}).get_data(as_text=True)

    bob = menu("bob")
    assert 'id="user-menu-panel"' in bob
    assert "<li>sales</li>" in bob and "<li>users</li>" in bob
    assert "not a member of &ldquo;admins&rdquo;" in bob

    carol = menu("carol")
    assert 'admins<span class="um-tag">admin</span>' in carol
    assert "Yes &mdash; can change access on every folder" in carol

    monkeypatch.delenv("OIDC_ADMIN_GROUP")
    assert "No admin group is configured (OIDC_ADMIN_GROUP)" in menu("carol")


def test_identity_logged_once_per_change(caplog):
    import logging
    caplog.set_level(logging.INFO, logger="access")
    access._log_identity(BOB)
    access._log_identity(BOB)
    access._log_identity(CAROL)
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2
    assert "bob@example.com: groups [sales, users], admin: no" in lines[0]
    assert "admin: yes" in lines[1]


def test_public_folders_endpoint(client, content, monkeypatch):
    shortlinks_server.set_index_context(_context(content))
    r = client.get("/api/public", headers={"X-Generator-Token": TOKEN})
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    cats = r.get_json()["categories"]
    assert [c["title"] for c in cats] == ["Pub"]
    assert cats[0]["pages"][0]["path"] == "pub/page.html"
    assert "folder" not in cats[0] and "owner" not in cats[0]   # nothing extra leaks
    assert client.get("/api/public").status_code == 404           # token required
    monkeypatch.setattr(shortlinks_server, "_OIDC_MODE", False)
    assert client.get("/api/public", headers={"X-Generator-Token": TOKEN}).status_code == 404


def _delete(client, identity, path):
    return client.post("/api/delete", headers=as_user(identity), json={"path": path})


def test_delete_oidc_permissions_and_trash(client, content):
    (content / "shortlinks.json").write_text(json.dumps({"o": "owned/page.html", "x": "pub/page.html"}))
    # Bob owns "owned": he can delete there
    assert _delete(client, BOB, "owned/page.html").status_code == 200
    assert not (content / "owned" / "page.html").exists()
    trashed = list((content / ".trash").glob("*/owned/page.html"))
    assert len(trashed) == 1
    assert json.loads((content / "shortlinks.json").read_text()) == {"x": "pub/page.html"}
    # Not his folder (no owner) / cannot see / admin can
    assert _delete(client, BOB, "open/page.html").status_code == 403
    assert _delete(client, BOB, "fin/page.html").status_code == 404
    assert _delete(client, CAROL, "fin/page.html").status_code == 200
    assert _delete(client, None, "open/page.html").status_code == 401


@pytest.mark.parametrize("path", [
    "../etc/passwd", "open/../pub/page.html", "open/meta.json", "open", "open/sub/page.html",
    ".trash/x/page.html", "open/.hidden.html", "nope/page.html", "open/missing.html", "",
])
def test_delete_rejects_bad_paths(client, content, path):
    (content / "open" / "meta.json").write_text("{}")
    assert _delete(client, CAROL, path).status_code in (400, 404)
    assert (content / "open" / "meta.json").exists()


def test_delete_symlink_removes_link_only(client, content):
    os.symlink("../fin/page.html", content / "pub" / "link.html")
    assert _delete(client, CAROL, "pub/link.html").status_code == 200
    assert (content / "fin" / "page.html").exists()


def test_delete_basic_auth(client, content, monkeypatch):
    import base64
    monkeypatch.setattr(shortlinks_server, "_OIDC_MODE", False)
    monkeypatch.setenv("BASIC_AUTH", "admin:secret")
    good = {"Authorization": "Basic " + base64.b64encode(b"admin:secret").decode()}
    bad = {"Authorization": "Basic " + base64.b64encode(b"admin:nope").decode()}
    assert client.post("/api/delete", headers=bad, json={"path": "open/page.html"}).status_code == 401
    assert client.post("/api/delete", headers=good, json={"path": "open/page.html"}).status_code == 200
    monkeypatch.setattr(shortlinks_server, "_UPLOAD_ENABLED", False)
    assert client.post("/api/delete", headers=good, json={"path": "pub/page.html"}).status_code == 403


def test_delete_button_only_for_managers(client, content, cookie_identity, monkeypatch):
    import generate
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://idp.invalid")
    monkeypatch.setattr(generate, "oidc_logout_url", lambda: "")
    shortlinks_server.set_index_context(_context(content))
    cookie(client, "bob")
    html = client.get("/_index", headers={"X-Generator-Token": TOKEN}).get_data(as_text=True)
    assert 'class="edit-link-btn delete-btn"\n                  data-path="owned/page.html"' in html
    assert 'data-path="open/page.html" data-title' not in html


def test_symlink_into_other_folder_not_listed(content):
    import generate
    os.symlink("../fin/page.html", content / "pub" / "link.html")
    pub = next(c for c in generate.build_context(content, "T")["categories"] if c["folder"] == "pub")
    assert [p["path"] for p in pub["pages"]] == ["pub/page.html"]


def _move(client, identity, src, dst):
    return client.post("/api/move", headers=as_user(identity), json={"from": src, "to": dst})


def test_move_rename_and_shortlinks_follow(client, content):
    (content / "shortlinks.json").write_text(json.dumps({"o": "/owned/page.html", "x": "pub/page.html"}))
    # Rename within a folder Bob owns
    assert _move(client, BOB, "owned/page.html", "owned/renamed.html").status_code == 200
    assert (content / "owned" / "renamed.html").exists()
    assert not (content / "owned" / "page.html").exists()
    assert json.loads((content / "shortlinks.json").read_text()) == {"o": "/owned/renamed.html", "x": "pub/page.html"}
    # Move to a folder he can access (pub is public); short link follows
    assert _move(client, BOB, "owned/renamed.html", "pub/from-bob.html").status_code == 200
    assert (content / "pub" / "from-bob.html").exists()
    assert json.loads((content / "shortlinks.json").read_text())["o"] == "/pub/from-bob.html"


def test_move_permissions(client, content):
    # Source needs manage rights; destination needs access
    assert _move(client, BOB, "open/page.html", "open/x.html").status_code == 403
    assert _move(client, BOB, "fin/page.html", "fin/x.html").status_code == 404
    r = _move(client, BOB, "owned/page.html", "fin/x.html")
    assert r.status_code == 400 and not (content / "fin" / "x.html").exists()
    assert (content / "owned" / "page.html").exists()
    assert _move(client, None, "owned/page.html", "owned/x.html").status_code == 401
    # Admin can move anywhere
    assert _move(client, CAROL, "fin/page.html", "open/from-fin.html").status_code == 200


def test_move_never_overwrites_or_changes_type(client, content):
    (content / "owned" / "other.html").write_text("other")
    r = _move(client, BOB, "owned/page.html", "owned/other.html")
    assert r.status_code == 409
    assert (content / "owned" / "other.html").read_text() == "other"
    assert (content / "owned" / "page.html").exists()
    assert _move(client, BOB, "owned/page.html", "owned/page.png").status_code == 400
    assert _move(client, BOB, "owned/page.html", "owned/page.html").status_code == 400


@pytest.mark.parametrize("dst", [
    "owned/.hidden.html", "owned/meta.json", "../page.html", "owned/sub/x.html",
    ".trash/x.html", "nope/x.html", "owned/a\\b.html", "owned/a\nb.html", "", "owned/",
])
def test_move_rejects_bad_destinations(client, content, dst):
    assert _move(client, CAROL, "owned/page.html", dst).status_code in (400, 404)
    assert (content / "owned" / "page.html").exists()


def test_move_cannot_reach_server_files(client, content):
    (content / "open" / "meta.json").write_text("{}")
    assert _move(client, CAROL, "open/meta.json", "open/meta.html").status_code == 400
    assert (content / "open" / "meta.json").exists()


def test_move_symlink_rename_only(client, content):
    os.symlink("page.html", content / "pub" / "link.html")
    assert _move(client, CAROL, "pub/link.html", "open/link.html").status_code == 400
    assert _move(client, CAROL, "pub/link.html", "pub/alias.html").status_code == 200
    assert os.readlink(content / "pub" / "alias.html") == "page.html"


def test_move_basic_auth(client, content, monkeypatch):
    import base64
    monkeypatch.setattr(shortlinks_server, "_OIDC_MODE", False)
    monkeypatch.setenv("BASIC_AUTH", "admin:secret")
    good = {"Authorization": "Basic " + base64.b64encode(b"admin:secret").decode()}
    body = {"from": "open/page.html", "to": "pub/moved.html"}
    assert client.post("/api/move", json=body).status_code == 401
    assert client.post("/api/move", headers=good, json=body).status_code == 200
    assert (content / "pub" / "moved.html").exists()


def test_move_button_only_for_managers(client, content, cookie_identity, monkeypatch):
    import generate
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://idp.invalid")
    monkeypatch.setattr(generate, "oidc_logout_url", lambda: "")
    shortlinks_server.set_index_context(_context(content))
    cookie(client, "bob")
    html = client.get("/_index", headers={"X-Generator-Token": TOKEN}).get_data(as_text=True)
    assert html.count('onclick="openMove(event, this)"') == 1
    assert '<option value="owned">' in html and '<option value="fin">' not in html


# ── A restricted folder that loses its meta.json fails closed ────────────────

def test_restricted_folder_losing_meta_json_is_admin_only(content):
    assert access.folder_acl(content, "fin").mode == access.GROUP
    (content / "fin" / "meta.json").unlink()
    assert access.folder_acl(content, "fin").mode == access.DENY
    assert not access.uri_allowed(content, "/fin/page.html", ALICE)
    assert not access.uri_allowed(content, "/fin/page.html", BOB)
    assert access.uri_allowed(content, "/fin/page.html", CAROL)   # admin


def test_lost_restriction_survives_a_restart(content):
    assert access.folder_acl(content, "mine").mode == access.PRIVATE
    (content / "mine" / "meta.json").unlink()
    access.clear_caches()
    access.forget_state()          # as if the generator restarted
    assert access.folder_acl(content, "mine").mode == access.DENY


def test_folder_never_restricted_keeps_signed_in_default(content):
    assert access.folder_acl(content, "open").mode == access.AUTHENTICATED
    (content / "pub" / "meta.json").unlink()   # public → no meta: signed-in users
    assert access.folder_acl(content, "pub").mode == access.AUTHENTICATED


def test_explicitly_opening_a_folder_clears_the_restriction(content):
    assert access.folder_acl(content, "fin").mode == access.GROUP
    (content / "fin" / "meta.json").write_text('{"access": "authenticated"}')
    assert access.folder_acl(content, "fin").mode == access.AUTHENTICATED
    (content / "fin" / "meta.json").unlink()
    assert access.folder_acl(content, "fin").mode == access.AUTHENTICATED


def test_malformed_meta_does_not_clear_the_restriction(content):
    assert access.folder_acl(content, "fin").mode == access.GROUP
    (content / "fin" / "meta.json").write_text("{oops")
    assert access.folder_acl(content, "fin").mode == access.DENY
    (content / "fin" / "meta.json").unlink()
    assert access.folder_acl(content, "fin").mode == access.DENY


def test_restriction_state_file_is_a_dot_file(content):
    access.folder_acl(content, "fin")
    state = content / access.STATE_FILENAME
    assert state.name.startswith(".")
    assert "fin" in json.loads(state.read_text())["restricted"]


def test_write_failure_explains_ownership():
    with app.app_context():
        body, status = shortlinks_server._write_failed(PermissionError("x"), "failed to save")
        assert status == 500 and "chown" in body.get_json()["error"]
        body, status = shortlinks_server._write_failed(OSError("disk"), "failed to save")
        assert body.get_json()["error"] == "failed to save"
