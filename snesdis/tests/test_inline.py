"""Tables of code addresses behind a call, calls through a pointer with a return address from an index register, and
pointers that count from the start of the LoROM half of a bank. Made-up LoROM games; no game's ROM is needed."""
import os
import unittest
from unittest import mock

from snesdis.mapping import Mapping
from snesdis.model import packed
from snesdis.tests import toyrom
from snesdis.tests.toyrom import at
from snesdis.trace import tracer

SOURCE = r"""
.p816
.smart -
.segment "B0"                                       ; 80:8000
reset:  sei
        clc
        xce
        jml main
main:   rep #$30
.a16
.i16
        ldx #$1FFF
        txs
        lda #$0000
        tcd
        ldx #$0000
        lda f:distances,x
        lda f:units,x
        sep #$20
.a8
        jsr first
        jsr second
        jsr third
        rep #$20
.a16
        lda f:routine                               ; an address in RAM ...
        sta z:$30
        sep #$20
.a8
        ldx #.loword(back-1)                        ; ... called with the return address from X
        phx
        jmp ($0030)
back:   lda #$42                                    ; reached only when that is known to be a call
        sta z:$32
stop:   bra stop
first:  lda z:$10
        jsr switch
        .addr .loword(one), .loword(two), .loword(three)
one:    lda #$11
        rts
two:    lda #$22
        rts
three:  lda #$33
        rts
second: lda z:$11
        jsr switch                                  ; targets in front of the table: only the length is a bound
        .addr .loword(one), .loword(three)
third:  lda z:$12
        jsr switch
cases:  .addr .loword(four), .loword(one)
four:   lda #$44
        rts
switch: rep #$20                                    ; jumps to entry A of the table behind the call, for good
.a16
        and #$00FF
        asl a
        tay
        iny
        pla
        sta z:$20
        lda ($20),y
        sta z:$22
        sep #$20
.a8
        jmp ($0022)
called: lda #$55
        rts
routine: .addr .loword(called)
nmi:    rti

.segment "B2"                                       ; 82:8000
distances:                                          ; from 82:8000, bank and low word apart
        .faraddr ((^near - $82) << 16) | (.loword(near) - $8000)
        .faraddr ((^away - $82) << 16) | (.loword(away) - $8000)
units:  .faraddr ((^near - $82) << 15) | (.loword(near) & $7FFF)        ; in units of 32 KB
        .faraddr ((^away - $82) << 15) | (.loword(away) & $7FFF)
        .res $40, $EA
near:   .byte "NEAR DATA"
        .res $40, $EB

.segment "B3"                                       ; 83:8000
        .res $20, $EC
away:   .byte "FAR AWAY"
        .res $40, $ED
""" + toyrom.SOURCE[toyrom.SOURCE.index('.segment "HEAD"'):]
LOROM = Mapping("lorom", 0x280000, mirrors=(0x00,))


class PushedNext(unittest.TestCase):
    """The last two instructions of a path end in a jump through a cell; the code after it is at $1234."""

    def after(self, *path):
        return tracer.Tracer.pushed_next(None, [(op, operand, 0, 0) for op, operand in path], 0xC41234)

    def test_forms(self):
        for jump in ((0x6C, 0x88), (0xDC, 0x88)):
            self.assertTrue(self.after((0xF4, 0x1233), jump))                       # pea next-1
            self.assertTrue(self.after((0x62, 2), jump))                            # per next-1
            self.assertTrue(self.after((0xA2, 0x1233), (0xDA, 0), jump))            # ldx #next-1 : phx
            self.assertFalse(self.after((0xF4, 0x1234), jump))
            self.assertFalse(self.after((0x62, 3), jump))                           # the address of another place
            self.assertFalse(self.after((0x62, 2), (0xEA, 0), jump))
            self.assertFalse(self.after(jump))


class Values(unittest.TestCase):
    def test_lorom_has_only_upper_halves(self):
        """Banks from $C0 on have their ROM in the upper half too; the number of the first bank may be of any mirror."""
        with mock.patch.object(packed, "M", LOROM):
            for a24, base, v in ((0xA78000, 0xA7, 0), (0xC0901D, 0xA7, 0xC901D), (0xCFFFFF, 0xA7, 0x147FFF), (0xC08000, 0xC0, 0)):
                self.assertEqual(packed.value(a24, base), v, hex(a24))
                self.assertEqual(packed.address(v, base), a24, hex(v))
            self.assertIsNone(packed.value(0xC0101D, 0xA7))
            self.assertEqual(packed.address(0xC901D, 0x27), 0x40901D)       # the same place in the other view
            self.assertNotIn(".xor", "\n".join(packed.macros([packed.form(0xA7)])))
        with mock.patch.object(packed, "M", Mapping("hirom", 0x400000, mirrors=(0x80, 0x00))):
            self.assertEqual(packed.address(0xC901D, 0xA7), 0xC0101D)
            self.assertIn(".xor", "\n".join(packed.macros([packed.form(0xA7)])))

    def test_distance(self):
        text = "ptr24 base=87 org=$8000"
        for a24, v in ((0x878000, 0), (0x87AF50, 0x2F50), (0x8DF102, 0x067102)):
            self.assertEqual(packed.value(a24, text), v)
            self.assertEqual(packed.address(v, text), a24)
        self.assertIsNone(packed.value(0x887FFF, text))                     # in front of org
        self.assertIsNone(packed.value(0x868000, text))                     # in front of the bank
        self.assertIsNone(packed.address(0x018000, text))                   # over the end of the bank
        self.assertEqual("ptr24 " + packed.describe(packed.form(text)), text)
        self.assertEqual(packed.statement("A", 0x888000, 0x888000, text), "distptr A, $87, $8000")
        for bad in ("ptr24 org=$8000", "ptr24 lin=87 org=$8000", "ptr24 base=87 org=8000", "ptr24 base=87 org=$0", "ptr24 base=87 org=$8000 flags=$800000"):
            self.assertRaises(ValueError, packed.read, bad)


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Game(unittest.TestCase):
    def ok(self, want, name, *args, code=0):
        got, out = self.game.run(name, *args)
        self.assertEqual(got, code, out)
        self.assertIn(want, out)
        return out

    def prepare(self, *seeds, inline="inlinetable %s m8 x16 site=%s"):
        g = self.game = toyrom.Game(source=SOURCE)
        self.addCleanup(g.close)
        n = self.n = g.names
        self.jump = 0x808000 + g.rom.index(b"\x6C\x22\x00")
        self.calls = [0x808000 + i for i in range(0x7000) if g.rom[i:i + 3] == b"\x20" + (n["switch"] & 0xFFFF).to_bytes(2, "little")]
        lines = ["seed 00:8000 m8 x8 t1 entry", "seed %s m8 x16 t1" % at(n["called"]), "ijump %s slot=$0030 %s" % (at(n["back"] - 3), at(n["called"]))]
        if inline:
            lines.append(inline % (at(n["switch"]), at(self.jump)))
        g.write("db/seeds.txt", "\n".join(lines + [s % {k: at(v) for k, v in n.items()} for s in seeds]) + "\n")
        return g

    def code(self):
        out = set()
        for ln in self.game.read("db/modules/main/code.txt").splitlines():
            if ln.startswith("code "):
                a, b = (int(x.replace(":", ""), 16) for x in ln.split()[1].split("-"))
                out.update(range(a, b))
        return out

    def rom(self, name):
        with open(os.path.join(self.game.root, "build", name, "toy.sfc"), "rb") as f:
            return f.read()

    def tables(self):
        return sorted(ln.split()[1] for ln in self.game.read("db/modules/main/code.txt").splitlines() if ln.startswith("jumptable "))

    def test_table_behind_a_call(self):
        self.prepare()
        self.ok("", "trace")
        self.ok("code map unchanged", "trace", "--check")
        n, code = self.n, self.code()
        for name in ("one", "two", "three", "four", "switch", "third"):
            self.assertIn(n[name], code, name)
        for call in self.calls:
            self.assertNotIn(call + 3, code)                                # what follows the call is the table
        first, second, third = self.calls
        self.assertEqual(self.tables(), ["%s-%s" % (at(a), at(b)) for a, b in ((first + 3, n["one"]), (second + 3, n["third"]), (third + 3, n["four"]))])
        self.assertNotIn(at(self.jump), self.ok("", "dispatch"))
        self.ok("changed:", "reloc")
        out = self.ok("0 error(s)", "lint")
        self.assertNotIn("data_%06X" % (first + 3), out)                    # the call in front of the table refers to it
        self.ok("MATCH: ", "build", "--build-dir", "build/x")
        self.assertRegex(self.game.read("build/x/src/main/bank80.s"), r"    jsr sub_\w+\n\ndata_%06X:\n    \.addr \.loword\(\w+\)" % (first + 3))

    def test_moved(self):
        g = self.prepare()
        self.ok("", "trace")
        self.ok("changed:", "reloc")
        self.ok("SHIFTED BUILD OK", "build", "--build-dir", "build/m", "--shift", "pad=16,data=16,areas=BANK_80")
        rom, n = self.rom("m"), self.n
        self.assertNotEqual(rom[:0x7FC0], g.rom[:0x7FC0])
        body = [g.rom[n[k] & 0x7FFF:][:3] for k in ("one", "two", "three")]
        call = b"\x20" + (rom.index(g.rom[n["switch"] & 0x7FFF:][:12]) + 0x8000).to_bytes(2, "little")
        t = rom.index(call) + 3
        self.assertEqual([rom[int.from_bytes(rom[t + 2 * i:t + 2 * i + 2], "little") - 0x8000:][:3] for i in range(3)], body)

    def test_length_by_hand(self):
        g = self.prepare()
        text = g.read("db/seeds.txt")
        g.write("db/seeds.txt", text + "tablelen %s 1\n" % at(self.calls[2]))
        self.ok("", "trace")
        self.assertIn("%s-%s" % (at(self.calls[2] + 3), at(self.calls[2] + 5)), self.tables())

    def test_without_the_line(self):
        """The jump at the end of the routine is open then, and the tables are taken for code or left out."""
        self.prepare(inline="")
        self.ok("", "trace")
        self.assertIn(at(self.jump), self.ok("", "dispatch"))
        self.assertNotIn(self.n["two"], self.code())

    def test_wrong_line(self):
        for bad in ("inlinetable %s m8" % at(0x808000), "inlinetable %s m8 x16 what=1" % at(0x808000)):
            self.prepare(bad)
            self.assertIn("want: inlinetable <routine>", self.game.run("lint")[1])

    def test_return_address_from_x(self):
        self.prepare()
        self.ok("", "trace")
        self.assertIn(self.n["back"], self.code())
        self.ok("changed:", "reloc")
        op = self.game.rom.index(b"\xA2" + (self.n["back"] - 1 & 0xFFFF).to_bytes(2, "little"))
        self.assertRegex(self.game.read("db/modules/main/operands.auto.txt"), r"%s \.loword\(\w+-1\)" % at(0x808000 + op))

    def test_pointers_that_count_from_the_half(self):
        g = self.prepare("ptrfield %(distances)s ptr24 base=82 org=$8000 count=2", "ptrfield %(units)s ptr24 lin=82 count=2")
        self.ok("", "trace")
        self.ok("changed:", "reloc")
        self.ok("0 error(s)", "lint")
        self.ok("MATCH: ", "build", "--build-dir", "build/x")
        src = g.read("build/x/src/data/bank82.s")
        self.assertRegex(src, r"distptr data_838020, \$82, \$8000")
        self.assertRegex(src, r"packedptr data_838020, \$82\n")
        for spec in ("rotate", "pad=16,data=16"):
            with self.subTest(spec):
                self.ok("SHIFTED BUILD OK", "build", "--build-dir", "build/m", "--shift", spec)
                rom = self.rom("m")
                self.assertNotEqual(rom, g.rom)
                t = min(i for i in range(0x10000, 0x18000) if self.names(rom, i) == [b"NEAR", b"FAR ", b"NEAR", b"FAR "])
                self.assertIsNotNone(t)

    @staticmethod
    def names(rom, t):
        """The four bytes that four pointers at a file offset lead to, as the game would read them."""
        out = []
        for i, form in enumerate(["ptr24 base=82 org=$8000"] * 2 + ["ptr24 lin=82"] * 2):
            v = int.from_bytes(rom[t + 3 * i:t + 3 * i + 3], "little")
            bank, low = (0x82 + (v >> 16), (v & 0xFFFF) + 0x8000) if "org" in form else (0x82 + (v >> 15), v & 0x7FFF | 0x8000)
            out.append(rom[((bank & 0x7F) << 15 | low & 0x7FFF):][:4] if low <= 0xFFFF else b"")
        return out


if __name__ == "__main__":
    unittest.main()
