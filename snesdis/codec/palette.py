"""SNES colour words (15-bit BGR, little-endian) <-> text.

Text form: one colour per token, `RR,GG,BB` with each component 0..31 in decimal, `cols`
colours per line.  A colour word with bit 15 set (unused by the PPU) is written with a
trailing `!` so that every 16-bit value survives.  `#` starts a comment; the address
comments written by to_text are ignored on the way back.
"""


def to_text(data, cols=16, first=0):
    if len(data) % 2:
        raise ValueError("palette: odd length %d" % len(data))
    words = [data[i] | data[i + 1] << 8 for i in range(0, len(data), 2)]
    lines = ["# %d colours, R,G,B 0..31 each; '!' = bit 15 set" % len(words)]
    row = []
    for i, w in enumerate(words):
        row.append("%2d,%2d,%2d%s" % (w & 31, (w >> 5) & 31, (w >> 10) & 31, "!" if w & 0x8000 else ""))
        if len(row) == cols or i == len(words) - 1:
            lines.append("  ".join(row) + "   # %d" % (first + i - len(row) + 1))
            row = []
    return "\n".join(lines) + "\n"


def from_text(text):
    out = bytearray()
    for raw in text.splitlines():
        line = raw.split("#")[0]
        for tok in line.replace(", ", ",").split():
            flag = tok.endswith("!")
            parts = tok.rstrip("!").split(",")
            if len(parts) != 3:
                raise ValueError("palette: bad colour %r" % tok)
            r, g, b = (int(p) for p in parts)
            if not (0 <= r < 32 and 0 <= g < 32 and 0 <= b < 32):
                raise ValueError("palette: component out of range in %r" % tok)
            w = r | g << 5 | b << 10 | (0x8000 if flag else 0)
            out += bytes((w & 255, w >> 8))
    return bytes(out)


def rgb888(data):
    """List of (r, g, b) 0..255 for PNG palettes."""
    out = []
    for i in range(0, len(data) - 1, 2):
        w = data[i] | data[i + 1] << 8
        out.append(tuple(((w >> s) & 31) * 255 // 31 for s in (0, 5, 10)))
    return out
