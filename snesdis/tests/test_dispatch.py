"""A made-up LoROM game that runs in the $00-$3F view and calls through pushed return addresses: tables of
addresses minus 1, software interrupts that return, a data bank handed over in A, negative
displacements, filler that is not one run of one byte. No game's ROM is needed."""
import os
import struct
import unittest
import zlib

from snesdis.tests import toyrom

SOURCE = r"""
.p816
.smart -
.segment "B0"                                       ; runs at 00:8000
reset:  sei
        clc
        xce
        rep #$30
.a16
.i16
        ldx #$1FFF
        txs
        lda #$0000
        tcd
        cop $00                                     ; returns: the path goes on
        lda #$0001
        jsl f:setdb                                 ; DB := A
        lda a:.loword(wordsB1),x
        ldy #.loword(text)
        jsl f:print
        lda #$0000
        jsl f:setdb
        ldx #$0040
        lda a:$FFC8,x                               ; X - $38: RAM, not the ROM at 00:FFC8
        lda z:$10
        and #$0003
        asl a
        tax
        ldy #.loword(after-1)                       ; the routine returns to after
        phy
        lda f:states,x
        pha
        rts
after:  jsr odd
        nop                                         ; reached only when odd is known to return
        ldx #.loword(two-1)                         ; a count or an address? the program does not say
        phx
        plx
        lda #.loword(three-1)
        sta z:$30
        lda #.loword(text)
        sta z:$20
        lda #$0000 | (^text & $3F)                  ; the bank as the $00 view shows it
        sta z:$22
        lda [$20]
        lda #.loword(text)
        sta z:$20
        lda #^text                                  ; and the other view of the same bank
        sta z:$22
        lda [$20]
stop:   bra stop
odd:    lda z:$30
        pha
        rts
setdb:  php
        sep #$20
.a8
        pha
        plb
        plp
        rtl
print:
.a16
        lda a:$0000,y
        rtl
one:    lda #$1111
        rts
two:    lda #$2222
        rts
three:  phb
        pei ($40)                                   ; a data bank nobody knows
        plb
        plb
        lda a:$7CA3                                 ; no bank of a LoROM game has ROM there
        plb
        rts
nmi:    rti
states: .word .loword(one-1), .loword(two-1), .loword(three-1), .loword(one-1)

.segment "B1"                                       ; 01:8000
far:    lda f:wordsB1
        rtl
wordsB1: .word $1234, $5678
text:   .byte "MADE UP TEXT", 0
        .repeat 509
        .byte $EA, $01, $02, $03, $04, $05, $06, $07, $08, $09, $0A, $0B, $0C, $0D, $0E, $0F
        .byte $EA, $01, $02, $03, $04, $05, $06, $07, $08, $09, $0A, $0B, $0C, $0D, $0E, $0F
        .byte $EA, $01, $02, $03, $04, $05, $06, $07, $08, $09, $0A, $0B, $0C, $0D, $0E, $0F
        .byte $EA, $01, $02, $03, $04, $05, $06, $07, $08, $09, $0A, $0B, $0C, $0D, $0E, $0F
        .endrepeat
stripes:                                            ; unused, and not one run of one byte
        .res 40, $00
        .res 40, $FF
        .res 40, $00
        .res 42, $FF
        .byte 0, 0, 8, 4, 0, 0, $20, 4

.segment "HEAD"                                     ; 00:FFC0
        .byte "TOOLKIT TEST GAME    "
        .byte $20, $02, $07, $03, $01, $00, $00
        .word $FFFF, $0000
        .word 0, 0, .loword(nmi), 0, 0, .loword(nmi), 0, 0
        .word 0, 0, 0, 0, 0, .loword(nmi), .loword(reset), 0
"""

MODULES = """
80:8000-80:FFC0 main main/bank80.s run=00
80:FFC0-81:8000 main main/header.s run=00 fixed
81:8000-82:8000 far far/bank81.s run=01
82:8000-83:8000 data data/bank82.s
83:8000-84:8000 data data/bank83.s
"""


def low(addr):
    return "%02X:%04X" % (addr >> 16 & 0x7F, addr & 0xFFFF)


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Dispatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        g = cls.game = toyrom.Game(source=SOURCE)
        g.write("db/modules.txt", MODULES)
        n = cls.n = g.names
        o = cls.operand = lambda name, op: cls.site(name, op)
        cls.seeds = [
            "cop any 0",
            "seed 00:8000 m8 x8 t1 entry", "seed %s m16 x16 t1" % low(n["far"]),
            "codetable %s +$8 m16 x16 minus1 site=%s" % (low(n["states"]), low(n["after"] - 1)),
            "returns %s m16 x16" % low(n["odd"]),
            "ptrarg %s Y bank=DB" % low(n["print"]),
            "ptrimm %s bank=00 minus1" % low(o("after", b"\xA9" + cls.w("three", -1))),
        ]
        g.write("db/seeds.txt", "\n".join(cls.seeds) + "\n")
        g.write("db/modules/far/labels.txt", "%s data Text\n" % toyrom.at(n["text"]))
        cls.log = [g.run("trace"), g.run("reloc"), g.run("trace", "--check")]

    @classmethod
    def tearDownClass(cls):
        cls.game.close()

    @classmethod
    def w(cls, name, add=0):
        return ((cls.n[name] + add) & 0xFFFF).to_bytes(2, "little")

    @classmethod
    def off(cls, addr):
        return (addr >> 16 & 0x7F) * 0x8000 + (addr & 0x7FFF)

    @classmethod
    def site(cls, name, code):
        """Address of the first `code` bytes at or after a label."""
        i = cls.game.rom.index(code, cls.off(cls.n[name]))
        return 0x800000 | (i >> 15) << 16 | 0x8000 | i & 0x7FFF

    def build(self, name, *args):
        folder = os.path.join(self.game.root, "build", name)
        code, out = self.game.run("build", "--build-dir", folder, "--map", *args)
        with open(os.path.join(folder, "toy.unchecked.sfc" if code else "toy.sfc"), "rb") as f:
            rom = f.read()
        labels = {}
        with open(os.path.join(folder, "toy.labels"), encoding="utf-8") as f:
            for line in f:
                t = line.split()
                labels[t[2].lstrip(".")] = int(t[1], 16)
        return code, out, rom, labels

    def test_trace(self):
        for code, out in self.log:
            self.assertEqual(code, 0, out)
        main = self.game.read("db/modules/main/code.txt")
        ranges = [ln.split()[1] for ln in main.splitlines() if ln.startswith("code ")]
        covered = set()
        for r in ranges:
            a, b = (int(x.replace(":", ""), 16) for x in r.split("-"))
            covered.update(range(a, b))
        for name in ("after", "stop", "one", "two", "three"):       # COP goes on, RTS dispatch, `returns`
            self.assertIn(self.n[name], covered, name + "\n" + main)
        self.assertIn(self.n["after"] + 3, covered)
        self.assertNotIn(self.n["states"], covered)

    def test_relocation(self):
        text = "".join(self.game.read("db/modules/%s/operands.auto.txt" % m) for m in ("main",))
        site = lambda *a: toyrom.at(self.site(*a))
        self.assertIn("%s .loword(Text)  # ptrarg" % site("reset", b"\xA0" + self.w("text")), text)
        self.assertRegex(text, r"%s \.loword\(\w+_%06X-1\)" % (site("reset", b"\xA0" + self.w("after", -1)), self.n["after"]))
        self.assertIn(site("after", b"\xA9" + self.w("three", -1)), text)
        self.assertNotIn(site("after", b"\xA2" + self.w("two", -1)), text)     # `ldx #n : phx` alone proves nothing
        self.assertIn("%s ^Text" % site("after", b"\xA9\x01\x00"), text)      # a label has the bank its file runs in

        self.assertRegex(text, r"%s \^\(?Text\)? \| \$80" % site("after", b"\xA9\x81\x00"))

    def test_same(self):
        code, out, rom, _labels = self.build("same")
        self.assertEqual(code, 0, out)
        self.assertEqual(rom, self.game.rom)

    def test_shifted(self):
        self.game.write("db/seeds.txt", "\n".join(self.seeds + ["filler %s-02:0000" % low(self.n["stripes"])]) + "\n")
        try:
            for spec in ("rotate", "pad=16,data=16"):
                with self.subTest(spec):
                    code, out, rom, labels = self.build(spec[:3], "--shift", spec)
                    self.assertEqual(code, 0, out)
                    self.assertIn("SHIFTED BUILD OK", out)
                    self.assertNotIn("want of room", out)
                    # jsl through the $80 view of code that runs in $00 still names it
                    setdb = self.game.rom[self.off(self.n["setdb"]):][:6]
                    self.assertIn(b"\x22" + (0x808000 + rom.index(setdb)).to_bytes(3, "little"), rom[:0x7FC0])
                    self.assertIn(b"\xBD\xC8\xFF", rom[:0x7FC0])                # lda $FFC8,x stays
                    # the table: each word + 1 is the routine again
                    want = [self.game.rom[self.off(self.n[k]):][:4] for k in ("one", "two", "three", "one")]
                    states = [i for i in range(0, 0x7FC0) if [
                        rom[(int.from_bytes(rom[i + 2 * k:i + 2 * k + 2], "little") + 1) & 0x7FFF:][:4]
                        for k in range(4)] == want]
                    self.assertTrue(states)
                    # the text through the constant of `ptrarg ... bank=DB`
                    if spec != "rotate":                    # one far routine and data: no place to cut bank 01
                        self.assertNotEqual(labels["Text"] & 0xFFFF, self.n["text"] & 0xFFFF)
                    self.assertEqual(rom[self.off(labels["Text"]):][:12], b"MADE UP TEXT")
                    self.assertIn(b"\xA0" + (labels["Text"] & 0xFFFF).to_bytes(2, "little"), rom[:0x7FC0])
                    report = self.game.read(os.path.join("build", spec[:3], "shift-report.txt"))
                    self.assertRegex(report, r"abs-noctx +0\b")
                    # the checksum of a moved ROM is its own
                    self.assertEqual(sum(rom) & 0xFFFF, int.from_bytes(rom[0x7FDE:0x7FE0], "little"))
        finally:
            self.game.write("db/seeds.txt", "\n".join(self.seeds) + "\n")

    def test_no_room_is_no_proof(self):
        code, out, rom, _labels = self.build("stuck", "--shift", "pad=16,data=16,areas=BANK_01")
        self.assertEqual(code, 1, out)                                       # without the `filler` line
        self.assertIn("not shifted for want of room: BANK_01", out)
        self.assertIn("NOTHING MOVED", out)
        self.assertNotIn("BUILD OK", out)
        self.assertEqual(rom, self.game.rom)

    def test_shared_ram(self):
        """Two kinds of records in the same RAM: a cell with two declarations of different banks."""
        g = self.game
        g.write("db/seeds.txt", "\n".join(self.seeds + ["filler %s-02:0000" % low(self.n["stripes"])]) + "\n")
        code, out, _rom, labels = self.build("pad2", "--shift", "pad=16,data=16")
        g.write("db/seeds.txt", "\n".join(self.seeds) + "\n")
        self.assertEqual(code, 0, out)
        old, new = self.n["text"] & 0xFFFF, labels["Text"] & 0xFFFF

        def stream(value):
            frames = b"".join(struct.pack("<IIIH", f, 1, 0x300, 2) + struct.pack("<H", value + f) for f in (1, 2, 3))
            return b"WRAMDLT1" + zlib.compress(frames)
        g.write("a.wd", stream(old))
        g.write("b.wd", stream(new))
        for decl, want in (("00300\t2\t02\t0\t1\tx\n00300\t2\t01\t0\t1\ty\n", 0), ("00300\t2\t02\t0\t1\tx\n", 1)):
            g.write("p.tsv", decl)
            code, out = g.run("emu wramptr", "classify", "--a", "a.wd", "--b", "b.wd", "--map",
                              os.path.join(g.root, "build", "pad2", "shift-map.tsv"), "--decl", "p.tsv")
            self.assertEqual(code, want, out)
            self.assertNotIn("half-written", out)


if __name__ == "__main__":
    unittest.main()
