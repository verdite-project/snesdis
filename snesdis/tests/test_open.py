"""What a build says when its database has errors, filler that may be the end of a table, moves by multiples of 256, data
over a bank edge, the list of open jumps, and two comparisons at once. Made-up LoROM games; no game's ROM is needed."""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from snesdis.tests import toyrom
from snesdis.tests.test_dispatch import MODULES as CALLS_MODULES, SOURCE as CALLS_SOURCE, low

SEEDS = ["seed 00:8000 m8 x8 t1 entry", "hook $0125 m8 x16"]
CONTEXT = "%s-%s DB=$80\n"

# bank 81: 60 routines of 16 bytes, so that places a multiple of 256 apart exist, and a table that ends in zeros;
# bank 82: a table over the edge to bank 83
TABLES = toyrom.SOURCE.replace("        jmp [$0125]\njumps:", "        jsl f:farthest\n        jmp [$0125]\njumps:").replace('''handler: sep''', '''        .repeat 60, I
        .ident(.sprintf("r%d", I)): lda f:zeros,x
        .repeat 11
        inc a
        .endrepeat
        rts
        .endrepeat
farthest: php
        rep #$30
.a16
.i16
        .repeat 60, I
        jsr .ident(.sprintf("r%d", I))
        .endrepeat
        lda f:over
        plp
        rtl
zeros:  .res 40, 0                                  ; read, and named, and followed by code
handler: sep''').replace('''blob:   .byte "MADE UP DATA", 0, 1, 2, 3, 4, 5, 6, 7''', '''blob:   .byte "MADE UP DATA", 0, 1, 2, 3, 4, 5, 6, 7
        .res $7F00-(*-longs), $EA
over:   .repeat 128, I
        .byte I, $A5
        .endrepeat
.segment "B3"
        .repeat 128, I
        .byte I, $5A
        .endrepeat''').replace('''.segment "B2"''', '''        .byte 1, 2, 3, 4
tail:   .repeat 64, I
        .byte I, $77
        .endrepeat
        .segment "B2"''')


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Builds(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.game = toyrom.Game(SEEDS, source=TABLES)
        cls.seeds(cls)
        cls.trace = cls.game.run("trace")
        cls.reloc = cls.game.run("reloc")

    @classmethod
    def tearDownClass(cls):
        cls.game.close()

    def seeds(self, *more):
        self.game.write("db/seeds.txt", "\n".join(SEEDS + list(more)) + "\n")

    def build(self, *args):
        self.addCleanup(self.seeds)
        folder = os.path.join(self.game.root, "build", self.id().split(".")[-1])
        code, out = self.game.run("build", "--build-dir", folder, *args)
        path = os.path.join(folder, "toy.sfc")
        rom = b""
        if os.path.isfile(path):
            with open(path, "rb") as f:
                rom = f.read()
        return code, out, rom, folder

    def pieces(self, folder):
        with open(os.path.join(folder, "shift-map.tsv"), encoding="utf-8") as f:
            rows = [ln.split() for ln in f if not ln.startswith("#")]
        return [(int(a.replace(":", ""), 16), int(b.replace(":", ""), 16), int(n, 16)) for a, b, n in rows]

    def test_the_game_is_sound(self):
        for code, out in (self.trace, self.reloc):
            self.assertEqual(code, 0, out)
        code, out, rom, _f = self.build()
        self.assertEqual(code, 0, out)
        self.assertEqual(rom, self.game.rom)
        self.assertTrue(out.rstrip().splitlines()[-1].startswith("MATCH"), out)

    def test_database_errors_fail_the_build(self):
        for args, says in (((), "The bytes match the original's"), (("-q",), "The bytes match the original's"),
                           (("--shift", "rotate"), "The check of the moved ROM passed for the rest")):
            with self.subTest(args):
                self.seeds("unitt 81:8000-81:8010", "align 81:8000 3 3")
                code, out, _rom, _f = self.build(*args)
                last = out.rstrip().splitlines()[-1]
                self.assertEqual(code, 1, out)
                self.assertIn("BUILD NOT OK: ", last)
                self.assertIn("database error(s)", last)
                self.assertIn(says, last)
                self.assertRegex(out, r"seeds\.txt:3")

    # -- filler
    def test_named_zeros_are_a_table(self):
        n, z = self.game.names, self.game.names["zeros"]
        spec = ("--shift", "pad=16,data=16,areas=BANK_81")
        code, out, rom, _f = self.build(*spec)                       # the bank's $FF end has room: nothing needs the zeros
        self.assertEqual(code, 0, out)
        self.assertIn(bytes(40), rom[0x8000:0x10000])
        self.assertRegex(out, r"WARNING: BANK_81: .* ON THEIR LOOK ALONE")
        self.seeds("filler %s-%s" % (toyrom.at(z), toyrom.at(n["handler"])))
        code, out, _rom, _f = self.build(*spec)
        self.assertEqual(code, 0, out)

    def test_judged(self):
        """The same run of filler: behind code, behind data, with a name, with evidence, with a `filler` line."""
        from snesdis.source import gen
        img = b"\x60" + bytes(40) + b"\x01" + b"\xFF" * 40 + b"\x02" + bytes(40)
        prog = mock.Mock(labels={}, service_calls={}, kind=bytearray(len(img)), img=img, n=len(img))
        prog.kind[0] = 1
        g = gen.Generator.__new__(gen.Generator)
        g.p, g.shift, g.fill_seen, g._special, g._special_offs = prog, {}, {}, {}, []
        g.db = mock.Mock(units=[])
        with mock.patch.object(gen.Generator, "_filler_ranges", lambda self: self.declared), \
                mock.patch.object(gen, "to_off", lambda a: a - 0xC00000):        # whatever the mapping of the game
            g.declared = []
            self.assertEqual(g._judge(1, 41, 1), "behind")
            self.assertEqual(g._judge(42, 82, 42), "guess")
            self.assertEqual(g._judge(83, 123, 83), "zeros")
            g.db.units = [(0xC00000, 0xC00000 + 83, "", 1)]
            self.assertEqual(g._judge(83, 123, 83), "behind")
            prog.labels = {42: 1, 1: 1}
            self.assertEqual(g._judge(42, 82, 42), "label")
            self.assertEqual(g._judge(1, 41, 1), "label")
            g.fill_seen = {(42, 82): True, (83, 123): False}
            self.assertEqual(g._judge(42, 82, 42), "unread")
            self.assertEqual(g._judge(83, 123, 83), "read")
            g.shift = {"cdl_bytes": bytes(83) + b"\1" + bytes(39)}
            self.assertEqual(g._judge(83, 123, 83), "read")
            g.declared = [(80, 123)]
            self.assertEqual(g._judge(83, 123, 83), "filler")
        self.assertFalse(set(gen.FREE) & set(gen.KEPT))

    def test_zeros_at_the_end_are_no_room(self):
        """A bank whose last data ends in zeros: not taken for free space, and the build names the place."""
        rom = bytearray(self.game.rom)
        rom[0x10000 - 0x4000:0x10000] = bytes((i * i >> 5) & 0x7F | 1 for i in range(0x3FE0)) + bytes(32)
        self.other(rom)
        code, out, moved, _f = self.build("--shift", "pad=16,data=16,areas=BANK_81")
        self.assertRegex(out, r"note: BANK_81: the 32 bytes of \$00 at 81:FFE0-82:0000 are NOT taken as room")
        self.assertIn("`filler 81:FFE0-82:0000`", out)
        self.assertEqual((code, moved), (1, b""))                       # nothing moved, so no ROM to compare
        with open(os.path.join(_f, "toy.unchecked.sfc"), "rb") as f:
            self.assertEqual(f.read()[0xFFE0:0x10000], bytes(32))
        self.seeds("filler 81:FFE0-82:0000")
        code, out, moved, _f = self.build("--shift", "pad=16,data=16,areas=BANK_81")
        self.assertEqual(code, 0, out)
        self.assertNotIn("NOT taken", out)
        self.assertNotEqual(moved[0xFFC0:0xFFE0], rom[0xFFC0:0xFFE0])

    def test_named_free_space_of_any_bytes(self):
        """The end of a bank that was never written, or holds what is left of another version: a `filler` line makes it room."""
        rom = bytearray(self.game.rom)
        rom[0xC000:0x10000] = bytes((i * i >> 5) & 0x7F | 1 for i in range(0x4000))
        self.other(rom)
        spec = ("--shift", "pad=16,data=16,areas=BANK_81")
        code, out, _moved, _f = self.build(*spec)
        self.assertEqual(code, 1, out)
        self.assertIn("not shifted for want of room: BANK_81", out)
        self.seeds("filler 81:F000-82:0000")
        code, out, moved, _f = self.build(*spec)
        self.assertEqual(code, 0, out)
        self.assertIn("SHIFTED BUILD OK", out)
        self.assertNotEqual(moved[0x8000:0xF000], rom[0x8000:0xF000])
        code, out, same, _f = self.build()                              # where nothing needs the room the bytes stay
        self.assertEqual((code, same), (0, bytes(rom)), out)
        for spec in ("rotate,areas=BANK_80", "rotate,without=BANK_81"):     # nor in a bank that is left out
            with self.subTest(spec):
                code, out, moved, _f = self.build("--shift", spec)
                self.assertEqual(code, 0, out)
                self.assertEqual(moved[0xF000:0x10000], rom[0xF000:0x10000])
                self.assertNotEqual(moved[:0x8000], rom[:0x8000])

    def other(self, rom):
        """Work on another ROM with the same code for the length of a test."""
        import hashlib
        g = self.game
        old = g.read("game.toml")
        self.addCleanup(g.write, "toy-original.sfc", g.rom)
        self.addCleanup(g.write, "game.toml", old)
        g.write("toy-original.sfc", bytes(rom))
        g.write("game.toml", old.replace(hashlib.sha1(g.rom).hexdigest(), hashlib.sha1(rom).hexdigest()))

    # -- rotate=N
    def test_rotate_by_256(self):
        code, out, rom, folder = self.build("--shift", "rotate=256,areas=BANK_81")
        self.assertEqual(code, 0, out)
        self.assertIn("rotate=256: every byte moved by a multiple of it", out)
        moved = [(a, n) for a, _b, n in self.pieces(folder) if (n - a) & 0xFFFF]
        self.assertTrue(moved)
        self.assertEqual([hex(a) for a, n in moved if (n - a) & 0xFF], [])

    def test_rotate_by_256_without_room(self):
        """A bank that is full: three places to cut with the same low byte."""
        rom = bytearray(self.game.rom)
        end = 0x8000 + (self.game.names["tail"] & 0x7FFF)
        rom[end:0x10000] = (b"\x33\x44" * 0x4000)[:0x10000 - end]
        self.other(rom)
        code, out, _rom, folder = self.build("--shift", "rotate=256,areas=BANK_81")
        self.assertEqual(code, 0, out)
        rows = [r for r in self.pieces(folder) if r[0] >> 16 == 0x81]
        self.assertTrue([r for r in rows if r[0] != r[2]], out)
        self.assertEqual([r for r in rows if (r[0] - r[2]) & 0xFF], [])
        self.assertEqual(sum(b - a for a, b, _n in rows), 0x8000)

    def test_rotate_by_256_behind_a_unit_over_the_edge(self):
        """The end of a unit is a place to cut although no label is there."""
        rom = bytearray(self.game.rom)
        rom[0x18100:0x20000] = (b"\x33\x44\x35" * 0x4000)[:0x7F00]
        self.other(rom)
        self.game.write("db/modules/data/data.txt", "83:9100 +$10 bytes\n83:9110 +$10 bytes\n83:A100 +$10 bytes\n83:A110 +$10 bytes\n")
        self.addCleanup(self.game.write, "db/modules/data/data.txt", "")
        self.seeds("unit %s-83:8100" % toyrom.at(self.game.names["over"]))
        code, out, _rom, folder = self.build("--shift", "rotate=256,areas=BANK_83")
        self.assertEqual(code, 0, out)
        self.assertNotIn("unexplained", out)
        rows = [r for r in self.pieces(folder) if r[0] >> 16 == 0x83]
        self.assertTrue([r for r in rows if r[0] != r[2]], out)
        self.assertEqual([r for r in rows if (r[0] - r[2]) & 0xFF], [])

    def test_rotate_by_n_stands_alone(self):
        for spec in ("rotate=256,pad=16", "rotate=1"):
            self.assertNotEqual(self.build("--shift", spec)[0], 0)

    # -- a block over a bank edge
    def test_block_over_the_edge(self):
        over = toyrom.at(self.game.names["over"])
        self.game.write("db/modules/data/labels.txt", "%s data Over\n" % over)
        blob = self.game.names["blob"]
        self.game.write("db/modules/data/data.txt", "%s-%s bytes\n" % (toyrom.at(blob + 12), toyrom.at(blob + 20)))      # a place to cut
        for name in ("labels.txt", "data.txt"):
            self.addCleanup(self.game.write, "db/modules/data/" + name, "")
        code, out, _rom, _f = self.build("--shift", "rotate,areas=BANK_82")
        self.assertRegex(out, r"WARNING: data that may be one block across a bank edge was parted at 83:8000")
        self.seeds("unit %s-83:8100" % over)
        code, out, rom, _f = self.build("--shift", "rotate")
        self.assertEqual(code, 0, out)
        self.assertNotIn("parted", out)
        where = rom.index(b"\0\xA5\1\xA5")
        self.assertEqual(rom[where:where + 512], self.game.rom[where:where + 512])
        self.assertEqual(where, 0x17F00)

    def test_edge_check_refuses(self):
        """A layout that parts a declared block is an error, however it came about."""
        from snesdis.mapping import Mapping
        from snesdis.source import gen
        m = Mapping("lorom", 0x20000)
        g = gen.Generator.__new__(gen.Generator)
        g.p = mock.Mock(kind=bytearray(0x20000), labels={}, n=0x20000)
        g.out, g._special, g.end_runs = m, {}, {}
        g._edge_units = lambda: [(0x17F00, 0x18100, "x", 1)]
        with mock.patch.object(gen, "M", m), mock.patch.object(gen, "canon", m.canon):
            g.map_offset = lambda o: m.canon(o)
            self.assertEqual(g.edge_check(), ([], []))
            g.map_offset = lambda o: m.canon(o - 16 if o < 0x18000 else o)
            errors, open_ = g.edge_check()
            self.assertEqual(len(errors), 1)
            self.assertIn("83:8000", errors[0])


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class OpenJumps(unittest.TestCase):
    """The lines the list gives are read back by the trace, and close the places they were given for."""

    def setUp(self):
        self.game = g = toyrom.Game(source=CALLS_SOURCE)
        self.addCleanup(g.close)
        g.write("db/modules.txt", CALLS_MODULES)
        self.n = g.names
        self.seeds = ["cop any 0", "seed 00:8000 m8 x8 t1 entry", "seed %s m16 x16 t1" % low(self.n["far"])]
        self.write(self.seeds)

    def write(self, seeds):
        self.game.write("db/seeds.txt", "\n".join(seeds) + "\n")

    def test_guess_is_a_seed(self):
        g, n = self.game, self.n
        code, out = g.run("dispatch")
        self.assertEqual(code, 0, out)
        states = "codetable %s +$8 m16 x16 bank=00 minus1 site=%s" % (toyrom.at(n["states"] | 0x800000), low(n["after"] - 1))
        self.assertIn(states, out)
        self.assertRegex(out, r"hook \$0030 m16 x16 minus1 ")          # lda #three-1 : sta $30 ... lda $30 : pha : rts
        self.assertIn("2 open", out)
        code, lines = g.run("dispatch", "--seeds")
        self.assertEqual(code, 0, lines)
        self.write(self.seeds + lines.splitlines())
        code, out = g.run("dispatch", "--all")
        self.assertEqual(code, 0, out)
        self.assertIn(" 0 open", out)
        self.assertIn("codetable", out)
        g.run("trace")
        text = g.read("db/modules/main/code.txt")
        self.assertIn("jumptable %s" % toyrom.at(n["states"] | 0x800000), text)

    def test_trace_says_what_is_missing(self):
        code, out = self.game.run("trace")
        self.assertRegex(out, r"targets unknown: 2 jump\(s\)")
        self.assertIn("untraced:", out)

    def test_interrupt_call(self):
        self.write([s for s in self.seeds if s != "cop any 0"])
        _code, out = self.game.run("dispatch")
        self.assertIn("cop reached at 1 place(s)", out)
        self.assertIn("`cop any 0`", out)


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Untraced(unittest.TestCase):
    def test_code_that_nothing_reaches(self):
        """The call that leads to 60 routines is taken away: they are untraced, and look like code."""
        g = toyrom.Game(SEEDS, source=TABLES)
        self.addCleanup(g.close)
        _c, out = g.run("dispatch")
        whole = int(out.split("about ")[1].split()[0])
        g.write("db/seeds.txt", "\n".join(SEEDS + ["skipcall %s" % toyrom.at(g.names["farthest"])]) + "\n")
        _c, out = g.run("dispatch", "--untraced")
        self.assertLess(whole, 100)
        if "too little code" not in out:
            self.assertGreater(int(out.split("about ")[1].split()[0]), 1000)


class Claims(unittest.TestCase):
    def test_two_processes(self):
        from snesdis.emu import env
        with tempfile.TemporaryDirectory() as d, mock.patch.object(env, "_held", []):
            path = os.path.join(d, "runs", "compare")
            self.assertEqual(env.claim(path), path)
            code = "import sys; from snesdis.emu.env import claim; print(claim(sys.argv[1]))"
            here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            env_ = {**os.environ, "PYTHONPATH": here, "GAME_PROFILE": os.path.dirname(os.path.abspath(__file__))}
            out = subprocess.run([sys.executable, "-c", code, path], env=env_, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(out, path + "-2")
            for f in env._held:
                f.close()
            self.assertEqual(env.claim(path), path)
            for f in env._held:
                f.close()

    def test_work_ram_without_a_list(self):
        from snesdis.emu import compare
        with tempfile.TemporaryDirectory() as d:
            args = mock.Mock(b=os.path.join(d, "x.sfc"), wram_exclude=None, strict=False, channels=compare.DEFAULT)
            with mock.patch.object(compare, "P", mock.Mock(wram_exclude=None)):
                self.assertFalse(compare.wram_unlisted(args))               # not a moved ROM: all of it must be equal
                open(os.path.join(d, "shift-map.tsv"), "w").close()
                self.assertTrue(compare.wram_unlisted(args))
                args.channels = "video,wram_safe"                           # asked for by name
                self.assertFalse(compare.wram_unlisted(args))
            args.channels = compare.DEFAULT
            with mock.patch.object(compare, "P", mock.Mock(wram_exclude="db/x.txt")):
                self.assertFalse(compare.wram_unlisted(args))


if __name__ == "__main__":
    unittest.main()
