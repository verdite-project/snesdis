"""The SPC700 assembler and the generator of its source, on made-up programs."""
import os
import tempfile
import unittest

from snesdis.spc700 import asm, gensrc


class Folder(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name

    def assemble(self, text):
        path = os.path.join(self.dir, "t.s")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return asm.assemble(path)


class Assembler(Folder):
    def check(self, expr):
        try:
            self.assemble("N = 5\n.org $0300\nStart: nop\n.assert %s, \"no, not so\"\nEnd:\n" % expr)
        except asm.AsmError as e:
            self.assertIn("t.s:4: no, not so", str(e), expr)
            return False
        return True

    def test_compare(self):
        for expr in ("End <= $0301", "End = $301", "End-Start < 2", "End > Start", "N >= 5", "N+1 <> N", "(N = 5) + (N < 5) = 1",
                     "<End = 1", "End < <$05FF+Start", ">End = N-2", "1 << 3 = 8", "N"):
            self.assertTrue(self.check(expr), expr)
        for expr in ("End <= $0300", "End = $300", "End-Start < 1", "End > End", "N >= 6", "N <> 5", "<End = 2", "N - 5"):
            self.assertFalse(self.check(expr), expr)

    def test_compare_only_in_assert(self):
        for text in (".org $0300\n.byte 1 = 1\n", ".org $0300\nmov a, #2 < 3\n", ".org $0300\n.assert 1 < , \"x\"\n", ".org $0300\n.assert 1 = 1 = 1, \"x\"\n"):
            self.assertRaises(asm.AsmError, self.assemble, text)

    def test_org(self):
        image, org, syms, _l = self.assemble(".org $0300\nA: nop\n.org $0304\nB: ret\n.org $0308, $FF\nC: bra C\n.org $030A\nD:\n")
        self.assertEqual((image, org), (bytes.fromhex("00000000 6F FFFFFF 2FFE"), 0x300))
        self.assertEqual([syms[k] for k in "ABCD"], [0x300, 0x304, 0x308, 0x30A])
        for line, says in ((".org $0300", "lies before the current address \\$0301"), (".org", "needs an address"), (".org $400, 0, 0", "needs an address")):
            with self.assertRaisesRegex(asm.AsmError, "t.s:3: .*" + says):
                self.assemble(".org $0300\nnop\n%s\n" % line)


class Generator(Folder):
    SOURCE = """
.org $0300
Start:  mov a, $0321                    ; 0300
        mov $0FFF, a                    ; 0303
Patch:  mov x, #$00                     ; 0306
        mov a, !later+x                 ; 0308
        bne Start                       ; 030B
        ret                             ; 030D
        .res 3, $EA
Pitch:  .word $0300, $0308, $0312, $1234 ; 0311
        .res 8, $11
Free:   .byte 1, 2, 3, 4, 5, 6, 7       ; 0321
""".replace("!later", "Pitch-1")
    MAP = ["org 0300", "entry 0300", "label 0300 Start", "bytes 030E 3", "bytes 0319 8", "bytes 0321 7 Table"]

    def generate(self, *lines, source=SOURCE):
        image = self.assemble(source)[0]
        path = os.path.join(self.dir, "t.map")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(self.MAP + list(lines)) + "\n")
        out = os.path.join(self.dir, "src")
        gensrc.write(image, gensrc.Map(path), out)                      # assembles it again and compares
        with open(os.path.join(out, "code.s"), encoding="utf-8") as f:
            return f.read()

    def test_numbers(self):
        """A value that happens to equal an address of the program."""
        self.assertRegex(self.generate("words 0311 4 Pitch"), r"Pitch:\n +\.word Start, \$0308, \$0312, \$1234\n")
        self.assertRegex(self.generate("nums 0311 4 Pitch"), r"Pitch:\n +\.word \$0300, \$0308, \$0312, \$1234\n")

    def test_words_that_equal_a_local_label(self):
        """They are printed as numbers, so they do not count as references from another scope."""
        text = self.generate("words 0311 4 Pitch", "local 0308 fetch")
        self.assertIn(".word Start, $0308", text)
        self.assertIn("@fetch:", text)

    def test_operand_with_a_text(self):
        """The address behind an operand that has a text in the map is no reference."""
        text = self.generate("words 0311 4 Pitch")
        self.assertIn("data_030E+2+x", text)
        text = self.generate("words 0311 4 Pitch", "opnd 0308 0 Pitch-1")
        self.assertIn("mov a, Pitch-1+x", text)
        self.assertNotIn("data_030E", text)
        text = self.generate("words 0311 4", "opnd 0308 0 data_0311-1")        # an automatic name in the text is one
        self.assertIn("mov a, data_0311-1+x", text)

    def test_address_inside_an_instruction(self):
        """The program writes the operand of its own instruction."""
        own = self.SOURCE.replace("mov $0FFF, a ", "mov Patch+1, a ")
        self.assertRegex(self.generate("words 0311 4 Pitch", source=own), r"mov @loc_0306\+1, a\n@loc_0306:\n +mov x, #\$00")
        self.assertRegex(self.generate("words 0311 4 Pitch", "label 0306 Patch", source=own), r"mov Patch\+1, a\n\nPatch:\n")
        with self.assertRaisesRegex(gensrc.MapError, r"label Operand at 0307 is inside the instruction at 0306: .* NAME\+1"):
            self.generate("words 0311 4 Pitch", "label 0307 Operand", source=own)

    def test_label_inside_a_word(self):
        with self.assertRaisesRegex(gensrc.MapError, "label Odd at 0312 is inside a data word"):
            self.generate("words 0311 4 Pitch", "label 0312 Odd")


if __name__ == "__main__":
    unittest.main()
