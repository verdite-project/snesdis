"""How the source writes an operand whose index register holds the address of a record. Made-up LoROM game."""
import os
import re
import unittest

from snesdis.emu.wramptr import ShiftMap
from snesdis.tests import toyrom
from snesdis.tests.test_sa1_views import SEEDS, VECTORS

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
class Listing(unittest.TestCase):
    """show.py on a range: code, the data in it, the code behind, and the next file."""

    @classmethod
    def setUpClass(cls):
        source = toyrom.SOURCE.replace("nmi:    rti", """nmi:    rti
more:   lda #$05
        rts
table:  .byte $AA, $BB, $CC, $DD
after:  lda #$07
        rts
""").replace("        jsl f:far ", "        jsr more\n        jsr after\n        jsl f:far ")
        cls.g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry", "hook $0125 m8 x16"], source=source)
        cls.n = cls.g.names
        assert cls.g.run("trace")[0] == 0

    @classmethod
    def tearDownClass(cls):
        cls.g.close()

    def show(self, *args, code=0):
        got, out = self.g.run("show", *args)
        self.assertEqual(got, code, out)
        return out

    def test_a_range(self):
        at = lambda name, n=0: toyrom.at(self.n[name] + n)
        for args in (("%s-%s" % (at("more"), at("after", 3)),), (at("more"), "+$A"), (at("more"), "+10")):
            out = self.show(*args)
            self.assertRegex(out, r"(?s)lda #\$05.*rts.*\$AA, \$BB, \$CC, \$DD.*lda #\$07.*rts")
            self.assertEqual(out.count("rts"), 2)
        self.assertNotIn("lda #$07", self.show(at("more"), "+7"))

    def test_the_next_file(self):
        self.assertEqual(len(re.findall("(?m)^; .* file ", self.show("80:FFF0-81:8008"))), 2)
        self.assertIn("... (", self.show("80:8000-81:8008", "-n", "5"))
        self.show("83:FFF0-83:FFFF")

    def test_a_routine_in_front_of_data(self):
        out = self.show(toyrom.at(self.n["more"]))
        self.assertNotIn("$BB", out)
        self.assertRegex(out, r"ends here: data at %s \(a range shows both: python tools/show.py %s-" % (toyrom.at(self.n["table"]), toyrom.at(self.n["more"])))
        self.assertRegex(self.show(toyrom.at(self.n["table"])), r"ends here: code at %s" % toyrom.at(self.n["after"]))

    def test_no_range(self):
        self.assertIn("no range of the ROM", self.show("80:8000", "12", code=1))
        self.assertIn("cannot resolve", self.show("80:8010-80:8000", code=1))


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


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Sa1(unittest.TestCase):
    """What a cartridge with an SA-1 adds: records in bank $40, and program at the start of a bank."""

    def test_records_in_bw_ram_and_a_jump_with_the_whole_address_in_x(self):
        source = toyrom.SA1_SOURCE.replace("high:   lda #$01\n", """high:   lda #$01
        rep #$10
.i16
        ldx a:$0100
first:  lda f:$400012,x
        lda f:$410012,x
        lda f:$400014,x
last:   jsl far
""") + """
.segment "B1"                                       ; C1:0000
near:   rtl
two:    rtl
far:    ldx #.loword(table) + 2
jump:   jmp ($0000,x)
table:  .addr .loword(near), .loword(two)
        .res $100, $11
"""
        g = toyrom.Game(SEEDS, (), source, mode="sa1", files={"db/modules/main/data.txt": VECTORS})
        self.addCleanup(g.close)
        n = {k: toyrom.at(v) for k, v in g.names.items()}
        g.write("db/modules/main/structs.txt", STRUCTS)
        g.write("db/modules/main/context.txt", "%s-%s X=Record\n" % (n["first"], n["last"]))
        with open(os.path.join(g.root, "db", "seeds.txt"), "a", encoding="utf-8") as f:
            f.write("tablelen %s 0\ncodetable %s +4 m8 x16 site=%s\nptrimm %s bank=C1\n" % (n["jump"], n["table"], n["jump"], n["far"]))
        for args in (("trace",), ("reloc",), ("build", "--build-dir", "build/s", "--shift", "pad=16,data=16"), ("build", "--build-dir", "build/m", "--shift", "shuffle=1")):
            code, out = g.run(*args)
            self.assertEqual(code, 0, out)
        start = g.names["near"] & 0x3FFFFF
        # what lies at the start of the bank has moved, and the jump stays as it is
        self.assertNotEqual(ShiftMap(os.path.join(g.root, "build", "m", "shift-map.tsv")).off(start), start)
        text = g.read("build", "s", "src", "main", "high0.s")
        for line in ("lda f:$400000+Record::width,x", "lda f:$410012,x", "lda f:$400014,x"):
            self.assertIn(line, text)
        self.assertIn("jmp ($0000,x)", g.read("build", "s", "src", "data", "bank1.s"))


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
