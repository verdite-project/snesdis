"""ram.py -- the RAM of the machine as one image of bytes, the way every tool saves and compares it (Mesen.ram()).

    offset in the image      what                              address
    00000-1FFFF              work RAM                          7E:0000-7F:FFFF
    20000-207FF              I-RAM of an SA-1 cartridge        00:3000-37FF
    20800-...                its BW-RAM (save RAM)             40:0000-...

Without an SA-1 the image is the work RAM alone. A place is written as people know it: work RAM by its offset (`0100`,
`1F000`) as ever, the rest by its address in six digits (`003000`, `400000`). With an SA-1, work RAM may be written with six
digits too (`7E0100`); without one a longer number is cut to its offset.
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
