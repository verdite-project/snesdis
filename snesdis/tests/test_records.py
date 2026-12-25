"""How the source writes an operand whose index register holds the address of a record. Made-up LoROM game."""
import os
import unittest

from snesdis.tests import toyrom

SOURCE = toyrom.SOURCE.replace("""near:   lda f:blob+1
""", """near:   lda f:blob+1
        phx
        rep #$10
.i16
first:  ldx #$0120
        lda f:$7E0045,x
        lda a:$0012,x
        lda a:$0014,x
        lda f:$7E0014,x
        lda a:$0092,x
        lda f:$7F0012,x
        lda f:$7F0004,x
last:   plx
        nop
        rts
bare:   ldx #$0120
        lda a:$0004,x
        lda a:$0014,x
        rts
""").replace("        jsr near\n", "        jsr near\n        jsr bare\n")
STRUCTS = "struct Record size=$80\n  $12 2 width\n  $45 1 kind\nend\n"
RAM = ("7E:0004 2 cellA", "7E:0014 2 cellB", "7E:0092 2 cellC", "7F:0000 100 bigTable")


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Records(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.game = g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry", "hook $0125 m8 x16"], RAM, SOURCE)
        g.write("db/modules/far/structs.txt", STRUCTS)
        g.write("db/modules/far/context.txt", "%s-%s X=Record\n" % tuple(toyrom.at(g.names[n]) for n in ("first", "last")))
        cls.out = "".join(g.run(*c)[1] for c in (("trace",), ("reloc",), ("build", "--build-dir", "build/x")))
        cls.text = ""
        if os.path.isdir(os.path.join(g.root, "build", "x", "src")):
            cls.text = g.read("build", "x", "src", "far", "bank81.s")

    @classmethod
    def tearDownClass(cls):
        cls.game.close()

    def test_the_build_is_sound(self):
        self.assertIn("MATCH", self.out)

    def test_a_long_operand_names_the_field(self):
        self.assertIn("lda f:$7E0000+Record::kind,x", self.text, self.out)
        self.assertIn("lda a:Record::width,x", self.text)

    def test_a_place_without_a_field_is_a_number(self):
        self.assertEqual(self.text.count("lda a:$0014,x"), 2, self.text)
        self.assertIn("lda f:$7E0014,x", self.text)
        self.assertNotIn("cellB", self.text)

    def test_behind_the_record_the_name_stays(self):
        self.assertIn("lda a:cellC,x", self.text)

    def test_a_table_at_the_start_of_bank_7f(self):
        self.assertIn("lda f:bigTable+18,x", self.text)
        self.assertIn("lda f:bigTable+4,x", self.text)

    def test_a_displacement_is_a_number(self):
        """The register holds an address: no line says so, but the operand is below $10, and the next one belongs to it."""
        self.assertIn("lda a:$0004,x", self.text)
        self.assertNotIn("cellA", self.text)


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class InRom(unittest.TestCase):
    """The data bank is a ROM bank of 64 KB, so that `lda a:$0012,x` could be an address of it."""

    def test_a_field_is_no_address(self):
        source = SOURCE_HIROM
        g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry"], (), source, hirom=True)
        self.addCleanup(g.close)
        g.write("db/modules/main/structs.txt", STRUCTS)
        first, last = (toyrom.at(g.names[n]) for n in ("first", "last"))
        g.write("db/modules/main/context.txt", "%s-%s X=Record DB=$C2\n" % (first, last))
        g.write("db/modules/data/data.txt", "C2:0000 +$10 bytes\nC2:0010 +$20 bytes\n")
        for args in (("trace",), ("reloc",), ("build", "--build-dir", "build/s", "--shift", "pad=16,data=16")):
            code, out = g.run(*args)
            self.assertEqual(code, 0, out)
        text = g.read("build", "s", "src", "main", "high0.s")
        self.assertIn("lda a:Record::width,x", text)
        self.assertIn("lda a:Record::kind,x", text)
        self.assertNotIn("lda a:$0014,x", text)             # no field: a place in the bank, as before


SOURCE_HIROM = r"""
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
        phb
        pea $C2C2
        plb
        plb
        ldy #$0002
        ldx a:$0100,y
first:  lda a:$0012,x
        lda a:$0045,x
        lda a:$0014,x
last:   plb
@loop:  bra @loop
nmi:    rti
.segment "LOW1"
        .res $100, $11
.segment "B1"
        .res $100, $22
.segment "B2"
        .res $100, $44
        .addr .loword(record), .loword(record)
record: .res $80, $33
.segment "B3"
        .res $100, $88
""" + toyrom.HIROM_HEAD


if __name__ == "__main__":
    unittest.main()
