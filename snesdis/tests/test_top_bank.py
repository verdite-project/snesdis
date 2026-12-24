"""A cartridge that fills the address space: its last bank is $FF, and the end of that bank is 100:0000."""
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from snesdis.c816 import parse_addr, parse_range
from snesdis.source import gen
from snesdis.source.gen import Generator, long_form
from snesdis.tests import toyrom


class Ranges(unittest.TestCase):
    def test_end(self):
        for text in ("FF:0000-100:0000", "FF0000-1000000", "$FF0000-$1000000", "FF:0000-0000", "FF:0000+$10000"):
            self.assertEqual(parse_range(text), (0xFF0000, 0x1000000), text)

    def test_only_as_an_end(self):
        for text in ("100:0000", "1000000"):
            self.assertRaises(ValueError, parse_addr, text)
        for text in ("100:0000-100:0010", "FF:0000-100:0001", "FF:0000-101:0000"):
            self.assertRaises(ValueError, parse_range, text)


def made_up_rom():
    """4 MB HiROM: Reset jumps to the last bank, whose code and data end with the ROM."""
    rom = bytearray(b"\xFF" * 0x400000)
    rom[0x8000:0x8006] = bytes.fromhex("78 5C 00 FE FF EA")              # sei : jml $FFFE00
    rom[0x3FFE00:0x3FFE08] = bytes.fromhex("AF F0 FF FF 5C 00 FE FF")    # lda $FFFFF0 : jml $FFFE00
    rom[0x3FFFF0:0x400000] = bytes(range(1, 17))
    return with_header(rom, 0x8000)


def with_header(rom, reset):
    rom[0xFFC0:0xFFE0] = b"TOP BANK TEST        " + bytes.fromhex("31 00 0C 00 01 00 00 FF FF 00 00")
    rom[0xFFE0:0x10000] = bytes(32)
    rom[0xFFFC:0xFFFE] = reset.to_bytes(2, "little")
    total = sum(rom) & 0xFFFF
    rom[0xFFDC:0xFFE0] = (total ^ 0xFFFF).to_bytes(2, "little") + total.to_bytes(2, "little")
    return bytes(rom)


def two_views():
    """Reset runs in $00 and goes to $C0:0200, which calls the upper half as $C0 and reads a record through X."""
    rom = bytearray(b"\xFF" * 0x400000)
    rom[0x8000:0x8005] = bytes.fromhex("78 5C 00 02 C0")                   # sei : jml $C00200
    rom[0x200:0x21D] = bytes.fromhex("18 FB E2 20 C2 10 A9 C0 48 AB"       # clc : xce : ... : lda #$C0 : pha : plb
                                     "22 00 81 C0 A2 00 03"                # jsl $C08100 : ldx #$0300
                                     "BD 04 00 BD 20 00 BD 30 00"          # lda $0004,x : lda $0020,x : lda $0030,x
                                     "4C 1A 02")                           # jmp *
    rom[0x300:0x340] = bytes(range(1, 65))
    rom[0x8100:0x8102] = bytes.fromhex("EA 6B")
    return with_header(rom, 0x8000)


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class TwoViews(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(toyrom.remove, self.folder)
        self.game = os.path.join(self.folder, "game")
        with open(os.path.join(self.folder, "two.sfc"), "wb") as f:
            f.write(two_views())
        self.run_("MATCH: ", *toyrom.new_command(self.folder, "two.sfc", self.game, "two"), cwd=self.folder)

    def run_(self, want, *args, cwd=None, code=0):
        r = subprocess.run([sys.executable, *args], cwd=cwd or self.game, env=toyrom.outside(), capture_output=True, text=True)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        self.assertIn(want, r.stdout)
        return r.stdout

    def modules(self, change):
        path = os.path.join(self.game, "db", "modules.txt")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(change(text))

    def test_call_through_the_other_view_and_record(self):
        self.modules(lambda t: t.replace("  run=C0", "").replace("run=00\n", "run=80\n"))
        self.run_("", "tools/dis/trace.py")
        self.run_("", "tools/dis/reloc.py")
        self.run_("MATCH: ", "tools/build.py", "--build-dir", "build/x")
        text = ""
        for folder, _dirs, names in os.walk(os.path.join(self.game, "build", "x", "src")):
            for n in names:
                with open(os.path.join(folder, n), encoding="utf-8") as f:
                    text += f.read()
        self.assertRegex(text, r"jsl \$[0-9A-F]+ \| \w+")
        self.assertRegex(text, r"lda a:\$0020,x")            # the record, not what is at $C0:0020
        self.assertRegex(text, r"lda a:\$0030,x")
        self.run_("SHIFTED BUILD OK", "tools/build.py", "--build-dir", "build/rot", "--shift", "rotate")

    def test_jump_to_the_lower_half_needs_the_right_bank(self):
        """The code at C0:8100 runs in $C0 and jumps to the lower half; a file with run=80 would lose that jump."""
        rom = bytearray(two_views())
        rom[0x8100:0x8103] = bytes.fromhex("4C 80 22")         # jmp $2280
        rom[0x2280] = 0x6B
        rom = with_header(rom, 0x8000)
        for name in (os.path.join(self.folder, "two.sfc"), os.path.join(self.game, "baserom.sfc")):
            with open(name, "wb") as f:
                f.write(rom)
        path = os.path.join(self.game, "game.toml")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(re.sub(r'sha1 = "\w+"', 'sha1 = "%s"' % hashlib.sha1(rom).hexdigest(), text))
        self.modules(lambda t: re.sub(r"(C0:8000-\S+ .*?)( +run=\w+)?\n", r"\1  run=80\n", t))
        self.run_("run in bank(s) C0", "tools/dis/trace.py")
        self.run_("goes to no ROM in bank $80", "tools/build.py", "--build-dir", "build/rot", "--shift", "rotate", code=1)
        self.modules(lambda t: re.sub(r"C0:8000-(\S+)  (\w+)  (\S+)  run=80\n",
                                      r"C0:8000-C0:8100  \2  \3  run=00\nC0:8100-\1  \2  system/rest.s\n", t))
        self.run_("", "tools/dis/trace.py")
        self.run_("SHIFTED BUILD OK", "tools/build.py", "--build-dir", "build/rot", "--shift", "rotate")

    def test_reset_must_stay_in_the_upper_half(self):
        self.run_("", "tools/dis/trace.py")
        self.modules(lambda t: "\n".join(" ".join(w for w in l.split() if not w.startswith("run=")) if l.startswith("C0:8000") else l
                                         for l in t.split("\n")))
        self.run_("upper half", "tools/build.py", "--build-dir", "build/rot", "--shift", "rotate", code=1)


class FileEdge(unittest.TestCase):
    def test_edge_inside_an_instruction(self):
        """jsr whose operand is in the next file: an error that names both places, and an end."""
        g = Generator.__new__(Generator)
        said = []
        g.p = SimpleNamespace(kind=bytes((1, 2, 2)), labels={}, problem=lambda *a: said.append(a), scope_of=lambda o: 0, frame_defs={})
        g.stop, g._frame_defs_done = {}, set()
        self.assertEqual(g.emit_region(SimpleNamespace(off=1, offend=3)), [])
        self.assertEqual([a[0] for a in said], ["error"])
        self.assertIn("cuts the instruction", said[0][1])


class Align(unittest.TestCase):
    def test_label_inside_untyped_data(self):
        g = Generator.__new__(Generator)
        g._align_starts = {8, 40, 64}
        self.assertEqual(g._cut_at_aligns([(0, 32, False), (32, 64, True), (64, 70, False)]),
                         [(0, 8, False), (8, 32, False), (32, 40, True), (40, 64, True), (64, 70, False)])


class FreeSpace(unittest.TestCase):
    def test_a_unit_keeps_its_end(self):
        img = bytes(range(1, 33)) + b"\xFF" * 96
        p = SimpleNamespace(img=img, n=len(img), kind=bytes(len(img)), labels={}, service_calls={})
        g = Generator.__new__(Generator)
        g.p, g.shift, g.fill_seen, g.end_runs, g._special, g._special_offs = p, {}, {}, {}, {}, []
        g.db = SimpleNamespace(units=[], fillers=[])
        reg = SimpleNamespace(off=0, offend=len(img))
        self.assertEqual(Generator._trailing_free(g, reg), 32)
        with mock.patch.object(gen, "to_off", lambda a: a - 0xC00000):               # whatever the mapping of the game
            for end, want in ((64, 64), (128, 128), (16, 32)):
                g.db.units = [(0xC00008, 0xC00000 + end, "", 1)]
                self.assertEqual(Generator._trailing_free(g, reg), want)


class MirrorForms(unittest.TestCase):
    def test_long_form(self):
        self.assertEqual(long_form("a", 0x808290, 0xC08290), "$C00000 | a")
        self.assertEqual(long_form("a", 0x008290, 0xC08290), "$C00000 | a")
        self.assertIsNone(long_form("a", 0x808290, 0xC08291))


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class FourMegabytes(unittest.TestCase):
    def test_build_and_move(self):
        folder = tempfile.mkdtemp()
        try:
            game = os.path.join(folder, "game")
            with open(os.path.join(folder, "top.sfc"), "wb") as f:
                f.write(made_up_rom())
            for args, want in ((toyrom.new_command(folder, "top.sfc", game, "top"), "MATCH: "),
                               (("tools/dis/trace.py", "--set-run"), "code bytes in ROM: 13 "), (("tools/dis/reloc.py",), ""),
                               (("tools/lint.py",), "lint: 0 error(s)"), (("tools/build.py", "--build-dir", "build/x"), "MATCH: "),
                               (("tools/build.py", "--build-dir", "build/rot", "--shift", "rotate"), "SHIFTED BUILD OK"),
                               (("tools/build.py", "--build-dir", "build/pad", "--shift", "pad=16,data=16"), "SHIFTED BUILD OK")):
                r = subprocess.run([sys.executable, *args], cwd=game if args[0].startswith("tools/") else folder, env=toyrom.outside(), capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(want, r.stdout)
        finally:
            toyrom.remove(folder)


def ex_hirom():
    """5 MB ExHiROM: the vectors are in $40, which $00 shows. $C0:0200 reads and calls through every view of both parts: $C2 and $C5 as
    themselves and as $82 and $85, $42 and $45 as themselves and as $02 and $05, and the bytes on both sides of the edge $FF/$40."""
    rom = bytearray(b"\xFF" * 0x500000)
    pointer = lambda a24: bytes([0xA2, a24 & 0xFF, a24 >> 8 & 0xFF, 0x86, 0x20, 0xA9, a24 >> 16, 0x85, 0x22, 0xA7, 0x20])   # [$20]
    main = bytes.fromhex("18 FB C2 30 A9 00 00 5B E2 20 A9 00 48 AB")
    main += b"".join(bytes([op]) + a.to_bytes(3, "little") for op, a in (
        (0x22, 0x450000), (0xAF, 0x4F0010), (0xAF, 0xFFFFF8), (0xAF, 0x400004), (0xAF, 0x02C000), (0xAF, 0x82C000), (0x22, 0x859000), (0x22, 0x059000)))
    main += b"".join(map(pointer, (0x4F0020, 0x82C010, 0x02C010, 0x400000))) + b"\x80\xFE"
    for at, data in ((0x408000, bytes.fromhex("78 5C 00 02 C0")), (0x200, main), (0x300, b"".join(a.to_bytes(3, "little") for a in EDGE)),
                     (0x450000, bytes.fromhex("4B AB AD 40 00 A9 00 48 AB 6B")), (0x450040, b"\x33"), (0x59000, b"\xEA\x6B"), (0x459000, b"\xEA\xEA\x6B"),
                     (0x4F0000, bytes(range(1, 65))), (0x3FFFF0, bytes(range(1, 33))), (0x42C000, bytes(range(65, 129))), (0x2C000, bytes(range(129, 193)))):
        rom[at:at + len(data)] = data
    rom[0x40FFC0:0x40FFE0] = b"EXHIROM TEST         " + bytes.fromhex("35 00 0D 00 01 00 00 FF FF 00 00")
    rom[0x40FFE0:0x410000] = bytes(28) + b"\x00\x80\x00\x00"
    return bytes(rom)


EDGE = (0xFFFFF8, 0x400000, 0x4F0020, 0x400004)


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class ExHiROM(unittest.TestCase):
    """Two parts of ROM that no bank number of the other part shows."""
    def test_build_and_move(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(toyrom.remove, folder)
        game = os.path.join(folder, "game")
        with open(os.path.join(folder, "ex.sfc"), "wb") as f:
            f.write(ex_hirom())

        def run(want, *args):
            r = subprocess.run([sys.executable, *args], cwd=game if args[0].startswith("tools/") else folder, env=toyrom.outside(), capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn(want, r.stdout)
            return r.stdout

        run("MATCH: ", *toyrom.new_command(folder, "ex.sfc", game, "ex"))
        with open(os.path.join(game, "db", "seeds.txt"), "a", encoding="utf-8", newline="\n") as f:
            f.write("ptrfield C0:0300 ptr24 stride=3 count=4\n")
        run("code bytes in ROM: 1", "tools/dis/trace.py")
        run("", "tools/dis/reloc.py")
        with open(os.path.join(game, "db", "modules", "unsorted", "operands.auto.txt"), encoding="utf-8") as f:
            self.assertRegex(f.read(), r"(?m)^\S+ \^\(data_C2C010\) & \$3F \| \$80 ")     # a file without run=, read as $82
        path = os.path.join(game, "db", "modules.txt")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        for bank, view in ((0xC2, 0x82), (0xC5, 0x85), (0x42, 0x02), (0x45, 0x05)):       # what these views show stays in the upper half
            text, n = re.subn(r"(?m)^%02X:0000-(\S+) +(\w+) +(\S+)\.s$" % bank,
                              r"%02X:0000-%02X:8000 \2 \3_lo.s\n%02X:8000-\1 \2 \3_hi.s run=%02X" % (bank, bank, bank, view), text)
            self.assertEqual(n, 1)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        run("", "tools/dis/trace.py")
        run("", "tools/dis/reloc.py")
        run("lint: 0 error(s), 0 warning(s)", "tools/lint.py")
        run("MATCH: ", "tools/build.py", "--build-dir", "build/x")
        rom = ex_hirom()
        for i, shift in enumerate(("rotate", "pad=16,data=16", "shuffle=3")):
            run("SHIFTED BUILD OK", "tools/build.py", "--build-dir", "build/m%d" % i, "--shift", shift)
            with open(os.path.join(game, "build", "m%d" % i, "ex.sfc"), "rb") as f:
                self.follow(rom, f.read(), shift)

    def follow(self, rom, moved, shift):
        """The pointers of the moved ROM lead to the bytes those of the original lead to."""
        off = lambda a: (a & 0x3FFFFF) + (0 if a & 0x800000 else 0x400000)
        entry = int.from_bytes(moved[0x40FFFC:0x40FFFE], "little") + 0x400000
        main = off(int.from_bytes(moved[entry + 2:entry + 5], "little"))
        for at in range(14, 14 + 8 * 4, 4):                 # jsl and lda with a long address
            a, b = (off(int.from_bytes(r[o + at + 1:o + at + 4], "little")) for r, o in ((rom, 0x200), (moved, main)))
            self.assertEqual(rom[a:a + 2], moved[b:b + 2], "%s: operand %d" % (shift, at))
        for at in range(14 + 8 * 4, 14 + 8 * 4 + 4 * 11, 11):   # an address in two halves
            a, b = (off(r[o + at + 6] << 16 | r[o + at + 2] << 8 | r[o + at + 1]) for r, o in ((rom, 0x200), (moved, main)))
            self.assertEqual(rom[a:a + 8], moved[b:b + 8], "%s: pointer %d" % (shift, at))


if __name__ == "__main__":
    unittest.main()
