"""mkpatch.py -- make a test ROM by poking bytes into a copy of the base ROM.

    python tools/emu/mkpatch.py baserom.sfc build/emu/roms/poke1.sfc C1BEFC=0E [ADDR=HEX ...]

ADDR is a 24-bit CPU address or a file offset; the value is one or more hex bytes.
The header checksum is left alone (the game does not verify it). Output goes under build/
(gitignored); test ROMs are never committed.
"""
import os

from snesdis import cli
from snesdis.emu.env import M


def main(argv=None):
    ap = cli.parser(__doc__)
    ap.add_argument("src", metavar="ROM")
    ap.add_argument("dst", metavar="OUT")
    ap.add_argument("pokes", nargs="+", metavar="ADDR=HEX")
    args = ap.parse_args(argv)
    src, dst = args.src, args.dst
    rom = bytearray(open(src, "rb").read())
    for spec in args.pokes:
        a, v = spec.split("=")
        a = int(a, 16)
        off = a if a < len(rom) else M.rom_off(a)
        if off is None:
            raise SystemExit("%s is not a ROM address" % spec)
        data = bytes.fromhex(v)
        print("%06X: %s -> %s" % (off, rom[off:off + len(data)].hex().upper(), data.hex().upper()))
        rom[off:off + len(data)] = data
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    with open(dst, "wb") as f:
        f.write(rom)
    return 0
