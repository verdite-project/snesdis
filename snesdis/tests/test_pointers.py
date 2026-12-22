"""Pointers in code and data that reloc has to find, and the ones it must leave alone. Made-up games."""
import os
import re
import unittest

from snesdis.tests import test_packed, toyrom
from snesdis.tests.toyrom import at

SEEDS = ["seed 00:8000 m8 x8 t1 entry", "hook $0125 m8 x16"]
CALL = "        jsl f:far "


class Case(unittest.TestCase):
    def tearDown(self):
        if getattr(self, "g", None):
            self.g.close()

    def game(self, code="", seeds=(), data="", files={}, call="        jsr extra\n", hirom=None):
        """The toy game with a routine `extra` in bank 80 (A and X with 16 bits at its entry), and data in bank 82."""
        if hirom is None:
            source = toyrom.SOURCE.replace(CALL, "        rep #$30\n.a16\n" + call + "        sep #$20\n.a8\n" + CALL)
            source = source.replace("nmi:    rti", "nmi:    rti\n.a16\n.i16\n" + code + "\n.a8\n")
            source = source.replace('.segment "HEAD"', data + '\n.segment "HEAD"')
        else:
            source = hirom
        self.g = g = toyrom.Game(source=source, hirom=hirom is not None)
        self.n = g.names
        named = lambda s: re.sub(r"\{(\w+)\}", lambda m: at(self.n[m[1]]), s)
        g.write("db/seeds.txt", "\n".join(SEEDS[:1 if hirom else 2] + [named(s) for s in seeds]) + "\n")
        for rel, text in files.items():
            g.write(rel, named(text))
        self.ok("trace")
        return self.reloc()

    def ok(self, *args):
        code, out = self.g.run(*args)
        self.assertEqual(code, 0, out)
        return out

    def reloc(self):
        """-> {label or address: expression} of the operand lines."""
        self.said = self.ok("reloc")
        if not os.path.exists(os.path.join(self.g.root, "db", "modules", "main", "operands.auto.txt")):
            return {}
        text = self.g.read("db/modules/main/operands.auto.txt")
        return {m[1]: m[2] for m in re.finditer(r"(?m)^(\S+) (.*?)  # ", text)}

    def moved(self, *shifts):
        for i, shift in enumerate(shifts or ("rotate", "pad=16")):
            self.ok("build", "--build-dir", "build/s%d" % i, "--shift", shift)
        return self.ok("lint")


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class Lines(Case):
    CODE = """
extra:  pea .loword(inner-1)                        ; the RTS of `other` goes to a place inside it
        jmp other
other:  lda a:$0010
        beq inner
        inc a
inner:  sta a:$0012
        rts
"""

    def game(self, *a, **kw):
        # the pushed address is reached twice: once by the RTS, once by the branch
        return super().game(self.CODE, *a, **kw)

    def test_operand_names_a_local_label_of_another_routine(self):
        ops = self.game(files={"db/modules/main/labels.txt": "{inner} local inner\n{other} routine Test_Other\n{extra} routine Test_Extra\n"})
        self.assertEqual(ops[at(self.n["extra"])], ".loword(loc_%06X-1)" % self.n["inner"])
        self.assertIn("cannot be a cheap local", self.moved())
        src = self.g.read("build/s0/src/main/bank80.s")
        self.assertRegex(src, r"pea \.loword\(loc_%06X-1\)" % self.n["inner"])

    def test_a_generated_line_that_does_not_fit_is_an_error(self):
        self.game()
        path = "db/modules/main/operands.auto.txt"
        text = self.g.read(path)
        for new, why in ((".loword(sub_%06X)" % self.n["extra"], "but the ROM has"), (".loword(Nothing_Here)", "Nothing_Here")):
            with self.subTest(line=new):
                self.g.write(path, re.sub(r"(?m)^%s .*?  #" % at(self.n["extra"]), "%s %s  #" % (at(self.n["extra"]), new), text))
                for tool in (("lint",), ("build", "--build-dir", "build/x"), ("build", "--build-dir", "build/y", "--shift", "rotate")):
                    code, out = self.g.run(*tool)
                    self.assertEqual(code, 1, out)
                    self.assertRegex(out, r"error: generated operand line for %s does not fit.*%s.*stays a number" % (at(self.n["extra"]), why))

    def test_a_generated_line_without_an_instruction(self):
        self.game()
        path = "db/modules/main/operands.auto.txt"
        self.g.write(path, self.g.read(path) + "%s .loword(sub_%06X)  # old\n" % (at(self.n["extra"] + 1), self.n["extra"]))
        self.assertIn("no instruction with an operand starts there", self.ok("lint"))

    def test_a_ptrimm_line_without_effect_is_an_error(self):
        self.game(seeds=["ptrimm {other} bank=70"])             # save RAM
        self.assertIn("error: ptrimm %s: $700010 is not a ROM address with a label" % at(self.n["other"]), self.said)
        code, out = self.g.run("lint")
        self.assertEqual(code, 1, out)
        self.assertIn("error: ptrimm %s: the operand stays a number" % at(self.n["other"]), out)


# entries of 4 bytes: the address, its bank, a kind; the second one is empty, the third is reached through the bank that shows the upper half
BANKS = r"""
.p816
.smart -
.segment "B0"
reset:  sei
        clc
        xce
        jml main
main:   rep #$30
.a16
.i16
        ldx #$1FFF
        txs
@loop:  bra @loop
nmi:    rti
.segment "LOW1"
list:   .addr .loword(upper)
        .byte $81, 1
        .addr $0000
        .byte $00, 0
        .addr .loword(lower)
        .byte $C2, 1
        .res $40, $11
.segment "B1"
        .res $40, $22
upper:  .byte "UPPER HALF"
.segment "B2"
        .res $40, $33
lower:  .byte "LOWER HALF"
""" + toyrom.HIROM_HEAD


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class BankAt(Case):
    def test_banks_that_show_the_upper_half(self):
        self.game(hirom=BANKS, seeds=["ptrfield {list} ptr16 bankat=+2 stride=4 count=3"], files={"db/modules.txt": test_packed.MODULES})
        text = self.g.read("db/modules/data/data.auto.txt")
        n = self.n["list"]
        self.assertIn("%s +$2 ptr16 bank=81" % at(n), text)
        self.assertIn("%s +$2 ptr16 bank=C2" % at(n + 8), text)
        self.assertNotIn(at(n + 4), text)
        self.assertRegex(self.said, r"warning: 1 field\(s\) of the bankat= line are no ROM address and stay numbers \(first: %s\)" % at(n + 4))
        self.moved("rotate")


if __name__ == "__main__":
    unittest.main()
