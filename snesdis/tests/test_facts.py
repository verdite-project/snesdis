"""Lines of db/seeds.txt that say where an address goes, on a made-up LoROM game: addresses that a routine keeps, routines that end in
a jump through RAM, programs of which the ROM has two copies, unused space that looks like code."""
import re
import unittest

from snesdis.tests import toyrom
from snesdis.tests.toyrom import at

SOURCE = r"""
.p816
.smart -
.segment "B0"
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
        lda #.loword(first)                         ; the cell gets two addresses, one after the other
        sta $0100
        lda #.loword(second)
        sta $0100
        lda #.loword(third)                         ; a cell of the direct page, set with two bytes
        sta $30
        ldx #.loword(next-1)                        ; gives up the processor
        jmp yield
next:   lda $0001,y
        ldx #.loword(next2-1)
        bra yield
next2:  jsr leaves                                  ; ends in a jump through RAM
after:  lda #$0001
        jsr loops                                   ; comes back by taking an address off the stack
after2: lda #$0002
        ldx #$0002
        jsr (.loword(table)-2,x)                         ; counted from 1: the word before the table is code
after3: jsr $0400
        jsr $0420
stop:   bra stop
        brk
table:  .word .loword(entry1), .loword(entry2)
yield:  stx $0408
        rts
leaves: lda #$0003
        jmp ($0120)
loops:  bra loops
first:  lda #$1111
        rts
second: lda #$2222
        rts
called: lda $1236
        rts
third:  lda #$3333
        rts
gone:   lda #$6666
        rts
entry1: lda #$4444
        rts
entry2: lda #$5555
        rts
nmi:
        .repeat 60                                  ; enough code to know what this game's looks like
        rep #$20
        lda $1234
        sta $1236
        jsr called
        .endrepeat
        rti

.segment "B1"
one:    lda #$1234                                  ; the same program twice, and once more, unused
        rts
        .res 16, $FF
two:    lda #$1234
        rts
dead:
        .repeat 24
        rep #$20
        lda $1234
        sta $1236
        jsr dead
        .endrepeat
        rts
deadend: .res 16, $FF

.segment "HEAD"
        .byte "TOOLKIT TEST GAME    "
        .byte $20, $02, $07, $03, $01, $00, $00
        .word $FFFF, $0000
        .word 0, 0, .loword(nmi), 0, 0, .loword(nmi), 0, 0
        .word 0, 0, 0, 0, 0, .loword(nmi), .loword(reset), 0
"""
PLUGIN = """class Copy:
    fill = 0xFF
    def unpack(self, data, off):
        return bytes(data[off:off + 4]), 4
    def pack(self, data):
        return data
PACKINGS = {"copy4": Copy()}
"""
HEAD = "80:FFE4-80:FFEE ptr16 to=code\n"


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Facts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        g = toyrom.Game(source=SOURCE)
        cls.names = g.names
        g.close()

    def lines(self):
        n = {k: at(v) for k, v in self.names.items()}
        jsr = "%02X:%04X" % (self.names["after3"] >> 16, (self.names["after3"] & 0xFFFF) - 3)
        leave = "%02X:%04X" % (self.names["loops"] >> 16, (self.names["loops"] & 0xFFFF) - 3)
        size = "%02X:%04X" % (self.names["yield"] >> 16, self.names["yield"] & 0xFFFF)
        return {
            "reset": "seed %s m8 x8 t1" % n["reset"], "nmi": "seed %s m16 x16 t1" % n["nmi"],
            "hook": "hook $0100 m16 x16",
            "slot": "immslot %s-%s $0030 m16 x16" % (n["reset"], n["next"]),
            "yield": "immarg %s X slot=$0408 m16 x16 minus1 entry D=$0400 DB=$7E" % n["yield"],
            "ijump": "ijump %s %s" % (leave, n["gone"]),
            "returns": "returns %s m16 x16" % n["loops"],
            "table": "codetable %s-%s m16 x16 site=%s" % (n["table"], size, jsr),
            "overlay": "overlay 00:0400 copy4 %s %s" % (n["one"], n["two"]),
            "skipcall": "skipcall 00:0420",
        }

    def game(self, leave_out=(), **more):
        lines = {k: v for k, v in self.lines().items() if k not in leave_out}
        g = toyrom.Game(list(lines.values()) + list(more.pop("seeds", ())), source=SOURCE, profile='[plugins]\noverlays = "plugin.py"\n',
                        files={"db/modules/main/data.txt": HEAD, "plugin.py": PLUGIN}, **more)
        self.addCleanup(g.close)
        return g

    def ok(self, g, text, *args):
        code, out = g.run(*args)
        self.assertEqual(code, 0, out)
        self.assertIn(text, out)
        return out

    def traced(self, g):
        """The names whose place is an instruction in the code map."""
        code = g.read("db", "modules", "main", "code.txt")
        ranges = [[int(a.replace(":", ""), 16) for a in m.groups()] for m in re.finditer(r"^code (\S+)-(\S+)", code, re.M)]
        return {k for k, v in self.names.items() if any(a <= v < b for a, b in ranges)}, code

    def test_all(self):
        g = self.game()
        out = self.ok(g, "code map changed", "trace")
        self.assertNotIn("not followed", out)
        names, code = self.traced(g)
        self.assertLessEqual({"first", "second", "third", "next", "next2", "after", "after2", "after3", "stop", "gone", "entry1", "entry2"}, names)
        line = " %s slot=$0408 minus1 entry DB=$7E D=$0400" % at(self.names["next"])
        self.assertIn(" ".join(sorted(line.split())), [" ".join(sorted(l.split()[2:])) for l in code.splitlines() if l.startswith("immptr")])
        self.assertIn("immptr", code)
        self.ok(g, "changed:", "reloc")
        self.assertRegex(g.read("db", "modules", "main", "context.auto.txt"), at(self.names["next"]) + r"-\S+ D=\$0400 DB=\$7E")
        self.ok(g, "MATCH", "build", "--build-dir", "build/same", "--write-src")
        text = g.read("src", "main", "bank80.s")
        self.assertRegex(text, r"ldx #\.loword\(@\w+\) ?- ?1|ldx #.*-1")
        self.ok(g, "lint: 0 error(s)", "lint")

    def test_no_return(self):
        """What the trace leaves out, it names, with the jump at the end of the routine."""
        g = self.game(("ijump", "returns"))
        self.assertIn("not followed: the code after 1 call(s) of 1 routine(s)", self.ok(g, "code map changed", "trace"))
        self.assertNotIn("after", self.traced(g)[0])
        out = self.ok(g, "no return seen; not followed: the code at %s; it ends in the jump at" % at(self.names["after"] & 0x7FFFFF | 0x800000), "dispatch")
        self.assertIn("`returns <routine>", out)

    def test_second_store(self):
        g = self.game(("hook",))
        self.ok(g, "code map changed", "trace")
        self.assertFalse({"first", "second"} & self.traced(g)[0])

    def test_copies(self):
        """Both copies of the program are its source, and a line that names other bytes is told so."""
        g = self.game(modules="00:0400-00:0404 main main/copied.s image=copied\n")
        self.ok(g, "code map changed", "trace")
        self.ok(g, "", "reloc")
        self.ok(g, "MATCH", "build", "--build-dir", "build/same")
        out = g.run("build", "--build-dir", "build/moved", "--shift", "rotate")[1]
        self.assertEqual(out.count("not built (ROM slice used)"), 2, out)
        for name in ("one", "two"):
            self.assertIn(at(self.names[name]) + " ", out)
        assets = "".join("%s %s {build}/assets/%s.bin label=%s\n" % (at(self.names[n]), at(self.names[n] + 4), "copied" + end, n.title() + "Copy")
                         for n, end in (("one", ""), ("two", "_1")))
        g.write("db/assets/programs.txt", assets)
        out = self.ok(g, "SHIFTED BUILD OK", "build", "--build-dir", "build/moved", "--shift", "rotate")
        self.assertNotIn("not built", out)
        g.write("db/seeds.txt", g.read("db", "seeds.txt").replace(at(self.names["two"]), at(self.names["dead"])))
        code, out = g.run("trace")
        self.assertNotEqual(code, 0)
        self.assertIn("are not those at", out)

    def test_untraced(self):
        """Unused space and the packed bytes of a program are no code that the trace has missed."""
        looks = lambda out: int(re.search(r"untraced: about (\d+) more bytes", out).group(1))
        dead = "%s-%s" % (at(self.names["dead"]), at(self.names["deadend"]))
        self.assertGreater(looks(self.ok(self.game(), "", "trace")), 100)
        self.assertEqual(looks(self.ok(self.game(seeds=("filler " + dead,)), "", "trace")), 0)

    def test_any_bank(self):
        """`anybank` counts for its own code, also in the middle of a range that is traced in one piece."""
        lines = [l.replace("80:", "00:") for k, l in self.lines().items() if k in ("reset", "nmi", "hook", "yield", "ijump", "returns", "table", "skipcall")]
        third = "%s m16 x16" % at(self.names["third"])
        for more, count in (((), 1), (("anybank %s-%s" % (at(self.names["third"]), at(self.names["gone"])),), 0)):
            g = toyrom.Game(lines + ["seed %s t1" % third, *more], source=SOURCE)
            self.addCleanup(g.close)
            g.write("db/modules.txt", g.read("db", "modules.txt").replace("bank80.s\n", "bank80.s run=00\n"))
            out = self.ok(g, "", "trace")
            self.assertEqual(out.count("warning"), count, out)

    def test_ways(self):
        """Code is as sure as the best way to it: a dead routine that names the same address, or is traced before, does not count. And
        an address goes along with a branch to the store that two ways have in common."""
        source = SOURCE.replace("first:  lda", """early:  lda #.loword(shared)                        ; nothing leads here
        sta $0100
        jsr called
        rts
first:  lda""", 1).replace("third:  lda #$3333\n", """third:  lda #.loword(shared)
        sta $0100
        lda $10
        beq other
        lda #.loword(way1)
        bra put
other:  lda #.loword(way2)
put:    sta $0100
        rts
shared: lda #$7777
        rts
way1:   lda #$8888
        rts
way2:   lda #$9999
""", 1)
        g = toyrom.Game(source=source)
        self.names = g.names
        g.close()
        g = toyrom.Game(list(self.lines().values()) + ["seed %s m16 x16 t2" % at(self.names["early"])], source=source, profile='[plugins]\noverlays = "plugin.py"\n',
                        files={"db/modules/main/data.txt": HEAD, "plugin.py": PLUGIN})
        self.addCleanup(g.close)
        self.ok(g, "code map changed", "trace")
        names, code = self.traced(g)
        self.assertLessEqual({"early", "shared", "way1", "way2", "after", "after2", "next"}, names)
        sure = [[int(a.replace(":", ""), 16) for a in m.groups()] for m in re.finditer(r"^code (\S+)-(\S+) .* t2", code, re.M)]
        self.assertEqual(sure, [[self.names["early"], self.names["first"]]])


if __name__ == "__main__":
    unittest.main()
