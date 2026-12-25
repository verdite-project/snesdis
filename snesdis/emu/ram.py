"""ram.py -- the RAM of the machine as one image of bytes, the way every tool saves and compares it (Mesen.ram()).

    offset in the image      what                              address
    00000-1FFFF              work RAM                          7E:0000-7F:FFFF
    20000-207FF              I-RAM of an SA-1 cartridge        00:3000-37FF
    20800-...                its BW-RAM (save RAM)             40:0000-...

Without an SA-1 the image is the work RAM alone. A place is written as people know it: work RAM by its offset (`0100`,
`1F000`) as ever, the rest by its address in six digits (`003000`, `400000`). With an SA-1, work RAM may be written with six
digits too (`7E0100`); without one a longer number is cut to its offset.

What a plug-in of a game gets as `w` is this image. get(w, address, bytes) reads a number from it, whatever RAM the address
is in, and put(m, address, bytes) writes to the emulator. On an SA-1 cartridge `w.iram` and `w.bwram` are the two other parts.
"""
from snesdis.mapping import IRAM, IRAM_SIZE, M

WRAM = 0x20000


def size():
    return WRAM + IRAM_SIZE + M.sram_size if M.mode == "sa1" else WRAM


def index(a24, sa1=False):
    """Offset in the image of the byte that the main processor (sa1: the SA-1) sees at a24, or None."""
    bank, a = a24 >> 16, a24 & 0xFFFF
    if not sa1:
        if bank in (0x7E, 0x7F):
            return a24 & 0x1FFFF
        if not bank & 0x40 and a < 0x2000:
            return a
    if M.mode != "sa1":
        return None
    o = M.iram_off(a24, sa1)
    if o is not None:
        return WRAM + o
    o = M.sram_off(a24)
    return None if o is None else WRAM + IRAM_SIZE + o


class Ram(bytes):
    """The image with an SA-1: an index is an offset as above, iram and bwram are the two parts behind the work RAM."""

    @property
    def iram(self):
        return self[WRAM:WRAM + IRAM_SIZE]

    @property
    def bwram(self):
        return self[WRAM + IRAM_SIZE:]


def get(w, a24, n=1, sa1=False):
    """The number of n bytes that the main processor (sa1: the SA-1) sees at a24, from the image w. ValueError when that is no RAM."""
    i = index(a24, sa1)
    if i is None:
        raise ValueError("no RAM at %06X" % a24)
    return int.from_bytes(w[i:i + n], "little")


def put(m, a24, data):
    """Write bytes into the RAM of the emulator m (mesen.Mesen), at the address that the main processor has for it."""
    for i, v in enumerate(data):
        m.write(a24 + i, v)


def address(i):
    """The address of an offset in the image."""
    if i < WRAM:
        return 0x7E0000 + i
    return IRAM + i - WRAM if i < WRAM + IRAM_SIZE else M.sram_addr(i - WRAM - IRAM_SIZE)


def show(i):
    return "%05X" % i if i < WRAM else "%06X" % address(i)


def parse(text):
    """The offset in the image of a place as show() and people write it; ValueError when it is none."""
    text = text.replace(":", "")
    if M.mode == "sa1" and len(text) >= 6:
        i = index(int(text, 16))
        if i is None:
            raise ValueError("%s is no RAM (7E0000-7FFFFF, 003000-0037FF, 400000-...)" % text)
        return i
    return int(text, 16) & WRAM - 1
