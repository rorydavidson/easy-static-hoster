"""Site branding: a navbar logo and a landing-page banner, set by an admin.

Images live in CONTENT_DIR/.branding/ (a dot-folder: never listed in the
index) as logo.<ext> and banner.<ext>. nginx serves them at /_branding/
without sign-in, because the OIDC sign-in page shows them, and with a
sandbox CSP so an SVG opened directly cannot run script. With no logo the
built-in one is used; with no banner none is shown.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

DIRNAME = ".branding"
URL_PREFIX = "/_branding/"
KINDS = ("logo", "banner")
MAX_BYTES = 2 * 1024 * 1024
# Must match the extensions nginx's /_branding/ location serves
EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")


class BrandingError(ValueError):
    """An upload that is not an acceptable image; the message is for the user."""


def _dir(content_dir: Path) -> Path:
    return content_dir / DIRNAME


def _existing(content_dir: Path, kind: str) -> list[Path]:
    d = _dir(content_dir)
    return [d / f"{kind}{ext}" for ext in EXTENSIONS if (d / f"{kind}{ext}").is_file()]


def current(content_dir: Path) -> dict:
    """{"logo": url | None, "banner": url | None}; the URL changes with the file."""
    out: dict = {}
    for kind in KINDS:
        url = None
        try:
            found = _existing(content_dir, kind)
            if found:
                st = found[0].stat()
                url = f"{URL_PREFIX}{found[0].name}?v={st.st_mtime_ns:x}{st.st_size:x}"
        except OSError as exc:
            log.warning("Cannot read %s image: %s", kind, exc)
        out[kind] = url
    return out


def _looks_like(ext: str, data: bytes) -> bool:
    """Check the content matches the extension, so nginx's type is honest."""
    if ext == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == ".gif":
        return data[:6] in (b"GIF87a", b"GIF89a")
    if ext == ".webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if ext == ".svg":
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return False
        lower = text.lower()
        # No entity tricks; scripts can't run from <img> or the sandboxed URL,
        # but there is no reason to store them either
        if "<!entity" in lower or "<script" in lower:
            return False
        return "<svg" in lower[:4096]
    return False


def save(content_dir: Path, kind: str, filename: str, data: bytes) -> str:
    """Store an uploaded image for `kind`, replacing any previous one."""
    if kind not in KINDS:
        raise BrandingError("unknown image kind")
    ext = Path(filename).suffix.lower()
    if ext not in EXTENSIONS:
        raise BrandingError("use a PNG, JPEG, GIF, WebP or SVG image")
    if not data:
        raise BrandingError("empty file")
    if len(data) > MAX_BYTES:
        raise BrandingError(f"image too large (max {MAX_BYTES // 1024 // 1024} MB)")
    if not _looks_like(ext, data):
        raise BrandingError(f"the file is not a valid {ext[1:].upper()} image")

    d = _dir(content_dir)
    d.mkdir(exist_ok=True)
    dest = d / f"{kind}{ext}"
    tmp = d / f"{kind}{ext}.tmp"
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    # Only one image per kind: drop one with another extension
    for old in _existing(content_dir, kind):
        if old != dest:
            old.unlink(missing_ok=True)
    return dest.name


def remove(content_dir: Path, kind: str) -> bool:
    """Delete the image for `kind`; True if there was one."""
    if kind not in KINDS:
        raise BrandingError("unknown image kind")
    found = _existing(content_dir, kind)
    for f in found:
        f.unlink(missing_ok=True)
    return bool(found)
