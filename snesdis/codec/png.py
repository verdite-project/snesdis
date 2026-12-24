"""Minimal indexed-colour PNG reader and writer (standard library only).

The graphics codec stores every picture as an 8-bit (or smaller) palette PNG whose pixel
values are the SNES colour numbers.  Only what that needs is implemented:

    write(path, width, height, pixels, palette, text=None)
        pixels: bytes, one palette index per pixel, row by row
        palette: list of (r, g, b), at most 256 entries
        text: optional dict of tEXt chunks (keyword -> string)
    read(path) -> (width, height, pixels, palette, text)
        accepts colour type 3 at bit depth 1, 2, 4 or 8 and greyscale (type 0) at the same
        depths, all five row filters, no interlace.  Greyscale samples are returned as they
        are stored (a 4-bit grey PNG gives values 0..15).

An editor that saves "indexed" PNG keeps the indices; one that converts to RGB does not,
and read() refuses such a file instead of guessing.
"""
import struct
import zlib

SIG = b"\x89PNG\r\n\x1a\n"


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def write(path, width, height, pixels, palette, text=None):
    if len(pixels) != width * height:
        raise ValueError("png.write: %d pixels for %dx%d" % (len(pixels), width, height))
    if not 1 <= len(palette) <= 256:
        raise ValueError("png.write: palette size %d" % len(palette))
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw += pixels[y * width:(y + 1) * width]
    out = [SIG, _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 3, 0, 0, 0))]
    out.append(_chunk(b"PLTE", b"".join(bytes(c) for c in palette)))
    for k, v in sorted((text or {}).items()):
        out.append(_chunk(b"tEXt", k.encode("latin-1") + b"\0" + v.encode("latin-1")))
    out.append(_chunk(b"IDAT", zlib.compress(bytes(raw), 9)))
    out.append(_chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(b"".join(out))


def _unfilter(raw, width_bytes, height, bpp):
    out = bytearray(width_bytes * height)
    pos = 0
    prev = bytearray(width_bytes)
    for y in range(height):
        ft = raw[pos]
        line = bytearray(raw[pos + 1:pos + 1 + width_bytes])
        pos += 1 + width_bytes
        if ft == 1:
            for i in range(bpp, width_bytes):
                line[i] = (line[i] + line[i - bpp]) & 255
        elif ft == 2:
            for i in range(width_bytes):
                line[i] = (line[i] + prev[i]) & 255
        elif ft == 3:
            for i in range(width_bytes):
                a = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(width_bytes):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 255
        elif ft != 0:
            raise ValueError("png.read: bad filter type %d: the PNG file is damaged" % ft)
        out[y * width_bytes:(y + 1) * width_bytes] = line
        prev = line
    return out


def read(path):
    """-> (width, height, pixels, palette, text); a file that is cut off or damaged is a ValueError that names it."""
    try:
        return _read(path)
    except (struct.error, zlib.error, IndexError, TypeError):
        raise ValueError("%s: the PNG file is cut off or damaged" % path) from None


def _read(path):
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != SIG:
        raise ValueError("%s: not a PNG file" % path)
    pos = 8
    ihdr = None
    palette = []
    idat = []
    text = {}
    while pos < len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if kind == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = [tuple(body[i:i + 3]) for i in range(0, len(body), 3)]
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"tEXt":
            k, _, v = body.partition(b"\0")
            text[k.decode("latin-1")] = v.decode("latin-1")
        elif kind == b"IEND":
            break
    width, height, depth, ctype, _, _, interlace = ihdr
    if ctype not in (0, 3) or depth not in (1, 2, 4, 8):
        raise ValueError("%s: must be an indexed-colour PNG (colour type %d, depth %d found); "
                         "save as indexed/palette PNG" % (path, ctype, depth))
    if interlace:
        raise ValueError("%s: interlaced PNG is not supported" % path)
    wb = (width * depth + 7) // 8
    raw = zlib.decompress(b"".join(idat))
    if len(raw) < (wb + 1) * height:
        raise ValueError("%s: the PNG file is cut off or damaged" % path)
    raw = _unfilter(raw, wb, height, 1)
    if depth == 8:
        pixels = bytes(raw)
    else:
        pixels = bytearray(width * height)
        mask = (1 << depth) - 1
        per = 8 // depth
        for y in range(height):
            row = raw[y * wb:(y + 1) * wb]
            for x in range(width):
                pixels[y * width + x] = (row[x // per] >> (8 - depth - (x % per) * depth)) & mask
        pixels = bytes(pixels)
    return width, height, pixels, palette, text
