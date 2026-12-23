"""--shift shuffle=SEED: what is put in another order, what stays together, and what --moved does with a full ROM. Made-up ROM."""
import os
import unittest

from snesdis.build import shuffle
from snesdis.tests import toyrom
from snesdis.tests.toyrom import at

# every bank is full, so padding has no room. Bank 81 holds one case after the other; `far` calls them all
SOURCE = r"""
.p816
.smart -
.segment "B0"                                       ; 80:8000
reset:  sei
        clc
        xce
        jsl f:far
        jsr one
stop:   bra stop
one:    lda #$01
        rts
two:    lda #$02
        jmp one
nmi:    rti
        .repeat $7FC0 - (* - reset)
        .byte $11
        .endrepeat

.segment "B1"                                       ; 81:8000
far:    phk
        plb
        jsr falls
        jsr into
        jsr branches
        jsr shared
        jsr loop1
        jsr loop2
        jsr inline
        ldx #$09                                    ; reads on from the first half of a table into the second
        lda a:.loword(half1),x
        lda a:.loword(half2)
        lda a:.loword(piece1),x
        lda a:.loword(piece2),x
        lda a:.loword(even)
        lda a:.loword(plain1)
        lda a:.loword(plain2)
        lda f:second
        rtl
falls:  inc a                                       ; runs into the next one, which has callers of its own
into:   inc a
        rts
branches: beq shared+2                              ; a short branch over a routine
        lda #$33
        rts
between: rts
shared: lda #$44
        rts
loop1:  ldx #$10
@again: dex                                         ; the same local name in two routines
        bne @again
        rts
loop2:  ldy #$10
@again: dey
        bne @again
        rts
inline: lda a:.loword(lone)
        rts
lone:   .byte "LONE"                                ; data with a name behind code
half1:  .byte "HALF ONE"
half2:  .byte "HALF TWO"
piece1: .byte "UNIT ONE"
piece2: .byte "UNIT TWO"
even:   .byte "EVEN"
plain1: .byte "PLAIN 1 AND"
nameless: .byte " NAMELESS "
plain2: .byte "PLAIN 2"
        .repeat $8000 - (* - far)
        .byte $22
        .endrepeat

.segment "B2"                                       ; 82:8000
second: .repeat $8000
        .byte $33
        .endrepeat
.segment "B3"                                       ; 83:8000
        .repeat $8000
        .byte $44
        .endrepeat

""" + toyrom.SOURCE[toyrom.SOURCE.index('.segment "HEAD"'):]
TEXTS = ("LONE", "HALF ONE", "HALF TWO", "UNIT ONE", "UNIT TWO", "EVEN", "PLAIN 1 AND", " NAMELESS ", "PLAIN 2")


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Shuffle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.game = g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry"], source=SOURCE)
        n = g.names
        g.write("db/modules/far/data.txt", "".join("%s +%d bytes\n" % (at(n[name]), size) for name, size in (
            ("half1", 8), ("half2", 8), ("piece1", 8), ("piece2", 8), ("even", 4))))
        g.write("db/modules/far/labels.txt", "".join("%s %s\n" % (at(n[name]), what) for name, what in (
            ("half1", "data Table"), ("loop1", "routine LoopOne"), ("loop2", "routine LoopTwo"))) +
            "%s local again\n%s local again\n" % (at(n["loop1"] + 2), at(n["loop2"] + 2)))
        cls.seeds = "seed 00:8000 m8 x8 t1 entry\nunit %s-%s\n" % (at(n["piece1"]), at(n["even"]))
        g.write("db/seeds.txt", cls.seeds)
        for cmd in ("trace", "reloc", "build"):
            code, out = g.run(cmd)
            assert code == 0, out

    @classmethod
    def tearDownClass(cls):
        cls.game.close()

    def tearDown(self):
        self.game.write("db/seeds.txt", self.seeds)

    def build(self, spec, code=0, folder="s"):
        got, out = self.game.run("build", "--build-dir", "build/" + folder, "--shift", spec)
        self.assertEqual(got, code, out)
        if code:
            return out
        with open(os.path.join(self.game.root, "build", folder, "toy.sfc"), "rb") as f:
            self.rom = f.read()
        self.pieces = [(int(a.replace(":", ""), 16), int(b.replace(":", ""), 16), int(c, 16)) for a, b, c in (
            line.split("\t") for line in self.game.read("build", folder, "shift-map.tsv").splitlines()[1:])]
        return out

    def new(self, name, plus=0):
        a = self.game.names[name] + plus
        return next(c + a - s for s, e, c in self.pieces if s <= a < e)

    def distance(self, a, b):
        return self.new(b) - self.new(a)

    def was(self, a, b):
        return self.game.names[b] - self.game.names[a]

    def test_a_table_the_database_cuts_in_two(self):
        """half1 and half2 are one table, typed as two: rotate moves them as one and shows nothing."""
        self.build("rotate")
        self.assertIn(b"HALF ONEHALF TWO", self.rom)
        for seed in range(4):
            self.build("shuffle=%d" % seed)
            self.assertNotIn(b"HALF ONEHALF TWO", self.rom)
            for text in TEXTS:
                self.assertEqual(self.rom.count(text.encode()), 1)

    def test_what_stays_together(self):
        for seed in range(4):
            with self.subTest(seed):
                out = self.build("shuffle=%d" % seed)
                self.assertIn("SHIFTED BUILD OK", out)
                self.assertEqual(self.distance("falls", "into"), 1)                                 # runs on into it
                self.assertEqual(self.distance("branches", "shared"), self.was("branches", "shared"))   # a short branch
                self.assertIn(b"UNIT ONEUNIT TWO", self.rom)                                         # a unit
                self.assertIn(b"PLAIN 1 AND NAMELESS ", self.rom)                                    # nothing names the second half
                self.assertEqual(self.new("nmi") >> 16, 0x80)
                self.assertEqual(self.rom[0x7FC0:0x7FDC], self.game.rom[0x7FC0:0x7FDC])              # the header is `fixed`

    def test_what_is_parted(self):
        self.build("shuffle=1")
        for a, b in (("into", "branches"), ("shared", "loop1"), ("loop1", "loop2"), ("inline", "lone"), ("lone", "half1"), ("piece1", "even")):
            with self.subTest(a + " " + b):
                self.assertNotEqual(self.distance(a, b), self.was(a, b))
        self.assertEqual(self.distance("plain1", "plain2"), self.was("plain1", "plain2"))           # untyped data: only with `labels`
        self.build("shuffle=1,labels")
        self.assertNotEqual(self.distance("plain1", "plain2"), self.was("plain1", "plain2"))
        self.assertIn(b"PLAIN 1 AND NAMELESS ", self.rom)

    def test_the_seed_gives_the_rom(self):
        self.build("shuffle=5")
        first = self.rom
        self.build("shuffle=5", folder="again")
        self.assertEqual(self.rom, first)
        self.build("shuffle=6")
        self.assertNotEqual(self.rom, first)

    def test_report(self):
        out = self.build("shuffle=1")
        self.assertRegex(out, r"BANK_81 +shuffled +\d+ byte\(s\) moved; \d+ block\(s\), 0 stay in place")
        self.assertRegex(out, r"BANK_83 +NOT MOVED +0 byte\(s\) moved; 1 block\(s\), 1 stay in place; the largest, 32768 byte\(s\), at 838000")
        self.assertRegex(out, r"shuffle=1: \d+ pair\(s\) of neighbours parted; 3 area\(s\) that are not `fixed` did not move")
        self.assertIn("SHIFTED BUILD NOT SHIFTED", self.build("shuffle=1,areas=BANK_83", code=1))

    def test_multiples(self):
        out = self.build("shuffle=1,keep=2")
        self.assertIn("all by multiples of 2", out)
        self.assertTrue(any(a != c for a, _b, c in self.pieces if a >> 16 == 0x81))
        self.assertFalse([a for a, _b, c in self.pieces if (c - a) % 2])

    def test_align_lines(self):
        for n in (2, 0x10000):
            with self.subTest(n):
                self.game.write("db/seeds.txt", self.seeds + "align %s-%s %d\n" % (at(self.game.names["even"]), at(self.game.names["even"] + 4), n))
                out = self.build("shuffle=3")
                self.assertIn("1 rule(s), 0 fix(es), 0 broken", out)
                self.assertEqual((self.new("even") - self.game.names["even"]) % n, 0)
                self.assertNotIn(b"HALF ONEHALF TWO", self.rom)

    def test_data_over_the_edge_of_a_bank(self):
        """A unit over the edge: its halves stay where they are, and the rest of both banks moves."""
        self.game.write("db/seeds.txt", self.seeds + "unit 81:FFF0-82:8010\n")
        self.build("shuffle=1")
        self.assertEqual(self.new("second"), 0x828000)
        self.assertEqual([c for a, b, c in self.pieces if a <= 0x81FFF0 < b or a <= 0x81FFFF < b], [a for a, b, _c in self.pieces if a <= 0x81FFF0 < b or a <= 0x81FFFF < b])
        self.assertNotEqual(self.new("lone"), self.game.names["lone"])

    def test_options_that_do_not_go_together(self):
        for spec in ("shuffle=1,rotate", "shuffle=1,pad=16", "keep=2", "rotate,labels", "shuffle=1,keep=1"):
            self.assertIn("--shift:", self.build(spec, code=1), spec)

    def test_moved_takes_it_where_padding_moves_nothing(self):
        code, out = self.game.run("build", "--build-dir", "build/m", "-q", "--moved")
        self.assertEqual((code, out.splitlines()[-1]), (0, "MOVED BUILDS OK: rot, shuffle"), out)
        self.assertIn("pad (pad=16,data=16) moves nothing, for no bank has free space: build/m-shuffle (shuffle=1) was built in its place", out)
        self.assertFalse(os.path.exists(os.path.join(self.game.root, "build", "m-pad", "toy.sfc")))
        code, out = self.game.run("build", "--build-dir", "build/m", "-q", "--moved", "pad=pad=16")     # asked for by name: an error as before
        self.assertEqual((code, out.splitlines()[-1]), (1, "MOVED BUILDS FAILED: pad"))


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class DataHasRoom(unittest.TestCase):
    """Free space only in a bank of data: a padded ROM moves some bytes and no code."""
    def moved(self, fill, *kinds):
        """--moved with this fill byte at the end of bank 81, which holds code. -> (last line, all of it)"""
        source = SOURCE.replace(".byte $22", ".byte " + fill)
        source = source[:source.index("        .repeat $8000\n        .byte $44")] + 'roomy:  .byte "ROOMY ONE"\nroomy2: .byte "ROOMY TWO"\n        .res $7000, $FF\n' + \
            source[source.index('.segment "HEAD"'):]
        self.g = g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry"], source=source)
        self.addCleanup(g.close)
        g.write("db/modules/data/data.txt", "%s +9 bytes\n%s +9 bytes\n" % (at(g.names["roomy"]), at(g.names["roomy2"])))
        for cmd in ("trace", "reloc"):
            code, out = g.run(cmd)
            self.assertEqual(code, 0, out)
        code, out = g.run("build", "--build-dir", "build/m", "-q", "--moved", *kinds)
        self.assertEqual(code, 0, out)
        return out.splitlines()[-1], out

    def test_no_code_moves(self):
        last, out = self.moved("$22")
        self.assertEqual(last, "MOVED BUILDS OK: rot, shuffle", out)
        self.assertIn("pad (pad=16,data=16) moves no code, for no bank with code has free space: build/m-shuffle (shuffle=1) was built in its place", out)

    def test_asked_for_by_name(self):
        last, out = self.moved("$22", "pad=pad=16,data=16")
        self.assertEqual(last, "MOVED BUILDS OK: pad", out)
        self.assertRegex(out, r"SHIFTED BUILD OK: .* \([1-9]\d* bytes moved")
        self.assertIn("NO CODE MOVED: ", out)

    def test_some_code_moves(self):
        last, out = self.moved("$FF")
        self.assertEqual(last, "MOVED BUILDS OK: rot, pad", out)
        self.assertNotIn("NO CODE MOVED", out)


HIROM = r"""
.p816
.smart -
.segment "B0"                                       ; 80:8000
reset:  sei
        clc
        xce
        lda f:low1
        lda f:low2
        lda f:middle
        lda f:high1
        lda f:high2
        lda f:next
stop:   bra stop
nmi:    rti
.segment "B2"                                       ; C2:0000
low1:   .res $3001, $01
low2:   .res $2002, $02
middle: .res $6003, $03
high1:  .res $2004, $04
high2:  .res $10000 - (* - low1), $05
.segment "B3"
next:   .byte "NEXT"
""" + toyrom.HIROM_HEAD


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Halves(unittest.TestCase):
    def test_no_block_goes_to_the_other_half_of_a_bank(self):
        g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry"], source=HIROM, hirom=True)
        self.addCleanup(g.close)
        g.run("trace")
        g.run("reloc")
        code, out = g.run("build", "--build-dir", "build/s", "--shift", "shuffle=1,labels")
        self.assertEqual(code, 0, out)
        self.assertNotIn("ON THEIR LOOK ALONE", out)                # the free end of a bank that stays as it is
        self.assertRegex(out, r"BANK_C2 +shuffled +\d+ byte\(s\) moved; 5 block\(s\), 1 stay in place")
        with open(os.path.join(g.root, "build", "s", "toy.sfc"), "rb") as f:
            bank = f.read()[0x20000:0x30000]
        self.assertEqual(bank, bytes([2]) * 0x2002 + bytes([1]) * 0x3001 + bytes([3]) * 0x6003 + bytes([5]) * 0x2FF6 + bytes([4]) * 0x2004)


class Mix(unittest.TestCase):
    def test_no_neighbours_are_left(self):
        for n in range(2, 12):
            for seed in range(60):
                order = shuffle.mix(range(5, 5 + n), lambda i: i, seed)
                self.assertEqual(sorted(order), list(range(5, 5 + n)))
                row = [4] + order + [5 + n]
                self.assertFalse([a for a, b in zip(row, row[1:]) if b == a + 1], (n, seed, order))

    def test_the_order_does_not_depend_on_the_version_of_python(self):
        self.assertEqual(shuffle.mix(range(8), lambda i: 0xC10000 + i, 1), [5, 3, 1, 4, 6, 2, 7, 0])


if __name__ == "__main__":
    unittest.main()
