"""
Site branding: an optional navbar logo and an optional landing-page banner.

Admins upload them through the API (see shortlinks_server.py). They are kept
in a dot-folder of the content volume, which nginx never serves and the index
never lists:

    content/.site/logo.<ext>     ← replaces the built-in navbar logo
    content/.site/banner.<ext>   ← shown above the categories and on the
                                    sign-in page; none by default

nginx serves only these two files, at the fixed public URLs /_branding/logo
and /_branding/banner, with a locked-down CSP. Everything else in .site/ stays
private. Uploads are checked against their declared type (magic bytes for
raster images) and SVGs are rebuilt from an allowlist, so a logo can never
carry script.
"""

from __future__ import annotations

import io
import logging
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path

log = logging.getLogger(__name__)

BRANDING_DIRNAME = ".site"
KINDS = ("logo", "banner")
MAX_BYTES = 2 * 1024 * 1024  # 2 MB

# Lookup order; nginx's try_files in nginx.conf must list them in this order
EXTENSIONS = ("svg", "png", "jpg", "webp", "gif")

_SUFFIX_ALIASES = {"jpeg": "jpg"}

PUBLIC_PREFIX = "/_branding/"


class BrandingError(ValueError):
    """An upload that is refused; the message is safe to show the user."""


def branding_dir(content_dir: Path) -> Path:
    return content_dir / BRANDING_DIRNAME


def find(content_dir: Path, kind: str) -> Path | None:
    """The stored file for kind, or None (first match in EXTENSIONS order)."""
    folder = branding_dir(content_dir)
    for ext in EXTENSIONS:
        path = folder / f"{kind}.{ext}"
        if path.is_file() and not path.is_symlink():
            return path
    return None


def public_url(content_dir: Path, kind: str) -> str:
    """URL for the index (with a cache-busting version), or "" if none set."""
    path = find(content_dir, kind)
    if path is None:
        return ""
    try:
        version = int(path.stat().st_mtime)
    except OSError:
        return ""
    return f"{PUBLIC_PREFIX}{kind}?v={version}"


def extension_for(filename: str) -> str:
    """Normalised extension from an uploaded file's name, or BrandingError."""
    suffix = Path(filename).suffix.lower().lstrip(".")
    suffix = _SUFFIX_ALIASES.get(suffix, suffix)
    if suffix not in EXTENSIONS:
        raise BrandingError("logo must be an SVG, PNG, JPEG, WebP or GIF image")
    return suffix


# ── Content checks ────────────────────────────────────────────────────────────

def _check_raster(data: bytes, ext: str) -> None:
    ok = {
        "png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        "jpg": data.startswith(b"\xff\xd8\xff"),
        "gif": data[:6] in (b"GIF87a", b"GIF89a"),
        "webp": data[:4] == b"RIFF" and data[8:12] == b"WEBP",
    }[ext]
    if not ok:
        raise BrandingError(f"file is not a valid {ext.upper()} image")


SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"

# Presentational SVG only: no script, foreignObject, animation (which can
# rewrite href), <use> of external documents, <a>, <image> or <style>.
_ALLOWED_ELEMENTS = {
    "svg", "g", "defs", "title", "desc", "symbol", "use",
    "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
    "text", "tspan", "textPath",
    "linearGradient", "radialGradient", "stop", "pattern",
    "clipPath", "mask", "filter",
    "feBlend", "feColorMatrix", "feComponentTransfer", "feComposite",
    "feFlood", "feGaussianBlur", "feMerge", "feMergeNode", "feMorphology",
    "feOffset", "feFuncR", "feFuncG", "feFuncB", "feFuncA", "feDropShadow",
}

_ALLOWED_ATTRIBUTES = {
    "id", "class", "viewBox", "preserveAspectRatio", "width", "height",
    "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "fx", "fy",
    "d", "points", "pathLength", "transform",
    "fill", "fill-opacity", "fill-rule", "clip-rule", "clip-path", "mask",
    "filter", "opacity", "stroke", "stroke-width", "stroke-linecap",
    "stroke-linejoin", "stroke-miterlimit", "stroke-dasharray",
    "stroke-dashoffset", "stroke-opacity", "color", "display", "visibility",
    "stop-color", "stop-opacity", "offset",
    "gradientUnits", "gradientTransform", "spreadMethod",
    "patternUnits", "patternContentUnits", "patternTransform",
    "clipPathUnits", "maskUnits", "maskContentUnits",
    "filterUnits", "primitiveUnits", "in", "in2", "result", "stdDeviation",
    "dx", "dy", "mode", "operator", "k1", "k2", "k3", "k4", "values", "type",
    "tableValues", "slope", "intercept", "amplitude", "exponent", "radius",
    "flood-color", "flood-opacity",
    "font-family", "font-size", "font-weight", "font-style", "text-anchor",
    "dominant-baseline", "letter-spacing", "startOffset", "lengthAdjust",
    "textLength", "version", "href", "style",
}

# Values that could load or run something; url(#id) is the only url() allowed
_DANGEROUS_VALUE = re.compile(r"javascript:|data:|expression\s*\(|@import|url\s*\(\s*['\"]?\s*[^#'\"\s]",
                              re.IGNORECASE)


def _local(name: str) -> tuple[str, str]:
    """('{ns}tag') → (ns, tag)"""
    if name.startswith("{"):
        ns, _, local = name[1:].partition("}")
        return ns, local
    return "", name


def sanitize_svg(data: bytes) -> bytes:
    """Rebuild an SVG from an allowlist of elements and attributes.

    Refuses files that are not well-formed SVG or that use DTDs/entities
    (XXE, billion laughs). Anything outside the allowlist is dropped rather
    than refused, so ordinary editor output (Inkscape, Illustrator metadata)
    still uploads.
    """
    head = data[:4096].lower()
    if b"<!doctype" in head or b"<!entity" in data.lower():
        raise BrandingError("SVG files with a DOCTYPE or entities are not allowed")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise BrandingError("SVG must be UTF-8 text") from None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise BrandingError("file is not a valid SVG image") from None

    ns, tag = _local(root.tag)
    if tag != "svg" or ns not in ("", SVG_NS):
        raise BrandingError("file is not a valid SVG image")

    def clean(el: ET.Element) -> ET.Element:
        _, tag = _local(el.tag)
        out = ET.Element(f"{{{SVG_NS}}}{tag}")
        for name, value in el.attrib.items():
            attr_ns, attr = _local(name)
            if attr_ns not in ("", XLINK_NS) or attr not in _ALLOWED_ATTRIBUTES:
                continue
            if attr_ns == XLINK_NS and attr != "href":
                continue
            value = value.strip()
            if attr == "href":
                # Only references inside this same document
                if not value.startswith("#"):
                    continue
                out.set("href", value)
                continue
            if _DANGEROUS_VALUE.search(value):
                continue
            out.set(attr, value)
        out.text = el.text if tag in ("text", "tspan", "textPath", "title", "desc") else None
        for child in el:
            child_ns, child_tag = _local(child.tag)
            if child_ns in ("", SVG_NS) and child_tag in _ALLOWED_ELEMENTS:
                cleaned = clean(child)
                cleaned.tail = None
                out.append(cleaned)
        return out

    clean_root = clean(root)
    ET.register_namespace("", SVG_NS)
    buf = io.BytesIO()
    ET.ElementTree(clean_root).write(buf, encoding="utf-8", xml_declaration=True)
    return buf.getvalue()


def validate(data: bytes, ext: str) -> bytes:
    """The bytes to store for an upload, or BrandingError."""
    if not data:
        raise BrandingError("empty file")
    if len(data) > MAX_BYTES:
        raise BrandingError(f"image too large (max {MAX_BYTES // 1024 // 1024} MB)")
    if ext == "svg":
        return sanitize_svg(data)
    _check_raster(data, ext)
    return data


# ── Storage ───────────────────────────────────────────────────────────────────

def save(content_dir: Path, kind: str, filename: str, data: bytes) -> Path:
    """Validate and store an upload, replacing any earlier file of this kind."""
    if kind not in KINDS:
        raise BrandingError("unknown branding item")
    ext = extension_for(filename)
    clean = validate(data, ext)

    folder = branding_dir(content_dir)
    if folder.is_symlink():
        raise BrandingError("branding folder is a symlink; refusing to write")
    folder.mkdir(exist_ok=True)
    dest = folder / f"{kind}.{ext}"
    tmp = folder / f".{kind}.upload_tmp"
    tmp.write_bytes(clean)
    os.replace(tmp, dest)
    # Only one file per kind, so nginx and the index agree on which is current
    for other in EXTENSIONS:
        if other != ext:
            (folder / f"{kind}.{other}").unlink(missing_ok=True)
    return dest


def remove(content_dir: Path, kind: str) -> bool:
    """Delete the stored file(s) for kind; True if anything was removed."""
    if kind not in KINDS:
        raise BrandingError("unknown branding item")
    removed = False
    folder = branding_dir(content_dir)
    for ext in EXTENSIONS:
        path = folder / f"{kind}.{ext}"
        if path.exists() or path.is_symlink():
            path.unlink()
            removed = True
    return removed
