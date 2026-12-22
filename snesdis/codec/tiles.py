"""SNES tile formats <-> pixel arrays <-> PNG sheets.

Formats (bytes per 8x8 tile):

    1     8   one bitplane, one byte per row
    2    16   two interleaved planes (rows of plane 0/1 byte pairs)
    3    24   a 2bpp tile followed by 8 bytes of plane 2 (the form the tileset loader
              C1:F456 expands to 4bpp)
    3i   24   three planes interleaved row by row: plane 0, 1, 2 of row 0, then row 1 ...
              (menu icons and font tiles, expanded by D0:CA10 / D0:CA8B)
    4    32   two 2bpp halves: planes 0/1, then planes 2/3
    8    64   four 2bpp quarters (planes 0/1 ... 6/7)
    n4   32   packed nibbles, 64 pixels, low nibble first (source form of the Mode 7 tiles
              at C6:0000, routine C1:F83C)
    m7   64   one byte per pixel (Mode 7 character data)
    f12  12   one bitplane, 8 pixels wide, 12 rows (dialogue font D2:DC00, reader C0:16A4)

Every format is a bijection between the tile bytes and 64 pixel values, so any byte string
whose length is a multiple of the tile size survives decode -> encode unchanged.

A sheet is `cols` tiles wide; tiles run left to right, top to bottom.  A last row that is
not full is padded with colour 0 and the padding is ignored on the way back (the tile count
comes from the caller).
"""
import os
import sys

from snesdis.codec import png

TILE_BYTES = {"f12": 12, "1": 8, "2": 16, "3": 24, "3i": 24, "4": 32, "8": 64, "n4": 32, "m7": 64}
DEPTH = {"f12": 1, "1": 1, "2": 2, "3": 3, "3i": 3, "4": 4, "8": 8, "n4": 4, "m7": 8}

CELL_H = {"f12": 12}          # rows per cell where it is not 8

# plane -> (offset of row 0, stride) inside a tile, for the planar formats
_PLANES = {
    "1": [(0, 1)],
    "f12": [(0, 1)],
    "2": [(0, 2), (1, 2)],
    "3": [(0, 2), (1, 2), (16, 1)],
    "3i": [(0, 3), (1, 3), (2, 3)],
    "4": [(0, 2), (1, 2), (16, 2), (17, 2)],
    "8": [(0, 2), (1, 2), (16, 2), (17, 2), (32, 2), (33, 2), (48, 2), (49, 2)],
}

# 256-entry spread tables: byte -> 8 pixels' contribution for one plane
_SPREAD = []
for _p in range(8):
    _SPREAD.append([bytes(((v >> (7 - x)) & 1) << _p for x in range(8)) for v in range(256)])


def decode_tile(fmt, data, off):
    """64 pixel values (row by row) of the tile at data[off:]."""
    if fmt == "m7":
        return bytes(data[off:off + 64])
    if fmt == "n4":
        out = bytearray(64)
        for i in range(32):
            b = data[off + i]
            out[2 * i] = b & 15
            out[2 * i + 1] = b >> 4
        return bytes(out)
    ch = CELL_H.get(fmt, 8)
    out = bytearray(8 * ch)
    for p, (base, stride) in enumerate(_PLANES[fmt]):
        spread = _SPREAD[p]
        for y in range(ch):
            row = spread[data[off + base + y * stride]]
            o = y * 8
            for x in range(8):
                out[o + x] |= row[x]
    return bytes(out)


def encode_tile(fmt, pix):
    """Tile bytes for 64 pixel values."""
    if fmt == "m7":
        return bytes(pix)
    if fmt == "n4":
        return bytes((pix[2 * i] & 15) | ((pix[2 * i + 1] & 15) << 4) for i in range(32))
    out = bytearray(TILE_BYTES[fmt])
    for p, (base, stride) in enumerate(_PLANES[fmt]):
        for y in range(CELL_H.get(fmt, 8)):
            v = 0
            o = y * 8
            for x in range(8):
                v = (v << 1) | ((pix[o + x] >> p) & 1)
            out[base + y * stride] = v
    return bytes(out)


def parse_block(value):
    """The `block=` option: "n" = n x n tiles, "WxH" = W tiles wide and H high (an 8x16
    character drawn as a top and a bottom tile: 1x2)."""
    if isinstance(value, tuple):
        return value
    text = str(value).lower()
    if "x" in text:
        w, h = text.split("x", 1)
        return max(1, int(w)), max(1, int(h))
    n = max(1, int(text))
    return n, n


def _cell(t, cols, block):
    """Sheet position (column, row) of tile t.  With a block of W x H the tiles come in
    groups of W*H, each drawn row by row as a W x H rectangle (a 16x16 icon is four
    tiles: block=2)."""
    bw, bh = parse_block(block)
    if bw * bh == 1:
        return t % cols, t // cols
    b, k = divmod(t, bw * bh)
    bcols = max(1, cols // bw)
    return (b % bcols) * bw + k % bw, (b // bcols) * bh + k // bw


def to_sheet(fmt, data, cols=16, block=1):
    """(width, height, pixels) for a whole number of tiles."""
    tb = TILE_BYTES[fmt]
    if len(data) % tb:
        raise ValueError("%d bytes is not a whole number of %s tiles" % (len(data), fmt))
    n = len(data) // tb
    cols = max(1, min(cols, n)) if n else 1
    bw, bh = parse_block(block)
    if bw * bh > 1:
        cols = max(bw, cols - cols % bw)
        rows = max(1, -(-n // (bw * bh * (cols // bw)))) * bh
    else:
        rows = max(1, (n + cols - 1) // cols)
    ch = CELL_H.get(fmt, 8)
    w, h = cols * 8, rows * ch
    img = bytearray(w * h)
    for t in range(n):
        pix = decode_tile(fmt, data, t * tb)
        cx, cy = _cell(t, cols, block)
        x0, y0 = cx * 8, cy * ch
        for y in range(ch):
            o = (y0 + y) * w + x0
            img[o:o + 8] = pix[y * 8:y * 8 + 8]
    return w, h, bytes(img)


def from_sheet(fmt, width, height, pixels, count, block=1):
    """Tile bytes of the first `count` tiles of a sheet."""
    ch = CELL_H.get(fmt, 8)
    if width % 8 or height % ch:
        raise ValueError("sheet size %dx%d is not a whole number of 8x%d cells" % (width, height, ch))
    cols = width // 8
    if count > cols * (height // ch):
        raise ValueError("sheet holds %d tiles, %d needed" % (cols * (height // ch), count))
    limit = 1 << DEPTH[fmt]
    out = bytearray()
    for t in range(count):
        cx, cy = _cell(t, cols, block)
        x0, y0 = cx * 8, cy * ch
        if y0 + ch > height:
            raise ValueError("sheet holds fewer than %d tiles" % count)
        pix = bytearray(8 * ch)
        for y in range(ch):
            o = (y0 + y) * width + x0
            pix[y * 8:y * 8 + 8] = pixels[o:o + 8]
        if max(pix) >= limit:
            raise ValueError("tile %d uses colour %d, the format has %d colours" % (t, max(pix), limit))
        out += encode_tile(fmt, pix)
    return bytes(out)


def grey_palette(fmt):
    n = 1 << DEPTH[fmt]
    return [(i * 255 // (n - 1),) * 3 for i in range(n)]


def write_png(path, fmt, data, cols=16, palette=None, block=1):
    w, h, pix = to_sheet(fmt, data, cols, block)
    pal = list(palette) if palette else grey_palette(fmt)
    n = 1 << DEPTH[fmt]
    if len(pal) < n:
        pal = pal + [(0, 0, 0)] * (n - len(pal))
    png.write(path, w, h, pix, pal[:256])


def read_png(path, fmt, count, block=1):
    w, h, pix, _, _ = png.read(path)
    return from_sheet(fmt, w, h, pix, count, block)
