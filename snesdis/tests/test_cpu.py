"""Which processor of an SA-1 cartridge runs which code, and the names that its operands get, on the made-up game of toyrom.py."""
import re
import unittest

from snesdis.tests import toyrom
from snesdis.tests.test_sa1_views import SEEDS, VECTORS
from snesdis.tests.toyrom import at

# the SA-1 sets its own D, DB and block of BW-RAM, and calls a routine that the main processor calls as well
SECOND = """main2:  sep #$20
.a8
        lda #$00
        pha
        plb
        rep #$30
.a16
.i16
        lda #$0000
        tcd
        sep #$20
.a8
        lda #$02
        sta a:$2225
@loop:  lda $10
        sta a:$0011
        sta f:$000010
        lda f:$003010
        sta a:$6004
        lda a:$6005
        jsl both
        bra @loop
both:   lda $20
        lda $21
        lda $0900
        rtl
"""
SOURCE = re.sub(r"main2:  sep.*?bra @loop\n", lambda m: SECOND, toyrom.SA1_SOURCE, flags=re.S).replace(
    "high:   lda #$01\n        .res 12, $EA\n", """high:   lda #$01
        sta f:$002224
        pha
        plb
        lda $10
        lda a:$3010
        lda a:$6004
        jsl both
""")
RAM = ["7E:0010 1 mainFlag", "00:3010 2 sharedFlag", "40:2004 1 saveFirst", "40:4004 2 saveSecond"]
TEXT = "db/modules/main/"


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Processors(unittest.TestCase):
    def game(self, source=SOURCE):
        g = toyrom.Game(SEEDS, ram=RAM, source=source, mode="sa1", files={TEXT + "data.txt": VECTORS})
        self.addCleanup(g.close)
        g.write("game.toml", g.read("game.toml").replace("size = 0x2000\n", "size = 0x8000\n"))
        self.ok(g, "code map", "trace")
        self.ok(g, "changed:", "reloc")
        return g

    def ok(self, g, text, *args):
        code, out = g.run(*args)
        self.assertEqual(code, 0, out)
        self.assertIn(text, out)
        return out

    def source(self, g):
        self.ok(g, "MATCH", "build", "--build-dir", "build/same", "--write-src")
        return g.read("src", "main", "high0.s")

    def test_names(self):
        g = self.game()
        text = self.source(g)
        for line in ("lda z:<sharedFlag", "sta a:sharedFlag+1-$3000", "sta f:sharedFlag-$3000", "lda f:sharedFlag",
                     "sta a:$6000 | saveSecond & $1FFF", "lda a:$6000 | (saveSecond+1) & $1FFF",
                     "lda z:mainFlag", "lda a:sharedFlag", "lda a:$6000 | saveFirst & $1FFF", "lda z:$20"):
            self.assertRegex(text, r"(?m)" + re.escape(line) + r"(\s|$)")
        auto = g.read("db", "modules", "main", "context.auto.txt")
        self.assertRegex(auto, r"WIN=\$02 cpu=sa1")
        self.assertRegex(auto, r"%s-\S+ .*cpu=both" % at(g.names["both"]))
        self.ok(g, "lint: 0 error(s), 1 warning(s)", "lint")
        for spec in ("rotate", "shuffle=1"):
            self.ok(g, "SHIFTED BUILD OK", "build", "--build-dir", "build/moved", "--shift", spec)
        self.assertIn("5 reference(s)", self.ok(g, "RAM", "show", "sharedFlag") + self.ok(g, "RAM", "show", "3010"))
        self.assertIn("run by both processors", self.ok(g, "", "show", at(g.names["both"])))

    def test_command(self):
        g = self.game()
        out = self.ok(g, "of both", "cpu")
        self.assertIn("%s-" % at(g.names["both"]), out)
        g.write("list.txt", out)
        self.ok(g, "0 instruction(s) differ", "cpu", "--against", "list.txt")
        why = self.ok(g, ": both", "cpu", "--why", at(g.names["both"]))
        self.assertIn("sa1  %s  constant at" % at(g.names["start2"]), why)
        self.assertRegex(why, r"main .* from jsl at %s" % at(g.names["high"])[:5])
        self.assertIn("2 operand(s) in 1 routine(s)", self.ok(g, "", "cpu", "--unclear"))

    def test_own_name(self):
        """A cell of code that both run is named for that code."""
        g = self.game()
        both = at(g.names["both"])
        g.write("db/global/ram.txt", "\n".join(RAM + ["7E:0020 1 workStep in=%s-%s" % (both, at(g.names["both"] + 2)), ""]))
        self.assertIn("lda z:workStep", self.source(g))

    def test_told(self):
        """A line in cpu.txt says what the way does not, and the code is followed from there."""
        g = self.game()
        n = g.names
        g.write("db/cpu.txt", "%s-%s main  # asked before\n" % (at(n["both"]), at(n["nmi2"])))
        self.ok(g, "changed:", "reloc")
        self.assertNotIn("cpu=both", g.read("db", "modules", "main", "context.auto.txt"))
        self.assertIn("lda z:ram_7E0020", self.source(g))
        g.write("db/cpu.txt", "%s sa1\nwindow SA1 1\n" % at(n["both"]))
        self.assertIn("window sa1|main $NN", g.run("lint")[1])

    def test_window(self):
        """Without a store in the way the block is that of the `window` line, of each processor its own."""
        g = self.game(SOURCE.replace("        sta a:$2225\n", "        .res 3, $EA\n").replace("        sta f:$002224\n", "        .res 4, $EA\n"))
        self.assertIn("sta a:$6004", self.source(g))
        g.write("db/cpu.txt", "window main $02\nwindow sa1 $01\n")
        self.ok(g, "changed:", "reloc")
        text = self.source(g)
        self.assertIn("sta a:$6000 | saveFirst &", text)
        self.assertIn("lda a:$6000 | saveSecond &", text)

    def test_jump_of_iram(self):
        """A program called through a `jml` that stands in RAM has D and the window of the place that calls it."""
        g = self.game(SOURCE.replace("        bra @loop\nboth:", """        phk
        pea .loword(back2-1)
place:  jml $000004
back2:  bra back2
prog:   lda $10
        lda a:$6004
        rtl
both:"""))
        n = g.names
        lines = SEEDS + ["seed %s m8 x16 t1 cpu=sa1" % at(n["prog"]), "seed %s m8 x16 t1 entry cpu=sa1" % at(n["back2"])]
        for more, want in (([], 1), (["ijump %s %s" % (at(n["place"]), at(n["prog"]))], 2)):
            g.write("db/seeds.txt", "\n".join(lines + more + [""]))
            self.ok(g, "code map", "trace")
            self.ok(g, "", "reloc")
            text = self.source(g)
            self.assertEqual(text.count("lda z:<sharedFlag"), want)
        self.assertEqual(text.count("saveSecond & $1FFF"), 2)

    def test_seed(self):
        """`cpu=` on the lines that say where code begins."""
        g = self.game()
        n = g.names
        self.assertIn("cpu=sa1", g.read("db", "modules", "main", "code.txt"))
        g.write("db/seeds.txt", "\n".join(SEEDS + ["seed %s m8 x16 t1 cpu=sa1" % at(n["back"]), "hook $3005 cpu=other", ""]))
        self.assertIn("cpu=sa1 or cpu=main", g.run("trace")[1])
        self.ok(g, "changed:", "reloc")
        self.assertRegex(self.ok(g, "", "cpu"), "%s-.* both  # seed" % at(n["back"]))


if __name__ == "__main__":
    unittest.main()
