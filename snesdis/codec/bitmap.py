"""Packed 1bpp bitmaps <-> PNG sheets (kind `bits` of ranges.txt).

The bytes are one bit stream, most significant bit first; every `width` bits make one pixel
row (width=12: two rows in three bytes).  This is the form of the 12x12 glyph blocks at
D2:DFE4 and D2:FDFE (see docs/formats/graphics.md).  The sheet shows the rows top to bottom
in strips of `rows` rows, the strips side by side with a 2-pixel gap, so a tall stream fits
on screen.  A last row that the byte count leaves short is padded with colour 0 on the way
out and must stay 0 on the way back; gaps and padding are ignored.  The byte count comes
from the range, so the round trip is exact.
"""
import os
import sys

from snesdis.codec import png

GAP = 2


def _geometry(nbytes, width, rows):
    nrows = -(-nbytes * 8 // width)
    strips = max(1, -(-nrows // rows))
    return nrows, strips, strips * (width + GAP) - GAP, min(rows, nrows)


def to_png(path, data, width, rows=120):
    nrows, strips, w, h = _geometry(len(data), width, rows)
    bits = "".join(format(b, "08b") for b in data)
    img = bytearray(w * h)
    for i in range(len(bits)):
        r, x = divmod(i, width)
        s, y = divmod(r, rows)
        if bits[i] == "1":
            img[y * w + s * (width + GAP) + x] = 1
    png.write(path, w, h, bytes(img), [(0, 0, 0), (255, 255, 255)])


def from_png(path, nbytes, width, rows=120):
    nrows, strips, w0, h0 = _geometry(nbytes, width, rows)
    w, h, pix, _, _ = png.read(path)
    if (w, h) != (w0, h0):
        raise ValueError("%s: sheet is %dx%d, expected %dx%d" % (path, w, h, w0, h0))
    nbits = nbytes * 8
    out = bytearray(nbytes)
    for r in range(nrows):
        s, y = divmod(r, rows)
        for x in range(width):
            i = r * width + x
            v = pix[y * w + s * (width + GAP) + x]
            if v > 1:
                raise ValueError("%s: colour %d at row %d (only 0 and 1 are allowed)" % (path, v, r))
            if i >= nbits:
                if v:
                    raise ValueError("%s: pixel set past the end of the data (row %d)" % (path, r))
                continue
            if v:
                out[i >> 3] |= 0x80 >> (i & 7)
    return bytes(out)
