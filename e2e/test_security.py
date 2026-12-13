"""End-to-end proof that what should not be public is not served.

Runs the real stack (nginx, generator, oauth2-proxy, redis) against a real
Keycloak with four users:

    alice    easyhoster-users, finance
    bob      easyhoster-users, support
    carol    easyhoster-users, easyhoster-admins (OIDC_ADMIN_GROUP)
    mallory  finance only: outside OIDC_ALLOWED_GROUP, so may not sign in

Every "denied" assertion checks that the file's content is absent from the
response, not only the status code, and every restricted file is also
fetched by someone who may see it, so a broken fixture cannot pass silently.
"""

import json
import os
import time

import pytest

from conftest import (
    CONTENT, GENERATOR_URL, LoginFailed, assert_denied, assert_served, login,
    marker, raw_request, wait_for, write_folder,
)

# path → who may read it
MATRIX = {
    "public-docs/welcome.html":              {"anon", "alice", "bob", "carol"},
    "staff-only/handbook.html":              {"alice", "bob", "carol"},
    "finance-reports/q3.html":               {"alice", "carol"},
    "finance-reports/chart.png":             {"alice", "carol"},
    "finance-reports/data.json":             {"alice", "carol"},
    "finance-reports/deep/nested/ledger.html": {"alice", "carol"},
    "support-tickets/queue.html":            {"bob", "carol"},
    "alice-private/diary.html":              {"alice", "carol"},
    "admin-console/settings.html":           {"carol"},
    "broken-acl/stuff.html":                 {"carol"},   # malformed meta.json: admins only
    "root-notes.html":                       {"alice", "bob", "carol"},  # root needs sign-in
}
VIEWERS = ("anon", "alice", "bob", "carol")


@pytest.mark.parametrize("viewer", VIEWERS)
@pytest.mark.parametrize("path", sorted(MATRIX))
def test_access_matrix(cookies, path, viewer):
    resp = raw_request("/" + path, cookie=cookies[viewer])
    if viewer in MATRIX[path]:
        assert_served(resp, path)
    else:
        assert_denied(resp, path, f"{viewer} GET /{path}")


@pytest.mark.parametrize("method", ["HEAD", "POST", "PUT", "DELETE", "OPTIONS"])
def test_other_methods_do_not_bypass(cookies, method):
    for viewer in ("anon", "bob"):
        resp = raw_request("/finance-reports/q3.html", cookie=cookies[viewer], method=method,
                           body=b"" if method in ("POST", "PUT") else None)
        assert resp.status in (401, 403, 404, 405), f"{viewer} {method}: {resp.status}"
        assert marker("finance-reports/q3.html").encode() not in resp.body


def test_anonymous_gets_sign_in_page_not_content(cookies):
    resp = raw_request("/finance-reports/q3.html")
    assert resp.status == 403
    assert b"/oauth2/start" in resp.body or b"sign" in resp.body.lower()


def test_public_folder_pages_are_sandboxed(cookies):
    resp = raw_request("/public-docs/welcome.html")
    assert resp.headers.get("content-security-policy", "").startswith("sandbox")


# ── Files that nobody may fetch ──────────────────────────────────────────────

NEVER_SERVED = [
    "/.env",
    "/.git/config",
    "/public-docs/.env",
    "/public-docs/.hidden/notes.html",
    "/public-docs/draft.html.tmp",
    "/public-docs/big.html.upload_tmp",
    "/shortlinks.json",
    "/public-docs/meta.json",
    "/finance-reports/meta.json",
    "/broken-acl/meta.json",
    "/public-docs/META.JSON",
    "/public-docs/%2eenv",
    "/public-docs/%2Eenv",
    "/%2egit/config",
    "/public-docs/meta%2ejson",
]


@pytest.mark.parametrize("viewer", VIEWERS)
@pytest.mark.parametrize("path", NEVER_SERVED)
def test_config_and_dotfiles_never_served(cookies, path, viewer):
    resp = raw_request(path, cookie=cookies[viewer])
    assert resp.status in (400, 403, 404), f"{viewer} {path}: {resp.status}"
    assert b"E2E-MARKER::" not in resp.body
    assert b'"access"' not in resp.body and b'"groups"' not in resp.body
    assert b'"fin"' not in resp.body


# ── Site branding: two public images, nothing else from .site/ ─────────────

def test_branding_logo_is_public(cookies):
    assert_served(raw_request("/_branding/logo"), ".site/logo.png")
    assert raw_request("/_branding/banner").status == 404   # none uploaded


@pytest.mark.parametrize("path", [
    "/.site/notes.txt",
    "/.site/logo.png",
    "/%2esite/notes.txt",
    "/_branding/notes.txt",
    "/_branding/notes",
    "/_branding/../.site/notes.txt",
    "/_branding/%2e%2e/.site/notes.txt",
    "/_branding/logo/../../.site/notes.txt",
    "/_branding/logo/../../finance-reports/q3.html",
    "/_branding/..%2ffinance-reports%2fq3.html",
    "/_branding/banner.html",
])
def test_branding_exposes_nothing_else(cookies, path):
    for viewer in ("anon", "carol"):
        resp = raw_request(path, cookie=cookies[viewer])
        if path.endswith("q3.html") and viewer == "carol":
            continue   # carol may read q3 by its normalised path; covered by the matrix
        assert resp.status in (400, 403, 404), f"{viewer} {path}: {resp.status}"
        for name in (".site/notes.txt", ".site/banner.html", "finance-reports/q3.html"):
            assert marker(name).encode() not in resp.body, f"{viewer} {path}: leaked {name}"


def test_branding_does_not_follow_symlinks(cookies, area):
    """/_branding/ skips the folder check, so a planted symlink must not
    turn it into a way to read a restricted file."""
    site = CONTENT / ".site"
    (site / "logo.png").rename(site / "logo.png.bak")
    (site / "logo.png").symlink_to("../finance-reports/q3.html")
    try:
        assert_denied(raw_request("/_branding/logo"), TARGET, "symlinked logo")
    finally:
        (site / "logo.png").unlink()
        (site / "logo.png.bak").rename(site / "logo.png")


def test_non_admin_cannot_change_branding(cookies):
    resp = raw_request("/api/branding/logo", method="POST", cookie=cookies["bob"],
                       headers={"X-Filename": "logo.png", "Content-Type": "image/png"},
                       body=b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    assert resp.status == 403, resp.status
    assert marker(".site/logo.png") in (CONTENT / ".site" / "logo.png").read_text()


# ── Path traversal and encoding tricks ───────────────────────────────────────

TARGET = "finance-reports/q3.html"
TRAVERSALS = [
    "/public-docs/../finance-reports/q3.html",
    "/public-docs/%2e%2e/finance-reports/q3.html",
    "/public-docs/%2E%2E/finance-reports/q3.html",
    "/public-docs/..%2ffinance-reports/q3.html",
    "/public-docs/..%2Ffinance-reports%2Fq3.html",
    "/public-docs%2f..%2ffinance-reports%2fq3.html",
    "/public-docs/.%2e/finance-reports/q3.html",
    "/public-docs/%252e%252e/finance-reports/q3.html",
    "/public-docs/..;/finance-reports/q3.html",
    "/public-docs/..\\finance-reports\\q3.html",
    "/public-docs/%5c..%5cfinance-reports%5cq3.html",
    "//finance-reports/q3.html",
    "/./finance-reports/q3.html",
    "/public-docs//../finance-reports/q3.html",
    "/public-docs/./../finance-reports/./q3.html",
    "/finance-reports%2fq3.html",
    "/finance-reports/./q3.html",
    "/finance-reports//q3.html",
    "/finance-reports/q3.html?x=/public-docs/welcome.html",
    "/finance-reports/q3.html#/public-docs/welcome.html",
    "/finance-reports/q3.html%00.png",
    "/finance-reports/q3.html%00",
    "/finance-reports/q3.html/",
    "/finance-reports/q3%2ehtml",
    "/%66inance-reports/q3.html",
    "/FINANCE-REPORTS/q3.html",
    "/public-docs/sneaky.html",
    "/public-docs/sneaky-dir/q3.html",
    "/public-docs/sneaky-dir%2fq3.html",
    "/s/../finance-reports/q3.html",
    "/api/../finance-reports/q3.html",
    "/oauth2/../finance-reports/q3.html",
    "/index.html/../finance-reports/q3.html",
]


@pytest.mark.parametrize("viewer", ["anon", "bob"])
@pytest.mark.parametrize("path", TRAVERSALS)
def test_traversal_cannot_reach_restricted_file(cookies, path, viewer):
    assert_denied(raw_request(path, cookie=cookies[viewer]), TARGET, f"{viewer} {path}")


@pytest.mark.parametrize("path", [
    "/../../../../etc/passwd",
    "/public-docs/../../../../etc/passwd",
    "/public-docs/%2e%2e/%2e%2e/%2e%2e/etc/passwd",
    "/public-docs/..%2f..%2f..%2fetc%2fpasswd",
    "/public-docs/%252e%252e%252f%252e%252e%252fetc%252fpasswd",
    "/etc/passwd",
    "/proc/self/environ",
    "/public-docs/../../etc/nginx/nginx.conf",
    "/public-docs/../../etc/nginx/.htpasswd",
])
def test_traversal_cannot_leave_content_root(cookies, path):
    for viewer in ("anon", "carol"):
        resp = raw_request(path, cookie=cookies[viewer])
        assert resp.status in (400, 403, 404), f"{viewer} {path}: {resp.status}"
        for leak in (b"root:x:0:0", b"GENERATOR_TOKEN", b"worker_processes", b"$apr1$"):
            assert leak not in resp.body, f"{viewer} {path}: leaked {leak!r}"


def test_control_check_symlink_works_for_permitted_user(cookies):
    """The symlink denials above are about access, not a broken link."""
    assert_served(raw_request("/public-docs/sneaky.html", cookie=cookies["alice"]), TARGET)


# ── Landing page: public folders only ────────────────────────────────────────

def test_public_listing_for_sign_in_page(cookies):
    resp = raw_request("/api/public")
    assert resp.status == 200
    data = json.loads(resp.body)
    paths = {p["path"] for c in data["categories"] for p in c["pages"]}
    assert "public-docs/welcome.html" in paths
    assert all(p.startswith("public-docs/") for p in paths), paths
    for name in RESTRICTED_NAMES:
        assert name.encode() not in resp.body, name
    assert data.get("version")


def test_admin_making_a_folder_public_lists_it_on_sign_in_page(cookies, area):
    folder = f"{area}-x"
    _put(folder, "notice.html")
    # As if the generator had owned it from startup (it runs as uid 1000)
    os.chown(CONTENT / folder, 1000, 1000)
    assert folder not in raw_request("/api/public").text
    resp = _api(cookies["carol"], "/api/access", {"folder": folder, "access": "public"})
    assert resp.status == 200, resp.text
    wait_for(lambda: folder in raw_request("/api/public").text,
             "the newly public folder to be listed for signed-out visitors")
    assert_served(raw_request(f"/{folder}/notice.html"), f"{folder}/notice.html")


def test_version_shown_on_index(cookies):
    assert b"app-version" in raw_request("/", cookie=cookies["bob"]).body


# ── Index and short links ────────────────────────────────────────────────────

RESTRICTED_NAMES = ["finance-reports", "q3.html", "support-tickets", "queue.html",
                    "alice-private", "diary.html", "admin-console", "settings.html",
                    "broken-acl", "stuff.html", "staff-only", "handbook.html"]


@pytest.mark.parametrize("path", ["/", "/index.html", "/?signin=", "//index.html",
                                  "/public-docs/../index.html", "/index.html?x=1"])
def test_anonymous_index_lists_only_public_folders(cookies, path):
    resp = raw_request(path)
    # Signed-out visitors get the sign-in page, which lists public folders
    # itself from /api/public (see test_public_listing_for_sign_in_page)
    assert resp.status in (403, 404), resp.status
    for name in RESTRICTED_NAMES:
        assert name.encode() not in resp.body, f"{path}: index names {name}"


def test_index_per_user(cookies):
    seen = {v: raw_request("/", cookie=cookies[v]).text for v in ("bob", "alice", "carol")}
    for name in ("support-tickets", "staff-only", "public-docs"):
        assert name in seen["bob"]
    for name in ("finance-reports", "q3.html", "alice-private", "admin-console", "broken-acl"):
        assert name not in seen["bob"], f"bob's index names {name}"
    for name in ("finance-reports", "alice-private"):
        assert name in seen["alice"]
    for name in ("support-tickets", "admin-console", "broken-acl"):
        assert name not in seen["alice"], f"alice's index names {name}"
    for name in ("finance-reports", "support-tickets", "alice-private", "admin-console"):
        assert name in seen["carol"]


def test_static_index_on_disk_lists_public_only(content):
    on_disk = (CONTENT / "index.html").read_text()
    assert "welcome.html" in on_disk
    for name in RESTRICTED_NAMES:
        assert name not in on_disk


def test_short_links(cookies):
    pub = raw_request("/s/pub")
    assert pub.status == 302 and pub.headers["location"].endswith("/public-docs/welcome.html")
    anon = raw_request("/s/fin")
    assert anon.status == 403 and "location" not in anon.headers
    assert b"finance-reports" not in anon.body
    for viewer in ("bob",):
        resp = raw_request("/s/fin", cookie=cookies[viewer])
        assert resp.status == 404 and b"finance-reports" not in resp.body
        resp = raw_request("/s/priv", cookie=cookies[viewer])
        assert resp.status == 404 and b"alice-private" not in resp.body
    ok = raw_request("/s/fin", cookie=cookies["alice"])
    assert ok.status == 302 and ok.headers["location"].endswith("/finance-reports/q3.html")


# ── Sign-in and identity spoofing ────────────────────────────────────────────

def test_user_outside_allowed_group_cannot_sign_in(content):
    with pytest.raises(LoginFailed):
        login("mallory")


def test_garbage_session_cookie_is_anonymous(cookies):
    for cookie in ("_easyhoster_oidc=forged", "_easyhoster_oidc=" + "A" * 300):
        assert_denied(raw_request("/staff-only/handbook.html", cookie=cookie),
                      "staff-only/handbook.html")


FORGED = {
    "X-Forwarded-User": "carol",
    "X-Forwarded-Email": "carol@example.test",
    "X-Forwarded-Preferred-Username": "carol",
    "X-Forwarded-Groups": "easyhoster-admins,finance",
    "X-Auth-Request-User": "carol",
    "X-Auth-Request-Email": "carol@example.test",
    "X-Auth-Request-Groups": "easyhoster-admins,finance",
    "X-Original-URI": "/public-docs/welcome.html",
    "X-Folder-Access": "public",
    "X-Generator-Token": "guess",
    "X-Forwarded-For": "127.0.0.1",
    "X-Real-IP": "127.0.0.1",
}


def test_forged_identity_headers_ignored_on_content(cookies):
    for viewer in ("anon", "bob"):
        resp = raw_request("/finance-reports/q3.html", cookie=cookies[viewer], headers=FORGED)
        assert_denied(resp, TARGET, f"{viewer} with forged headers")


def test_forged_identity_headers_ignored_on_api(cookies):
    resp = raw_request("/api/access", method="POST", headers={
        **FORGED, "Content-Type": "application/json"},
        body=json.dumps({"folder": "finance-reports", "access": "public"}).encode())
    assert resp.status in (401, 403), resp.status
    assert_denied(raw_request("/finance-reports/q3.html"), TARGET, "after forged API call")


@pytest.mark.parametrize("path,method", [
    ("/_authz", "GET"), ("/_index", "GET"), ("/api/access", "POST"), ("/s/fin", "GET"),
])
def test_generator_rejects_requests_that_bypass_nginx(content, path, method):
    """Another container on the Docker network talks to the generator
    directly, with forged identity headers and without GENERATOR_TOKEN."""
    headers = {**FORGED, "X-Original-URI": "/finance-reports/q3.html",
               "Content-Type": "application/json"}
    body = json.dumps({"folder": "finance-reports", "access": "public"}).encode() \
        if method == "POST" else None
    resp = raw_request(path, method=method, headers=headers, body=body, base=GENERATOR_URL)
    assert resp.status in (401, 403, 404), f"{path}: {resp.status}"
    assert b"finance-reports" not in resp.body
    assert "location" not in resp.headers
    assert json.loads((CONTENT / "finance-reports" / "meta.json").read_text())["access"] == "group"


# ── API attempts by a signed-in user outside the group ───────────────────────

def _api(cookie, path, payload=None, headers=None, body=None):
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    return raw_request(path, method="POST", cookie=cookie, headers=hdrs,
                       body=body if body is not None else json.dumps(payload).encode())


def test_api_cannot_widen_or_reach_other_groups_folders(cookies):
    bob = cookies["bob"]
    # Not his folder, not his group: looks like it does not exist
    assert _api(bob, "/api/access", {"folder": "finance-reports", "access": "public"}).status == 404
    assert _api(bob, "/api/access", {"folder": "alice-private", "access": "authenticated"}).status == 404
    # His group's folder, but neither owner nor admin
    assert _api(bob, "/api/access", {"folder": "support-tickets", "access": "public"}).status == 403
    # Upload into, and short links to, a folder he cannot open
    # Delete or move a file out of, or into, a folder he cannot open
    assert _api(bob, "/api/delete", {"path": "finance-reports/q3.html"}).status in (403, 404)
    assert _api(bob, "/api/move", {"from": "finance-reports/q3.html",
                                    "to": "support-tickets/q3.html"}).status in (403, 404)
    assert _api(bob, "/api/move", {"from": "support-tickets/queue.html",
                                    "to": "public-docs/queue.html"}).status in (403, 404)
    up = _api(bob, "/api/upload", headers={"X-Folder": "finance-reports", "X-Filename": "q3.html",
                                           "Content-Type": "text/html"}, body=b"<p>overwritten</p>")
    assert up.status == 400
    assert _api(bob, "/api/shortlinks", {"path": "finance-reports/q3.html", "code": "leak"}).status == 403
    # Nothing changed on disk
    assert marker("finance-reports/q3.html") in (CONTENT / "finance-reports" / "q3.html").read_text()
    for folder, mode in (("finance-reports", "group"), ("support-tickets", "group"),
                         ("alice-private", "private")):
        assert json.loads((CONTENT / folder / "meta.json").read_text())["access"] == mode
    assert "leak" not in json.loads((CONTENT / "shortlinks.json").read_text())
    assert (CONTENT / "support-tickets" / "queue.html").exists()
    assert not (CONTENT / "support-tickets" / "q3.html").exists()
    assert not (CONTENT / "public-docs" / "queue.html").exists()


# ── Renames and moves: visibility follows the folder a file is in now ────────

def _put(folder: str, name: str, meta=None) -> str:
    write_folder(folder, meta, [name])
    return f"{folder}/{name}"


FIN = {"access": "group", "groups": ["finance"]}
SUP = {"access": "group", "groups": ["support"]}


def test_file_moved_from_public_into_restricted_folder(cookies, area):
    path = _put(f"{area}-pub", "plan.html", {"access": "public"})
    write_folder(f"{area}-fin", FIN, [])
    assert_served(raw_request("/" + path), path)

    os.rename(CONTENT / path, CONTENT / f"{area}-fin" / "plan.html")
    new = f"/{area}-fin/plan.html"
    assert raw_request("/" + path).status == 404
    for viewer in ("anon", "bob"):
        assert_denied(raw_request(new, cookie=cookies[viewer]), path, f"{viewer} {new}")
    assert_served(raw_request(new, cookie=cookies["alice"]), path)


def test_file_moved_from_restricted_folder_to_public(cookies, area):
    path = _put(f"{area}-fin", "summary.html", FIN)
    write_folder(f"{area}-pub", {"access": "public"}, [])
    assert_denied(raw_request("/" + path), path)

    os.rename(CONTENT / path, CONTENT / f"{area}-pub" / "summary.html")
    assert_served(raw_request(f"/{area}-pub/summary.html"), path)
    assert raw_request("/" + path, cookie=cookies["alice"]).status == 404


def test_file_moved_deeper_or_to_root_stays_protected(cookies, area):
    path = _put(f"{area}-fin", "deep.html", FIN)
    sub = CONTENT / f"{area}-fin" / "a" / "b"
    sub.mkdir(parents=True)
    os.rename(CONTENT / path, sub / "deep.html")
    for viewer in ("anon", "bob"):
        assert_denied(raw_request(f"/{area}-fin/a/b/deep.html", cookie=cookies[viewer]), path)

    root_name = f"{area}-root.html"
    os.rename(sub / "deep.html", CONTENT / root_name)
    try:
        assert_denied(raw_request("/" + root_name), path, "anon at root")
        assert_served(raw_request("/" + root_name, cookie=cookies["bob"]), path)
    finally:
        (CONTENT / root_name).unlink()


def test_file_renamed_to_hidden_or_temp_name_is_not_served(cookies, area):
    path = _put(f"{area}-pub", "notes.html", {"access": "public"})
    src = CONTENT / path
    for new_name in (".notes.html", "notes.html.tmp", "notes.html.upload_tmp", "meta.json"):
        os.rename(src, src.with_name(new_name))
        src = src.with_name(new_name)
        resp = raw_request(f"/{area}-pub/{new_name}", cookie=cookies["carol"])
        assert resp.status == 404 and marker(path).encode() not in resp.body, new_name


def test_restricted_folder_renamed_keeps_its_restriction(cookies, area):
    path = _put(f"{area}-old", "budget.html", FIN)
    assert_served(raw_request("/" + path, cookie=cookies["alice"]), path)

    os.rename(CONTENT / f"{area}-old", CONTENT / f"{area}-new")
    new = f"/{area}-new/budget.html"
    for viewer in ("anon", "bob"):
        assert_denied(raw_request(new, cookie=cookies[viewer]), path, f"{viewer} {new}")
    assert_served(raw_request(new, cookie=cookies["alice"]), path)
    # The old name is remembered as restricted, so it answers 403, not 404
    assert_denied(raw_request("/" + path, cookie=cookies["alice"]), path, "old name")

    wait_for(lambda: f"{area}-new" in raw_request("/", cookie=cookies["alice"]).text,
             "alice's index to show the renamed folder")
    assert f"{area}-new" not in raw_request("/", cookie=cookies["bob"]).text
    assert f"{area}-new" not in raw_request("/").text


def test_restricted_folder_takes_over_a_public_folders_name(cookies, area):
    pub = _put(f"{area}-site", "index-page.html", {"access": "public"})
    secret = _put(f"{area}-staging", "index-page.html", FIN)
    assert_served(raw_request("/" + pub), pub)

    os.rename(CONTENT / f"{area}-site", CONTENT / f"{area}-retired")
    os.rename(CONTENT / f"{area}-staging", CONTENT / f"{area}-site")
    for viewer in ("anon", "bob"):
        assert_denied(raw_request("/" + pub, cookie=cookies[viewer]), secret, f"{viewer} /{pub}")
    assert_served(raw_request("/" + pub, cookie=cookies["alice"]), secret)


def test_swapped_folders_with_identical_meta_stamps(cookies, area):
    """rsync/tar can leave two meta.json files with the same size and mtime;
    swapping the folders must swap their access too (no stale ACL cache)."""
    a = _put(f"{area}-a", "page.html", FIN)
    b = _put(f"{area}-b", "page.html", SUP)
    stamp = time.time_ns() - 10**9
    for folder in (f"{area}-a", f"{area}-b"):
        meta = CONTENT / folder / "meta.json"
        os.utime(meta, ns=(stamp, stamp))
    assert (CONTENT / a).parent.joinpath("meta.json").stat().st_size == \
        (CONTENT / b).parent.joinpath("meta.json").stat().st_size
    # Prime the generator's ACL cache with the current layout
    assert_served(raw_request("/" + a, cookie=cookies["alice"]), a)
    assert_served(raw_request("/" + b, cookie=cookies["bob"]), b)

    os.rename(CONTENT / f"{area}-a", CONTENT / f"{area}-tmp")
    os.rename(CONTENT / f"{area}-b", CONTENT / f"{area}-a")
    os.rename(CONTENT / f"{area}-tmp", CONTENT / f"{area}-b")

    # /…-a/page.html is now the support folder's page
    assert_denied(raw_request("/" + a, cookie=cookies["alice"]), b, "alice after swap")
    assert_served(raw_request("/" + a, cookie=cookies["bob"]), b)
    assert_denied(raw_request("/" + b, cookie=cookies["bob"]), a, "bob after swap")
    assert_served(raw_request("/" + b, cookie=cookies["alice"]), a)


@pytest.mark.parametrize("how", ["in-place", "atomic-replace"])
def test_tightening_meta_json_takes_effect_immediately(cookies, area, how):
    path = _put(f"{area}-x", "report.html", {"access": "public"})
    assert_served(raw_request("/" + path), path)
    meta = CONTENT / f"{area}-x" / "meta.json"
    new = json.dumps(FIN)
    if how == "in-place":
        meta.write_text(new)
    else:  # what rsync and editors do: write a temp file, rename over
        tmp = meta.with_name(".meta.json.tmp")
        tmp.write_text(new)
        os.replace(tmp, meta)
    for viewer in ("anon", "bob"):
        assert_denied(raw_request("/" + path, cookie=cookies[viewer]), path, f"{viewer} after {how}")
    assert_served(raw_request("/" + path, cookie=cookies["alice"]), path)


def test_corrupted_meta_json_fails_closed(cookies, area):
    path = _put(f"{area}-x", "report.html", FIN)
    (CONTENT / f"{area}-x" / "meta.json").write_text('{"access": "group", "groups": ')
    for viewer in ("anon", "alice", "bob"):
        assert_denied(raw_request("/" + path, cookie=cookies[viewer]), path, viewer)
    assert_served(raw_request("/" + path, cookie=cookies["carol"]), path)


def test_restricted_folder_losing_meta_json_fails_closed(cookies, area):
    """A group folder whose meta.json disappears (botched rsync, stray rm)
    becomes admin-only, not open to every signed-in user."""
    path = _put(f"{area}-x", "report.html", FIN)
    assert_served(raw_request("/" + path, cookie=cookies["alice"]), path)  # seen restricted
    (CONTENT / f"{area}-x" / "meta.json").unlink()
    for viewer in ("anon", "alice", "bob"):
        assert_denied(raw_request("/" + path, cookie=cookies[viewer]), path, viewer)
    assert_served(raw_request("/" + path, cookie=cookies["carol"]), path)
    assert not (CONTENT / ".access-state.json").exists() or \
        raw_request("/.access-state.json", cookie=cookies["carol"]).status == 404


def test_folder_never_restricted_keeps_signed_in_default(cookies, area):
    path = _put(f"{area}-x", "notes.html")
    assert_served(raw_request("/" + path, cookie=cookies["bob"]), path)
    assert_denied(raw_request("/" + path), path)


def test_symlink_added_later_into_restricted_folder(cookies, area):
    write_folder(f"{area}-pub", {"access": "public"}, [])
    link = CONTENT / f"{area}-pub" / "shortcut.html"
    link.symlink_to("../alice-private/diary.html")
    for viewer in ("anon", "bob"):
        assert_denied(raw_request(f"/{area}-pub/shortcut.html", cookie=cookies[viewer]),
                      "alice-private/diary.html", viewer)
