"""--expand and --move: a file in a bank the original does not have. Made-up HiROM game."""
import unittest

from snesdis.tests import toyrom
from snesdis.tests.toyrom import at

# bank C1 holds two files of code that run in bank $81, and a third with their data; all in the upper half
SOURCE = r"""
.p816
.smart -
.segment "B0"                                       ; 80:8000
reset:  sei
        clc
        xce
        jsl f:far - $400000
        lda f:table - $400000
stop:   bra stop
nmi:    rti
.segment "B1"                                       ; C1:8000, code runs at 81:8000
far:    phk
        plb
        lda a:.loword(own)
        jsr inside
        jsr (.loword(jumps),x)
        lda f:own - $400000
        %s
        rtl
inside: lda #$02
        rts
jumps:  .addr .loword(inside), .loword(inside)
own:    .byte "OWN DATA"
other:  lda #$01
        rts
table:  .byte "TABLE"
.segment "B2"
low:    .byte "LOWER HALF"
""" + toyrom.HIROM_HEAD


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Move(unittest.TestCase):
    def prepare(self, extra="nop"):
        g = self.game = toyrom.Game(["seed 00:8000 m8 x8 t1 entry"], source=SOURCE % extra, hirom=True)
        self.addCleanup(g.close)
        n, cut = g.names, ["C1:%04X" % (g.names[k] & 0xFFFF) for k in ("other", "table")]
        g.write("db/modules.txt", toyrom.HIROM_MODULES.replace(
            "C1:8000-C2:0000 data data/high1.s run=81", "C1:8000-%s far far/one.s run=81\n%s-%s far far/two.s run=81\n%s-C2:0000 data data/three.s run=81" % (
                cut[0], *cut, cut[1])))
        g.write("db/modules/far/data.txt", "%s +8 bytes\n" % at(n["own"]))
        g.write("db/modules/far/labels.txt", "%s data Own\n%s routine Far_Start\n" % (at(n["own"]), at(n["far"])))
        g.write("db/modules/data/data.txt", "%s +5 bytes\nC2:0000 +10 bytes\n" % at(n["table"]))
        g.write("db/modules/data/labels.txt", "%s data Table\nC2:0000 data Low\n" % at(n["table"]))
        for cmd in ("trace", "reloc", "build"):
            code, out = g.run(cmd)
            self.assertEqual(code, 0, out)

    def move(self, *files, code=0, mod=False):
        args = ["--mod", "--assets", "."] if mod else ["--shift", "none"]
        got, out = self.game.run("build", "--build-dir", "build/x", "--map", *args, "--expand", "0x80000", *(w for f in files for w in ("--move", f)))
        self.assertEqual(got, code, out)
        if not code:
            with open(self.game.root + "/build/x/toy.sfc", "rb") as f:
                self.rom = f.read()
            self.names = {l.split()[2].lstrip("."): int(l.split()[1], 16) for l in self.game.read("build/x/toy.labels").splitlines()}
        return out

    def test_a_file_that_runs_in_a_mirror(self):
        for mod in (False, True):
            with self.subTest(mod=mod):
                self.prepare()
                self.move("far/one.s=C4", mod=mod)
                self.assertEqual((self.names["Far_Start"], len(self.rom)), (0x848000, 0x80000))
                self.assertEqual(self.rom[0x8003:0x8007], bytes.fromhex("22 00 80 84"))
                code = self.rom[0x48000:0x48100]
                own = 0x840000 | self.game.names["own"] & 0xFFFF
                self.assertEqual(code[own & 0x7FFF:][:8], b"OWN DATA")
                self.assertEqual(code[2:5], b"\xAD" + (own & 0xFFFF).to_bytes(2, "little"))
                self.assertEqual(code[11:15], b"\xAF" + own.to_bytes(3, "little"))
                self.assertEqual(self.names["Table"], 0x818003)             # what followed moved up

    def test_two_files_and_one_for_the_lower_half(self):
        self.prepare("jsr other")
        self.assertIn("data/bank2.s does not fit into bank $C4 any more: code that runs in bank $84 has only the upper half",
                      self.move("far/one.s=C4", "far/two.s=C4", "data/bank2.s=C4", code=1))                # it has 64 KB
        self.move("far/one.s=C4", "data/low0.s=C4", "far/two.s=C4")
        self.assertEqual(self.rom[:0x8000], b"\xFF" * 0x8000)
        self.assertEqual(self.rom[0x4800F:0x48012], b"\x20" + (0x8000 + self.game.names["other"] - self.game.names["far"]).to_bytes(2, "little"))

    def test_a_call_that_cannot_follow(self):
        """JSR stays in the bank of the code: the routine it calls has to move too."""
        self.prepare("jsr other")
        out = self.move("far/one.s=C4", code=1)
        self.assertRegex(out, r"the jump at C1:800F runs in bank \$84 now, and its target is in bank \$81")
        self.assertRegex(self.move("far/one.s=C4", code=1, mod=True), r"error: --move: .* its target is in bank \$81")
        self.assertRegex(self.move("far/two.s=C4", code=1), r"runs in bank \$81 now, and its target is in bank \$84")

    def test_data_that_stays_behind(self):
        self.prepare("lda a:.loword(table)")
        self.assertRegex(self.move("far/one.s=C4"), r"warning: .*reads 81:80\w\w, which did not move with it, in the data bank \$81[^\n]*\n(.*\n)*NOT PROVED: 1 place")

    def test_no_such_bank(self):
        self.prepare()
        self.assertIn("is not one the larger ROM adds", self.move("far/one.s=84", code=1))


if __name__ == "__main__":
    unittest.main()
