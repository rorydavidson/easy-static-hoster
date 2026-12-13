import base64

import pytest

import branding
import generate
import shortlinks_server
from test_access import (  # noqa: F401
    BOB, CAROL, TOKEN, _env, as_user, client, content, cookie, cookie_identity,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
JPG = b"\xff\xd8\xff\xe0" + b"\0" * 32
GIF = b"GIF89a" + b"\0" * 32
WEBP = b"RIFF\0\0\0\0WEBPVP8 " + b"\0" * 16
SVG = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>'


# ── Storage ──────────────────────────────────────────────────────────────────

def test_no_branding_by_default(tmp_path):
    assert branding.current(tmp_path) == {"logo": None, "banner": None}


@pytest.mark.parametrize("name,data", [
    ("a.png", PNG), ("a.JPG", JPG), ("a.jpeg", JPG), ("a.gif", GIF), ("a.webp", WEBP), ("a.svg", SVG),
])
def test_save_valid_images(tmp_path, name, data):
    stored = branding.save(tmp_path, "logo", name, data)
    assert stored.startswith("logo.")
    url = branding.current(tmp_path)["logo"]
    assert url.startswith(f"/_branding/{stored}?v=")


def test_replacing_with_another_type_keeps_one_file(tmp_path):
    branding.save(tmp_path, "banner", "b.png", PNG)
    branding.save(tmp_path, "banner", "b.svg", SVG)
    assert sorted(p.name for p in (tmp_path / ".branding").iterdir()) == ["banner.svg"]
    assert branding.current(tmp_path)["banner"].startswith("/_branding/banner.svg?v=")


def test_url_changes_when_image_changes(tmp_path):
    branding.save(tmp_path, "logo", "a.png", PNG)
    first = branding.current(tmp_path)["logo"]
    branding.save(tmp_path, "logo", "a.png", PNG + b"more")
    assert branding.current(tmp_path)["logo"] != first


def test_remove(tmp_path):
    branding.save(tmp_path, "logo", "a.png", PNG)
    assert branding.remove(tmp_path, "logo") is True
    assert branding.current(tmp_path)["logo"] is None
    assert branding.remove(tmp_path, "logo") is False


@pytest.mark.parametrize("name,data,msg", [
    ("a.png", JPG, "not a valid PNG"),
    ("a.jpg", PNG, "not a valid JPG"),
    ("a.html", b"<html>", "PNG, JPEG"),
    ("a.svg.html", SVG, "PNG, JPEG"),
    ("a", PNG, "PNG, JPEG"),
    ("a.png", b"", "empty"),
    ("a.png", PNG + b"\0" * branding.MAX_BYTES, "too large"),
    ("a.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "not a valid SVG"),
    ("a.svg", b'<!DOCTYPE x [<!ENTITY a "b">]><svg/>', "not a valid SVG"),
    ("a.svg", b"<html><body>no svg</body></html>", "not a valid SVG"),
    ("a.svg", b"\xff\xfe<svg/>", "not a valid SVG"),
])
def test_rejects_bad_uploads(tmp_path, name, data, msg):
    with pytest.raises(branding.BrandingError, match=msg):
        branding.save(tmp_path, "logo", name, data)
    assert branding.current(tmp_path)["logo"] is None


def test_unknown_kind(tmp_path):
    with pytest.raises(branding.BrandingError):
        branding.save(tmp_path, "favicon", "a.png", PNG)
    with pytest.raises(branding.BrandingError):
        branding.remove(tmp_path, "../x")


# ── API ──────────────────────────────────────────────────────────────────────

def _upload(client, headers, kind="logo", name="logo.png", data=PNG):
    return client.post(f"/api/branding/{kind}", headers={**headers, "X-Filename": name}, data=data)


def test_only_admins_can_change_branding_in_oidc(client, content):
    assert _upload(client, as_user(None)).status_code == 401
    assert _upload(client, as_user(BOB)).status_code == 403
    assert client.post("/api/branding/logo/remove", headers=as_user(BOB)).status_code == 403
    assert not (content / ".branding").exists()
    r = _upload(client, as_user(CAROL))
    assert r.status_code == 200 and r.get_json()["logo"].startswith("/_branding/logo.png")
    r = client.post("/api/branding/logo/remove", headers=as_user(CAROL))
    assert r.status_code == 200 and r.get_json()["logo"] is None


def test_branding_api_validates(client, content):
    assert _upload(client, as_user(CAROL), kind="favicon").status_code == 404
    assert _upload(client, as_user(CAROL), name="x.png", data=b"not png").status_code == 400
    assert _upload(client, as_user(CAROL), name="../../x.png").status_code == 200
    assert sorted(p.name for p in (content / ".branding").iterdir()) == ["logo.png"]


def test_branding_basic_auth_and_no_auth(client, content, monkeypatch):
    monkeypatch.setattr(shortlinks_server, "_OIDC_MODE", False)
    monkeypatch.setenv("BASIC_AUTH", "admin:secret")
    good = {"Authorization": "Basic " + base64.b64encode(b"admin:secret").decode()}
    assert _upload(client, {}).status_code == 401
    assert _upload(client, good, kind="banner", name="b.svg", data=SVG).status_code == 200
    monkeypatch.setattr(shortlinks_server, "_UPLOAD_ENABLED", False)
    assert _upload(client, good).status_code == 403


def test_public_endpoint_carries_branding(client, content):
    branding.save(content, "banner", "b.png", PNG)
    shortlinks_server.set_index_context(generate.build_context(content, "T"))
    data = client.get("/api/public", headers={"X-Generator-Token": TOKEN}).get_json()
    assert data["branding"]["banner"].startswith("/_branding/banner.png")
    assert data["branding"]["logo"] is None


# ── Rendering ────────────────────────────────────────────────────────────────

def _oidc_index(client, content, monkeypatch, who):
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://idp.invalid")
    monkeypatch.setattr(generate, "oidc_logout_url", lambda: "")
    shortlinks_server.set_index_context(generate.build_context(content, "T"))
    cookie(client, who)
    return client.get("/_index", headers={"X-Generator-Token": TOKEN}).get_data(as_text=True)


def test_navbar_uses_custom_logo_or_default(client, content, cookie_identity, monkeypatch):
    html = _oidc_index(client, content, monkeypatch, "bob")
    assert '<svg class="logo"' in html and '<img class="logo"' not in html
    branding.save(content, "logo", "l.svg", SVG)
    html = _oidc_index(client, content, monkeypatch, "bob")
    assert '<img class="logo" src="/_branding/logo.svg?v=' in html
    assert '<svg class="logo"' not in html


def test_branding_button_only_for_admins(client, content, cookie_identity, monkeypatch):
    assert 'onclick="openBranding()"' not in _oidc_index(client, content, monkeypatch, "bob")
    assert 'onclick="openBranding()"' in _oidc_index(client, content, monkeypatch, "carol")


def test_banner_on_index_only_outside_oidc(client, content, cookie_identity, monkeypatch):
    branding.save(content, "banner", "b.png", PNG)
    assert 'class="site-banner"' not in _oidc_index(client, content, monkeypatch, "bob")
    monkeypatch.delenv("OIDC_ISSUER_URL")
    html = shortlinks_server.render_index_html(generate.build_context(content, "T"))
    assert '<div class="site-banner"><img src="/_branding/banner.png?v=' in html


def test_branding_folder_never_listed(content):
    branding.save(content, "logo", "l.png", PNG)
    folders = [c["folder"] for c in generate.build_context(content, "T")["categories"]]
    assert ".branding" not in folders
