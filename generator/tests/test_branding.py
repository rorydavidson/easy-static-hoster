"""Site logo and landing banner: validation, storage, API, index and nginx."""

import base64
import re
from pathlib import Path

import pytest

import access
import branding
import generate
import shortlinks_server
from access import Identity
from shortlinks_server import app

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
GIF = b"GIF89a" + b"\x00" * 64
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 64
SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
       b'<rect width="10" height="10" fill="#123456"/></svg>')

TOKEN = "test-token"
ADMIN = Identity(email="carol@example.com", groups=frozenset({"users", "admins"}))
USER = Identity(email="bob@example.com", groups=frozenset({"users"}))
NGINX_CONF = Path(__file__).resolve().parents[2] / "nginx" / "nginx.conf"
SIGN_IN = Path(__file__).resolve().parents[2] / "oauth2-proxy" / "sign_in.html"


@pytest.fixture
def content(tmp_path):
    c = tmp_path / "content"
    c.mkdir()
    (c / "reports").mkdir()
    (c / "reports" / "a.html").write_text("<title>A</title>")
    return c


# ── SVG sanitising ───────────────────────────────────────────────────────────

def test_svg_keeps_drawing():
    out = branding.sanitize_svg(SVG).decode()
    assert "<rect" in out and 'fill="#123456"' in out and 'viewBox="0 0 10 10"' in out


@pytest.mark.parametrize("payload,forbidden", [
    (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "script"),
    (b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>', "onload"),
    (b'<svg xmlns="http://www.w3.org/2000/svg"><rect onclick="x()" width="1"/></svg>', "onclick"),
    (b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><div xmlns="http://www.w3.org/1999/xhtml">'
     b'<iframe src="https://evil"/></div></foreignObject></svg>', "iframe"),
    (b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
     b'<a xlink:href="javascript:alert(1)"><rect width="1"/></a></svg>', "javascript"),
    (b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
     b'<use xlink:href="https://evil.example/x.svg#a"/></svg>', "evil"),
    (b'<svg xmlns="http://www.w3.org/2000/svg"><image href="https://evil.example/t.png"/></svg>', "evil"),
    (b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:url(https://evil.example/t)"/></svg>', "evil"),
    (b'<svg xmlns="http://www.w3.org/2000/svg"><style>@import url(https://evil.example/x.css);</style></svg>',
     "evil"),
    (b'<svg xmlns="http://www.w3.org/2000/svg"><set attributeName="href" to="javascript:alert(1)"/></svg>',
     "javascript"),
    (b'<svg xmlns="http://www.w3.org/2000/svg"><rect fill="url(data:image/svg+xml,x)"/></svg>', "data:"),
])
def test_svg_strips_active_content(payload, forbidden):
    out = branding.sanitize_svg(payload).decode().lower()
    assert forbidden not in out
    assert out.count("<svg") == 1


def test_svg_keeps_internal_references():
    svg = (b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
           b'<defs><linearGradient id="g"><stop offset="0" stop-color="#fff"/></linearGradient>'
           b'<path id="p" d="M0 0h1"/></defs>'
           b'<rect fill="url(#g)" width="1" height="1"/><use xlink:href="#p"/></svg>')
    out = branding.sanitize_svg(svg).decode()
    assert 'fill="url(#g)"' in out and 'href="#p"' in out


@pytest.mark.parametrize("payload", [
    b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "aaaa">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>',
    b'<!DOCTYPE svg SYSTEM "file:///etc/passwd"><svg xmlns="http://www.w3.org/2000/svg"/>',
    b'<html><body>not svg</body></html>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><rect></svg>',
    b'\xff\xfe<\x00s\x00',
])
def test_svg_refused(payload):
    with pytest.raises(branding.BrandingError):
        branding.sanitize_svg(payload)


# ── Type and size checks ─────────────────────────────────────────────────────

@pytest.mark.parametrize("name,data", [
    ("logo.png", PNG), ("logo.jpg", JPEG), ("logo.JPEG", JPEG),
    ("logo.gif", GIF), ("logo.webp", WEBP), ("logo.svg", SVG),
])
def test_valid_images_accepted(content, name, data):
    path = branding.save(content, "logo", name, data)
    assert path.parent == content / ".site"
    assert branding.find(content, "logo") == path


@pytest.mark.parametrize("name,data", [
    ("logo.png", b"<html><script>alert(1)</script></html>"),   # wrong magic
    ("logo.jpg", PNG),
    ("logo.gif", b"GIF00a"),
    ("logo.webp", b"RIFF\x00\x00\x00\x00WAVE"),
    ("logo.html", b"<html></html>"),
    ("logo.ico", b"\x00\x00\x01\x00"),
    ("logo", PNG),
    ("logo.png", b""),
])
def test_bad_images_refused(content, name, data):
    with pytest.raises(branding.BrandingError):
        branding.save(content, "logo", name, data)
    assert branding.find(content, "logo") is None


def test_size_limit(content):
    with pytest.raises(branding.BrandingError, match="too large"):
        branding.save(content, "banner", "b.png", PNG + b"\x00" * branding.MAX_BYTES)


def test_new_upload_replaces_other_format_and_remove(content):
    branding.save(content, "logo", "a.svg", SVG)
    branding.save(content, "logo", "b.png", PNG)
    assert sorted(p.name for p in (content / ".site").iterdir()) == ["logo.png"]
    assert branding.public_url(content, "logo").startswith("/_branding/logo?v=")
    assert branding.public_url(content, "banner") == ""
    assert branding.remove(content, "logo") is True
    assert branding.remove(content, "logo") is False
    assert branding.public_url(content, "logo") == ""


def test_unknown_kind(content):
    with pytest.raises(branding.BrandingError):
        branding.save(content, "../../x", "a.png", PNG)


def test_symlinked_logo_ignored(content, tmp_path):
    (content / ".site").mkdir()
    secret = tmp_path / "secret.png"
    secret.write_bytes(PNG)
    (content / ".site" / "logo.png").symlink_to(secret)
    assert branding.find(content, "logo") is None


# ── API ──────────────────────────────────────────────────────────────────────

def _basic(user="admin", pw="secret"):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


def _upload(client, kind, name, data, headers):
    return client.post(f"/api/branding/{kind}", data=data,
                       headers={**headers, "X-Filename": name,
                                "Content-Type": "application/octet-stream"})


@pytest.fixture
def basic_client(content, monkeypatch):
    app.config["TESTING"] = True
    monkeypatch.setenv("BASIC_AUTH", "admin:secret")
    monkeypatch.setattr(shortlinks_server, "CONTENT_DIR", content)
    monkeypatch.setattr(shortlinks_server, "_OIDC_MODE", False)
    monkeypatch.setattr(shortlinks_server, "_UPLOAD_ENABLED", True)
    monkeypatch.setattr(shortlinks_server, "_rebuild_hook", None)
    with app.test_client() as c:
        yield c


@pytest.fixture
def oidc_client(content, monkeypatch):
    app.config["TESTING"] = True
    monkeypatch.setenv("OIDC_ADMIN_GROUP", "admins")
    access.clear_caches()
    monkeypatch.setattr(shortlinks_server, "CONTENT_DIR", content)
    monkeypatch.setattr(shortlinks_server, "_OIDC_MODE", True)
    monkeypatch.setattr(shortlinks_server, "_UPLOAD_ENABLED", True)
    monkeypatch.setattr(shortlinks_server, "_GENERATOR_TOKEN", TOKEN)
    monkeypatch.setattr(shortlinks_server, "_rebuild_hook", None)
    with app.test_client() as c:
        yield c
    access.clear_caches()


def _oidc(identity, token=TOKEN):
    return {"X-Generator-Token": token, "X-Forwarded-User": identity.email,
            "X-Forwarded-Email": identity.email,
            "X-Forwarded-Groups": ",".join(identity.groups)}


def test_api_basic_auth(basic_client, content):
    assert _upload(basic_client, "logo", "l.png", PNG, {}).status_code == 401
    assert _upload(basic_client, "logo", "l.png", PNG, _basic(pw="wrong")).status_code == 401
    assert branding.find(content, "logo") is None

    r = _upload(basic_client, "logo", "l.png", PNG, _basic())
    assert r.status_code == 200 and r.get_json()["url"].startswith("/_branding/logo?v=")
    assert (content / ".site" / "logo.png").read_bytes() == PNG

    r = _upload(basic_client, "banner", "b.png", b"<script>", _basic())
    assert r.status_code == 400 and "PNG" in r.get_json()["error"]

    assert basic_client.delete("/api/branding/logo").status_code == 401
    assert basic_client.delete("/api/branding/logo", headers=_basic()).get_json() == \
        {"ok": True, "removed": True}
    assert not (content / ".site" / "logo.png").exists()


def test_api_unknown_kind_and_empty_body(basic_client):
    assert _upload(basic_client, "favicon", "f.png", PNG, _basic()).status_code == 404
    assert _upload(basic_client, "logo", "f.png", b"", _basic()).status_code == 400


def test_api_disabled_without_auth(basic_client, monkeypatch):
    monkeypatch.setattr(shortlinks_server, "_UPLOAD_ENABLED", False)
    assert _upload(basic_client, "logo", "l.png", PNG, _basic()).status_code == 403


def test_api_oidc_admins_only(oidc_client, content):
    assert _upload(oidc_client, "logo", "l.png", PNG, {"X-Generator-Token": TOKEN}).status_code == 401
    assert _upload(oidc_client, "logo", "l.png", PNG, _oidc(ADMIN, token="bad")).status_code == 401
    r = _upload(oidc_client, "logo", "l.png", PNG, _oidc(USER))
    assert r.status_code == 403
    assert oidc_client.delete("/api/branding/logo", headers=_oidc(USER)).status_code == 403
    assert branding.find(content, "logo") is None

    assert _upload(oidc_client, "banner", "b.svg", SVG, _oidc(ADMIN)).status_code == 200
    assert branding.find(content, "banner").name == "banner.svg"
    assert oidc_client.delete("/api/branding/banner", headers=_oidc(ADMIN)).status_code == 200
    assert branding.find(content, "banner") is None


def test_branding_folder_name_reserved(basic_client):
    r = basic_client.post("/api/mkdir", headers={**_basic(), "X-Folder": "_branding"})
    assert r.status_code == 400


# ── Index ────────────────────────────────────────────────────────────────────

def _render(content, monkeypatch, **env):
    for k in ("BASIC_AUTH", "OIDC_ISSUER_URL"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(generate, "oidc_logout_url", lambda: "")
    ctx = generate.build_context(content, "Site")
    return ctx, shortlinks_server.render_index_html(ctx)


def test_index_defaults(content, monkeypatch):
    ctx, html = _render(content, monkeypatch)
    assert ctx["site_logo"] == "" and ctx["site_banner"] == ""
    assert '<svg class="logo"' in html
    assert "site-banner" not in html.split("</style>")[1]
    assert 'onclick="openBranding()"' not in html.split("</style>")[1].split("<script>")[0]


def test_index_shows_uploaded_logo_and_banner(content, monkeypatch):
    branding.save(content, "logo", "l.png", PNG)
    branding.save(content, "banner", "b.svg", SVG)
    ctx, html = _render(content, monkeypatch)
    assert re.search(r'<img class="logo site-logo" src="/_branding/logo\?v=\d+"', html)
    assert '<svg class="logo"' not in html
    assert re.search(r'class="site-banner"><img src="/_branding/banner\?v=\d+"', html)
    # .site/ is never a category
    assert [c["folder"] for c in ctx["categories"]] == ["reports"]


def test_index_branding_button_basic_auth(content, monkeypatch):
    _, html = _render(content, monkeypatch, BASIC_AUTH="admin:secret")
    body = html.split("</style>")[1]
    assert 'onclick="openBranding()"' in body and 'id="brand-user"' in body


def test_index_branding_button_oidc_admins_only(content, monkeypatch):
    monkeypatch.setenv("OIDC_ADMIN_GROUP", "admins")
    access.clear_caches()
    ctx, _ = _render(content, monkeypatch, OIDC_ISSUER_URL="https://idp.invalid")

    def body(identity):
        html = shortlinks_server.render_index_html(shortlinks_server.filter_context(ctx, identity))
        return html.split("</style>")[1]

    assert 'onclick="openBranding()"' in body(ADMIN) and 'id="brand-user"' not in body(ADMIN)
    assert 'onclick="openBranding()"' not in body(USER)
    assert 'onclick="openBranding()"' not in body(None)
    access.clear_caches()


# ── nginx: logos public, everything else in .site/ private ───────────────────

def _location(conf, match):
    start = conf.index(f"location {match} {{")
    return conf[start:conf.index("}", start)]


# These read files outside generator/, which the Docker build's test stage
# does not have; CI's Python job runs them from the repository checkout
_needs_repo = pytest.mark.skipif(not NGINX_CONF.exists() or not SIGN_IN.exists(),
                                 reason="nginx/ and oauth2-proxy/ not present")


@_needs_repo
def test_nginx_serves_only_logo_and_banner():
    conf = NGINX_CONF.read_text()
    for kind in branding.KINDS:
        block = _location(conf, f"= /_branding/{kind}")
        files = re.search(r"try_files (.*?);", block).group(1).split()
        assert files[:-1] == [f"/.site/{kind}.{ext}" for ext in branding.EXTENSIONS]
        assert files[-1] == "=404"
        # Public: no per-folder auth_request, even in OIDC mode
        assert "content_auth" not in block and "auth_request" not in block
    assert "return 404" in _location(conf, "^~ /_branding/")
    # Direct requests for /.site/... hit the dot-file rule
    assert "return 404" in _location(conf, r"~ /\.")
    # A stored SVG opened directly runs nothing
    assert re.search(r'~\^/\\\.site/\s+"default-src \'none\'; [^"]*sandbox"', conf)
    assert re.search(r'~\^/_branding/\s+"default-src \'none\'; [^"]*sandbox"', conf)


@_needs_repo
def test_sign_in_page_uses_branding():
    page = SIGN_IN.read_text()
    assert 'src="/_branding/logo"' in page and 'src="/_branding/banner"' in page
