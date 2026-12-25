"""What may be published as an attachment: passive media only, recognised by extension and
content, stored under a name made from its content, and for JPEG, PNG and WebP without camera
and editor metadata (EXIF, GPS, XMP, comments).

The blog serves these files from its own origin and, in the `folder` layout, puts them inside the
content collection, so anything a browser or the site build would run or render as a page
(HTML, SVG, Markdown, MDX, scripts, ...) is refused."""
import hashlib
import os
import re
import zlib
from typing import Optional, Tuple


class AttachmentError(ValueError):
    """Short message, safe to show in a chat."""


def _ftyp(head: bytes) -> bool:
    return head[4:8] == b"ftyp"


# extension -> (stored extension, does the file start like that type)
_TYPES = {
    "jpg": ("jpg", lambda h: h.startswith(b"\xff\xd8\xff")),
    "jpeg": ("jpg", lambda h: h.startswith(b"\xff\xd8\xff")),
    "png": ("png", lambda h: h.startswith(b"\x89PNG\r\n\x1a\n")),
    "gif": ("gif", lambda h: h.startswith((b"GIF87a", b"GIF89a"))),
    "webp": ("webp", lambda h: h.startswith(b"RIFF") and h[8:12] == b"WEBP"),
    "avif": ("avif", _ftyp),
    "mp4": ("mp4", _ftyp),
    "m4a": ("m4a", _ftyp),
    "mov": ("mov", _ftyp),
    "webm": ("webm", lambda h: h.startswith(b"\x1a\x45\xdf\xa3")),
    "mp3": ("mp3", lambda h: h.startswith(b"ID3") or (len(h) > 1 and h[0] == 0xFF and h[1] & 0xE0 == 0xE0)),
    "aac": ("aac", lambda h: len(h) > 1 and h[0] == 0xFF and h[1] & 0xF6 == 0xF0),
    "ogg": ("ogg", lambda h: h.startswith(b"OggS")),
    "opus": ("opus", lambda h: h.startswith(b"OggS")),
    "pdf": ("pdf", lambda h: h.startswith(b"%PDF-")),
}
ALLOWED_EXTENSIONS = tuple(sorted(_TYPES))


def check_file(path: str) -> str:
    """The extension to store the file with, after reading only its first bytes. Raises
    AttachmentError for a type that is not allowed or content that does not match the name."""
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    if ext not in _TYPES:
        raise AttachmentError("This file type cannot be published (allowed: " + ", ".join(ALLOWED_EXTENSIONS) + ")")
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        raise AttachmentError("The attached file is no longer available")
    stored, matches = _TYPES[ext]
    if not matches(head):
        raise AttachmentError(f"The file content does not match its .{ext} name")
    return stored


def prepare(data: bytes, ext: str) -> Tuple[str, bytes]:
    """(file name, content) to commit for a file of a type check_file() accepted."""
    strip = {"jpg": _strip_jpeg, "png": _strip_png, "webp": _strip_webp}.get(ext)
    if strip:
        try:
            data = strip(data)
        except (IndexError, ValueError):
            raise AttachmentError("The image is damaged and its metadata cannot be removed")
    return f"{hashlib.sha256(data).hexdigest()[:16]}.{ext}", data


# Segments (JPEG) or chunks (PNG, WebP) an image may consist of. Each one costs an object while the
# file is taken apart, so millions of tiny ones would use far more memory than the file is big.
# Real files have a few hundred at most (PNG: some thousands, its pixel data comes in pieces).
MAX_BLOCKS = 10_000


# --- metadata removal -------------------------------------------------------------------------
# Lossless: the image data is copied as it is, only metadata blocks are left out. The one thing
# kept from EXIF is the orientation, without which a camera photo would be shown rotated.

def _orientation(tiff: bytes) -> Optional[int]:
    """The orientation tag (2..8; 1 is the default) of a TIFF/EXIF block, else None."""
    order = {b"II": "little", b"MM": "big"}.get(tiff[:2])
    if not order:
        return None
    ifd = int.from_bytes(tiff[4:8], order)
    for i in range(int.from_bytes(tiff[ifd:ifd + 2], order)):
        entry = tiff[ifd + 2 + 12 * i:ifd + 14 + 12 * i]
        if len(entry) < 12:
            break
        if int.from_bytes(entry[:2], order) == 0x0112:
            value = int.from_bytes(entry[8:10], order)
            return value if 2 <= value <= 8 else None
    return None


def _orientation_tiff(value: int) -> bytes:
    """A TIFF block that holds nothing but the orientation."""
    return (b"MM\x00\x2a\x00\x00\x00\x08\x00\x01\x01\x12\x00\x03\x00\x00\x00\x01"
            + value.to_bytes(2, "big") + b"\x00\x00\x00\x00\x00\x00")


# the next marker after compressed data (FF00 is a literal FF, FFD0..FFD7 are restart markers)
_SCAN_END = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")


def _strip_jpeg(data: bytes) -> bytes:
    """Keeps the image segments, JFIF (APP0), the colour profile (APP2 ICC) and Adobe (APP14);
    drops every other APPn and comments, and anything after the end-of-image marker (motion photos
    and multi-picture files append further data there, with metadata of its own)."""
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("not a JPEG")
    parts = []
    orientation = None
    segments = 0
    pos = 2
    while True:
        if data[pos] != 0xFF:
            raise ValueError("marker expected")
        while data[pos] == 0xFF:
            pos += 1
        marker = data[pos]
        pos += 1
        if marker == 0xD9:
            parts.append(b"\xff\xd9")
            break
        # restart markers belong inside compressed data, which is skipped as a whole below
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            raise ValueError("unexpected marker")
        segments += 1
        if segments > MAX_BLOCKS:
            raise ValueError("too many segments")
        length = int.from_bytes(data[pos:pos + 2], "big")
        if length < 2 or pos + length > len(data):
            raise ValueError("bad segment length")
        segment = data[pos:pos + length]
        pos += length
        if marker == 0xE1 and segment[2:8] == b"Exif\x00\x00":
            orientation = orientation or _orientation(segment[8:])
            continue
        if marker == 0xFE or (0xE1 <= marker <= 0xEF and marker != 0xEE
                              and not (marker == 0xE2 and segment[2:14] == b"ICC_PROFILE\x00")):
            continue
        parts.append(bytes((0xFF, marker)) + segment)
        if marker == 0xDA:  # start of scan: compressed data follows
            end = _SCAN_END.search(data, pos)
            if not end:  # no end marker: viewers accept that, and there is nothing but image data left
                parts.append(data[pos:])
                break
            parts.append(data[pos:end.start()])
            pos = end.start()
    if orientation:
        exif = b"Exif\x00\x00" + _orientation_tiff(orientation)
        # JFIF, when present, must stay first
        at = 1 if parts and parts[0].startswith(b"\xff\xe0") else 0
        parts.insert(at, b"\xff\xe1" + (len(exif) + 2).to_bytes(2, "big") + exif)
    return b"\xff\xd8" + b"".join(parts)


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return len(payload).to_bytes(4, "big") + kind + payload + zlib.crc32(kind + payload).to_bytes(4, "big")


def _strip_png(data: bytes) -> bytes:
    """Drops text, time and EXIF chunks, and anything after IEND."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    parts = [data[:8]]
    pos = 8
    chunks = 0
    while pos < len(data):
        chunks += 1
        if chunks > MAX_BLOCKS:
            raise ValueError("too many chunks")
        length = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > len(data):
            raise ValueError("bad chunk length")
        if kind == b"eXIf":
            orientation = _orientation(data[pos + 8:end - 4])
            if orientation:
                parts.append(_png_chunk(b"eXIf", _orientation_tiff(orientation)))
        elif kind not in (b"tEXt", b"zTXt", b"iTXt", b"tIME"):
            parts.append(data[pos:end])
        pos = end
        if kind == b"IEND":
            break
    return b"".join(parts)


def _strip_webp(data: bytes) -> bytes:
    """Drops the EXIF and XMP chunks, and anything after the RIFF container."""
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("not a WebP")
    total = 8 + int.from_bytes(data[4:8], "little")
    if total > len(data):
        raise ValueError("truncated")
    parts = []
    orientation = None
    extended = None  # index of the VP8X chunk, which flags the metadata chunks
    pos = 12
    chunks = 0
    while pos < total:
        chunks += 1
        if chunks > MAX_BLOCKS:
            raise ValueError("too many chunks")
        kind = data[pos:pos + 4]
        length = int.from_bytes(data[pos + 4:pos + 8], "little")
        end = pos + 8 + length + (length & 1)
        if pos + 8 + length > total:
            raise ValueError("bad chunk length")
        chunk = data[pos:end]
        pos = end
        if kind == b"EXIF":
            tiff = chunk[8:8 + length]
            orientation = orientation or _orientation(tiff[6:] if tiff.startswith(b"Exif\x00\x00") else tiff)
            continue
        if kind == b"XMP ":
            continue
        if kind == b"VP8X":
            extended = len(parts)
            chunk = chunk[:8] + bytes((chunk[8] & ~0x0C,)) + chunk[9:]
        parts.append(chunk)
    if orientation and extended is not None:
        vp8x = parts[extended]
        parts[extended] = vp8x[:8] + bytes((vp8x[8] | 0x08,)) + vp8x[9:]
        tiff = _orientation_tiff(orientation)  # even length, so no padding
        parts.append(b"EXIF" + len(tiff).to_bytes(4, "little") + tiff)
    body = b"WEBP" + b"".join(parts)
    return b"RIFF" + len(body).to_bytes(4, "little") + body
