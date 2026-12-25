"""Pointers that count 32 KB banks (`ptrfield ... ptr24 lin=BB`), pointers a codec writes, and data reached through a mirror
bank. Made-up HiROM games; no game's ROM is needed."""
import os
import re
import unittest
from unittest import mock

from snesdis.mapping import Mapping
from snesdis.model import packed, views
from snesdis.tests import toyrom
from snesdis.tests.toyrom import at

SOURCE = r"""
.p816
.smart -
.macro pk bank, target                              ; bank - $80 in units of 32 KB, the address without bit 15
        .faraddr ((bank - $80) << 15) | (.loword(target) & $7FFF)
.endmacro
.segment "B0"                                       ; C0:8000, runs in bank $80
reset:  sei
        clc
        xce
        jml main
main:   rep #$30
.a16
.i16
        ldx #$1FFF
        txs
        ldx #$0000
        lda f:pointers,x
        lda f:$C20000 + .loword(plain),x
@loop:  bra @loop
nmi:    rti

.segment "LOW1"                                     ; C1:0000
pointers:
        pk $81, upper
        pk $81, upper2+2
        pk $C1, lower
        pk $C2, edge
        .word $1234, $FEED
lower:  .byte "LOWER HALF"
        .res $100, $11

.segment "B1"                                       ; C1:8000, runs in bank $81
        .res $40, $22
upper:  .byte "UPPER HALF"
        .res $40, $33
upper2: .byte "XYSECOND"

.segment "B2"                                       ; C2:0000
plain:  .addr .loword(texts), .loword(texts)+4
        .res $100, $44
texts:  .byte "ONE", 0, "TWO", 0
        .res $8000 - 64 - (* - plain), $55
edge:   .byte "EDGE"
        .res $100, $66
beyond: .byte "BEYOND"

.segment "B3"                                       ; C3:0000: a codec's two ranges, in two files
table:  .addr .loword(first), .loword(first)
        pk $C3, first
first:  .byte "FIRST", 0
        .res $4000 - (* - table), $77
second: .byte "SECOND", 0
        .res $100, $88
""" + toyrom.HIROM_HEAD
SEEDS = ["seed 00:8000 m8 x8 t1 entry", "ptrfield C1:0000 ptr24 lin=80 count=4"]
MODULES = toyrom.HIROM_MODULES
for bank, cut in (("C1:0000-C1:8000 data data/low1.s", "C1:0010"), ("C1:8000-C2:0000 data data/high1.s run=81", "C1:8020"),
                  ("C2:0000-C3:0000 data data/bank2.s", "C2:0004"), ("C3:0000-C4:0000 data data/bank3.s", "C3:4000")):
    MODULES = MODULES.replace(bank, bank.replace(bank[8:15], cut) + "\n" + bank.replace(bank[:7], cut).replace(".s", "_2.s"))

# a codec whose files are patches: `<range> <offset> <hexadecimal bytes>`, or `<range> grow <bytes>`
CODEC = '''
import os, sys
rom = open("toy-original.sfc", "rb").read()
RANGES = {"table": (0x30000, 0x30017), "second": (0x34000, 0x34007), "texts": (%d, %d)}
data = {k: bytearray(rom[a:b]) for k, (a, b) in RANGES.items()}
edit = os.path.join(os.environ.get("TOY_ASSETS", ""), "edit.txt")
for line in open(edit) if os.path.isfile(edit) else ():
    name, where, what = line.split()
    if where == "grow":
        data[name] += bytes([0x99]) * int(what)
    else:
        b = bytes.fromhex(what)
        data[name][int(where):int(where) + len(b)] = b
os.makedirs(sys.argv[1] + "/assets/patch", exist_ok=True)
for k, v in data.items():
    open(sys.argv[1] + "/assets/patch/" + k + ".bin", "wb").write(v)
'''
PLUGIN = '''
from snesdis.codec import registry


class Patch(registry.Codecs):
    def pointer_fields(self, rom):
        return [(0xC30000, 0xC3000F, "table"), (0xC30002, 0xC3000F, "table"), (0xC30004, %s, "table", "%s")]


CODECS = Patch()
'''


def packed_game(seeds=(), modules=None, codec=False, target="0xC30007", form="ptr24 lin=80"):
    source = SOURCE
    g = toyrom.Game(SEEDS + list(seeds), source=source, hirom=True, profile='[plugins]\ncodecs = "plugin.py"\n' if codec else "")
    g.write("db/modules.txt", modules or MODULES)
    if codec:
        t = g.names["texts"] - 0xC00000
        g.write("codec.py", CODEC % (t, t + 8))
        g.write("plugin.py", PLUGIN.replace("C3000F", "C30007") % (target, form))
        g.write("db/assets/patch.txt", "!build {python} codec.py {build}\nC3:0000 C3:0017 {build}/assets/patch/table.bin label=Table\n"
                "C3:4000 C3:4007 {build}/assets/patch/second.bin label=Second\n%s +8 {build}/assets/patch/texts.bin label=Texts\n" % at(g.names["texts"]))
    return g


class Values(unittest.TestCase):
    def test_both_ways(self):
        for a24, base, v in ((0x868000, 0x86, 0), (0x86FFFF, 0x86, 0x7FFF), (0x879234, 0x86, 0x9234), (0xBF8001, 0x86, 0x1C8001),
                             (0xC00000, 0x86, 0x1D0000), (0xFF7FFF, 0x86, 0x3CFFFF), (0x068001, 0x05, 0x8001), (0xC41234, 0xC4, 0x1234)):
            self.assertEqual(packed.value(a24, base), v, hex(a24))
            self.assertEqual(packed.address(v, base), a24, hex(v))
        for v in range(0, 0x1000000, 0x1235):
            a = packed.address(v, 0x86)
            self.assertEqual(None if a is None else packed.value(a, 0x86), None if v >> 15 > 0xFF - 0x86 else v)

    def test_no_value(self):
        for a24 in (0x858000, 0x867FFF, 0xC08000, 0xFFFFFF, 0x1000000):
            self.assertIsNone(packed.value(a24, 0x86), hex(a24))

    def test_base_and_flags(self):
        for text, a24, bits, v in (("ptr24 base=D9 flags=$800000", 0xEC1234, 0x800000, 0x931234), ("ptr24 base=D9 flags=$800000", 0xD98000, 0, 0x008000),
                                   ("ptr24 lin=C0 flags=$800000", 0xC41234, 0x800000, 0x821234), ("ptr24 base=C0", 0xC41234, 0, 0x041234),
                                   ("ptr24 flags=$800000", 0x441234, 0x800000, 0xC41234)):
            self.assertEqual(packed.value(a24, text, bits), v, text)
            self.assertEqual(packed.address(v, text), a24, text)
            self.assertEqual("ptr24 " + packed.describe(packed.form(text)), text)
        self.assertIsNone(packed.value(0xD8FFFF, "ptr24 base=D9"))              # in front of the first bank
        self.assertIsNone(packed.value(0xC41234, "ptr24 flags=$800000"))        # the bank needs the bit
        self.assertEqual(packed.value(0x441234, "ptr24 flags=$800000", 0xFFFFFF), 0xC41234)     # only flags are taken from the bits
        for bad in ("ptr24 lin=80 base=80", "ptr16 base=80", "ptr24 bank=80", "ptr24 flags=800000", "ptr32", "ptr24 lin", "ptr24 base=1C0"):
            self.assertRaises(ValueError, packed.read, bad)

    def test_statement(self):
        self.assertEqual(packed.statement("A", 0x818000, 0xC18000, "ptr24 base=C0 flags=$800000", 0x818000), "bankptr A + $400000, $C0, $800000, $800000")
        self.assertEqual(packed.statement("A", 0xC18000, 0xC18000, "ptr24 base=C0"), "bankptr A, $C0")
        self.assertEqual(packed.statement("A", 0x868000, 0x868000, 0x86), "packedptr A, $86")
        self.assertEqual(packed.statement("A+2", 0xC68002, 0x868002, 0x86), "packedptr A+2 - $400000, $86")
        self.assertEqual(packed.statement("A", 0x068000, 0x868000, 0x86), "packedptr A + $800000, $86")
        self.assertIsNone(packed.statement("A", 0x868001, 0x868000, 0x86))


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Case(unittest.TestCase):
    def ok(self, want, name, *args, code=0):
        got, out = self.game.run(name, *args)
        self.assertEqual(got, code, out)
        self.assertRegex(out, want or ".")
        return out

    def prepare(self, **kw):
        self.game = packed_game(**kw)
        self.addCleanup(self.game.close)
        self.game.write("db/modules/data/data.txt", "".join("%s +$4 bytes\n" % at(self.game.names[n] & 0x3FFFFF | 0xC00000) for n in ("upper", "lower", "edge")))
        self.ok("", "trace")
        self.ok("changed:", "reloc")
        return self.game

    def rom(self, name):
        with open(os.path.join(self.game.root, "build", name, "toy.sfc"), "rb") as f:
            return f.read()

    def mod(self, edit, want, code=0, *args):
        self.game.write("edited/edit.txt", edit)
        return self.ok(want, "build", "--build-dir", "build/mod", "--mod", "--assets", "edited", *args, code=code)

    def named(self, rom, field, base=0x80):
        """The bytes a packed pointer at a file offset names, as the game would read them."""
        a = packed.address(int.from_bytes(rom[field:field + 3], "little"), base)
        self.assertFalse(a >> 16 < 0xC0 and a & 0xFFFF < 0x8000)
        return rom[a & 0x3FFFFF:]


class Fields(Case):
    def test_move(self):
        g = self.prepare()
        self.assertIn("C1:0000 +$C ptr24 lin=80  # ptrfield", g.read("db/modules/data/data.auto.txt"))
        self.ok("would change: nothing", "reloc", "--check")
        self.ok(r"lint: 0 error\(s\)", "lint")
        self.ok("MATCH: ", "build", "--build-dir", "build/x")
        src = g.read("build/x/src/data/low1.s")
        self.assertIn("packedptr data_C18040, $80", src)
        self.assertRegex(src, r"packedptr data_C1\w+(\+2)?, \$80\n")
        for spec in ("rotate", "pad=16,data=16"):
            with self.subTest(spec):
                out = self.ok("SHIFTED BUILD OK", "build", "--build-dir", "build/m", "--shift", spec)
                self.assertRegex(out, r"packed24 +4 +[1-4] +[1-4] ")
                rom = self.rom("m")
                table = rom.index(b"\x34\x12\xED\xFE") - 12
                self.assertNotEqual(rom[table:table + 12], g.rom[0x10000:0x1000C])
                for i, text in enumerate((b"UPPER HALF", b"SECOND", b"LOWER HALF", b"EDGE")):
                    self.assertTrue(self.named(rom, table + 3 * i).startswith(text), (spec, text))

    def test_a_place_the_form_cannot_name(self):
        """The file of the target may change its half of the bank: the link says so, in words."""
        self.prepare(modules=toyrom.HIROM_MODULES.replace(" run=81", ""))
        self.ok("MATCH: ", "build", "--build-dir", "build/x")
        out = self.ok("BUILD FAILED", "build", "--build-dir", "build/m", "--shift", "rotate,areas=BANK_C1", code=2)
        self.assertRegex(out, r"low1\.s.*counts 32 KB banks from \$80 and cannot name the place")

    def test_the_check_does_not_rely_on_the_source(self):
        """The static check computes the value itself, and has its own words for a place without one."""
        from types import SimpleNamespace
        from snesdis.build import shiftcheck
        for module in (packed, shiftcheck, views):          # not the map of the game the test runs in
            self.enterContext(mock.patch.object(module, "M", Mapping("hirom", 0x200000)))
        lay = SimpleNamespace(delta=lambda o, _site=None: self.delta)
        f = shiftcheck.Field(0, 0, 3, "packed24", 0x18040, 0x818040, (packed.Form(0x80), 0x8040))
        self.delta = 0x10
        self.assertEqual(shiftcheck.expected(f, lay), 0x8050)
        self.delta = -0x8000
        self.assertRegex(shiftcheck.expected(f, lay), "81:0040, which a pointer with lin=80 cannot name")
        f.part = packed.Form(0x80, False, 0x800000), 0x810040
        self.delta = 0
        self.assertEqual(shiftcheck.expected(f, lay), 0x818040)
        self.delta = 0x7F0000
        self.assertIsInstance(shiftcheck.expected(f, lay), str)

    def test_bad_lines(self):
        g = self.prepare()
        for line in ("ptrfield C1:0000 ptr16 lin=80", "ptrfield C1:0000 ptr24 lin=80 bank=81", "ptrfield C1:0000 ptr24 lin=80 bankat=+1",
                     "ptrfield C1:0000 ptr24 lin=180", "ptrfield C1:0000 ptr24 lin=x", "ptrfield C1:0000 ptr24 lin=80 base=80",
                     "ptrfield C1:0000 ptr16 flags=$8000", "ptrfield C1:0000 ptr24 flags=0", "ptrfield C1:0000 ptr24 flags=$1000000", "ptrfield C1:0000 ptr24 base=C0 bank=C1"):
            g.write("db/seeds.txt", SEEDS[0] + "\n" + line + "\n")
            self.assertIn("or ptr24 [end] [lin=BB|base=BB [org=$8000]]", self.ok("", "lint", code=1), line)
        g.write("db/seeds.txt", "\n".join(SEEDS) + "\n")
        g.write("db/modules/data/data.txt", "C1:0000 +$C ptr24 lin=80\n")
        self.ok("lin= belongs to a `ptrfield` line", "lint", code=1)

    def test_a_value_that_names_nothing(self):
        self.prepare(seeds=["ptrfield C1:000C ptr24 lin=F0"])
        self.ok(r"pointer fields C1:000C-C1:000F, lin=F0: 1 of them, the first at C1:000C, name nothing", "lint")


FLAGS = SOURCE.replace("pk $81, upper\n", ".faraddr $810000 | .loword(upper)\n").replace("pk $81, upper2+2\n", ".faraddr $010000 | .loword(upper2+2)\n").replace(
    "pk $C1, lower\n", ".faraddr $808000 | .loword(lower)\n").replace("pk $C2, edge\n", ".faraddr $010000 | .loword(edge)\n")


class Flags(Case):
    """The third byte is the bank minus $C0 with a flag in its high bit; then two that count 32 KB, with the same flag."""
    TEXTS = b"UPPER HALF", b"SECOND", b"LOWER HALF", b"EDGE"

    def prepare(self, **kw):
        with mock.patch.dict(globals(), SOURCE=FLAGS, SEEDS=[SEEDS[0], "ptrfield C1:0000 ptr24 base=C0 flags=$800000 count=2",
                                                             "ptrfield C1:0006 ptr24 lin=C0 flags=$800000 count=2"]):
            return super().prepare(**kw)

    def read(self, rom, at):
        """The game's own reading: -> (flag, the bytes there)"""
        for i in range(4):
            v = int.from_bytes(rom[at + 3 * i:at + 3 * i + 3], "little")
            a = v & 0x7FFFFF
            yield v >> 23, rom[a if i < 2 else (a >> 15 << 16) | a & 0x7FFF:]

    def test_move(self):
        g = self.prepare()
        text = g.read("db/modules/data/data.auto.txt")
        self.assertIn("C1:0000 +$6 ptr24 base=C0 flags=$800000  # ptrfield", text)
        self.assertIn("C1:0006 +$6 ptr24 lin=C0 flags=$800000  # ptrfield", text)
        self.ok("would change: nothing", "reloc", "--check")
        self.ok(r"lint: 0 error\(s\)", "lint")
        self.ok("MATCH: ", "build", "--build-dir", "build/x")
        src = g.read("build/x/src/data/low1.s")
        self.assertIn("bankptr data_C18040 + $400000, $C0, $800000, $800000", src)
        self.assertRegex(src, r"packedptr data_C1\w+, \$C0, \$800000, \$800000\n +packedptr data_C2\w+, \$C0, \$800000, \$000000\n")
        for spec in ("rotate", "pad=16,data=16"):
            with self.subTest(spec):
                self.assertRegex(self.ok("SHIFTED BUILD OK", "build", "--build-dir", "build/m", "--shift", spec), r"packed24 +4 +[1-4] +[1-4] ")
                rom = self.rom("m")
                table = rom.index(b"\x34\x12\xED\xFE") - 12
                self.assertNotEqual(rom[table:table + 12], g.rom[0x10000:0x1000C])
                got = list(self.read(rom, table))
                self.assertEqual([f for f, _b in got], [1, 0, 1, 0])
                for (_f, b), want in zip(got, self.TEXTS):
                    self.assertTrue(b.startswith(want), (spec, want))

    def test_an_address_that_needs_the_flag(self):
        """A mask over a bit the address has at its new place: the link refuses it."""
        g = self.prepare()
        g.write("db/seeds.txt", SEEDS[0] + "\nptrfield C1:0009 ptr24 lin=C0 flags=$000030\n")
        self.ok("", "reloc")
        self.ok("MATCH", "build", "--build-dir", "build/x")
        out = self.ok("BUILD FAILED", "build", "--build-dir", "build/m", "--shift", "pad=16,data=16", code=2)
        self.assertRegex(out, r"low1\.s.*needs a bit of its flags, \$000030: it cannot name the place")


class CodecPointers(Case):
    def test_a_label_only_the_edit_names(self):
        """The edited table points into another file at a range nothing pointed at before."""
        g = self.prepare(codec=True)
        self.ok("MATCH: ", "build", "--build-dir", "build/x")
        self.assertNotIn("Second", g.read("build/x/src/data/bank3.s"))
        self.mod("table 2 0040\n", "MOD BUILD OK")
        self.assertEqual(self.rom("mod")[0x30000:0x30004], b"\x07\x00\x00\x40")
        self.assertRegex(g.read("build/mod/src/data/bank3.s"), r"\.addr \.loword\(Second\)")

    def test_a_file_edge_inside_a_range(self):
        """An edge in db/modules.txt that cuts a codec range takes the range out of the source: never without an error."""
        self.prepare(codec=True, modules=MODULES.replace("C3:4000", "C3:4004"))
        self.ok(r"error: asset C3:4000-C3:4007 crosses a source-file boundary", "lint", code=1)
        self.ok(r"error\(s\) above", "build", "--build-dir", "build/x", "--strict-assets", code=1)

    def test_packed(self):
        g = self.prepare(codec=True)
        self.assertIn("C3:0004 +$3 ptr24 lin=80  # table", g.read("db/modules/data/data.auto.txt"))
        v = packed.value(0xC34000, 0x80)
        self.mod("table 4 %s\nsecond grow 5\n" % v.to_bytes(3, "little").hex(), "MOD BUILD OK")
        self.assertTrue(self.named(self.rom("mod"), 0x30004).startswith(b"SECOND\0\x99"))
        self.assertIn("packedptr Second, $80", g.read("build/mod/src/data/bank3.s"))
        # a place outside every codec range
        v = packed.value(g.names["upper"] - 0x400000, 0x80)
        self.mod("table 4 %s\n" % v.to_bytes(3, "little").hex(), "MOD BUILD OK")
        self.assertTrue(self.named(self.rom("mod"), 0x30004).startswith(b"UPPER"))
        self.mod("table 4 0000F0\n", r"error: Table .* the edited pointer at C3:0004, \$F00000, names nothing in the ROM", 1)

    def test_growth_over_the_middle_of_the_bank(self):
        self.prepare(codec=True)
        self.mod("texts grow 48\n", "MOD BUILD OK")
        self.assertTrue(self.named(self.rom("mod"), 0x10009).startswith(b"EDGE"))
        self.mod("texts grow 64\n", r"low1\.s.*cannot name the place", 2)

    def test_a_flag(self):
        """The codec's table holds a flag beside the address: an edit may change either, or both."""
        for form, base in (("ptr24 lin=80 flags=$800000", None), ("ptr24 base=80 flags=$800000", 0xC30007)):
            with self.subTest(form):
                source = SOURCE if base is None else SOURCE.replace("        pk $C3, first\n", "        .faraddr $430000 | .loword(first)\n")
                with mock.patch.dict(globals(), SOURCE=source):
                    g = self.prepare(codec=True, form=form)
                word = "packedptr" if base is None else "bankptr"
                self.assertIn("C3:0004 +$3 %s  # table" % form, g.read("db/modules/data/data.auto.txt"))
                for bits in (0, 0x800000):
                    v = packed.value(0xC34000, form, bits)
                    self.mod("table 4 %s\nsecond grow 5\ntexts grow 3\n" % v.to_bytes(3, "little").hex(), "MOD BUILD OK")
                    self.assertIn("%s Second, $80, $800000, $%06X" % (word, bits), g.read("build/mod/src/data/bank3.s"))
                    new = int.from_bytes(self.rom("mod")[0x30004:0x30007], "little")
                    self.assertEqual(new & 0x800000, bits)
                    self.assertTrue(self.rom("mod")[packed.address(new, form) & 0x3FFFFF:].startswith(b"SECOND\0\x99"))
                # the flag alone
                v = packed.value(0xC30007, form, 0x800000)
                self.mod("table 4 %s\n" % v.to_bytes(3, "little").hex(), "MOD BUILD OK")
                self.assertEqual(self.rom("mod")[0x30004:0x30007], v.to_bytes(3, "little"))

    def test_wrong_reports(self):
        self.game = packed_game(codec=True, target="0xC30008")
        self.addCleanup(self.game.close)
        self.ok("", "trace")
        self.ok(r"C3:0004 \(table\): the ROM holds \$218007 there, which as ptr24 lin=80 is not C3:0008", "reloc", code=1)
        self.game.write("plugin.py", PLUGIN % ("0xC30007", "ptr24 lim=80"))
        self.ok("unknown form 'ptr24 lim=80'", "reloc", code=1)


MIRROR = SOURCE[:SOURCE.index("main:   rep")] + r"""main:   rep #$30
.a16
.i16
        ldx #$0000
        lda f:$820000 + .loword(high),x
@loop:  bra @loop
nmi:    rti
.segment "B1"
        .faraddr $820000 + .loword(high2)
        .addr .loword(high3)
        .faraddr whole
.segment "B2"
low:    .res $8100, $44
high:   .byte "HIGH"
        .res $100, $55
high2:  .byte "SECOND"
        .res $100, $66
high3:  .byte "THIRD"
.segment "B3"
        .res $9000, $77
whole:  .byte "WHOLE"
""" + toyrom.HIROM_HEAD


class Mirror(Case):
    """Data in the upper half of a bank, read through bank $82, which shows nothing else of it."""
    BANK2 = "C2:0000-C3:0000 data data/bank2.s"

    def lint(self, *files):
        seeds = ["seed 00:8000 m8 x8 t1 entry", "ptrfield C1:8000 ptr24", "ptrfield C1:8003 ptr16 bank=82", "ptrfield C1:8005 ptr24"]
        self.game = g = toyrom.Game(seeds, source=MIRROR, hirom=True)
        self.addCleanup(g.close)
        g.write("db/modules.txt", toyrom.HIROM_MODULES.replace(self.BANK2, "\n".join(files)))
        self.ok("", "trace")
        self.ok("", "reloc")
        return [line for line in self.ok(r"lint: 0 error\(s\)", "lint").splitlines() if "has no run=" in line]

    def test_warning(self):
        found = self.lint("C2:0000-C2:7000 data data/bank2.s", "C2:7000-C3:0000 data data/bank2_2.s")
        self.assertEqual(len(found), 1, found)                              # and none for C3, reached through $C3
        self.assertRegex(found[0], r"modules\.txt:\d+: warning: data/bank2_2\.s has no run=, and 3 address\(es\) .* bank \$82, .*"
                                   r"first: C2:8100, from C0:80.*cut the file at C2:8000 and give the upper part run=82")
        # what the warning is about: every check of the moved ROM is content, and bank $82 does not show the data
        self.ok("SHIFTED BUILD OK", "build", "--build-dir", "build/r", "--shift", "rotate,areas=BANK_C2")
        self.assertLess(int.from_bytes(self.rom("r")[0x18000:0x18003], "little"), 0x828000)

    def test_a_file_of_the_upper_half(self):
        found = self.lint("C2:0000-C2:8000 data data/bank2.s", "C2:8000-C3:0000 data data/bank2_2.s")
        self.assertEqual(len(found), 1, found)
        self.assertTrue(found[0].endswith("; give it run=82"), found)

    def test_no_warning(self):
        self.assertEqual(self.lint("C2:0000-C2:8000 data data/bank2.s", "C2:8000-C3:0000 data data/bank2_2.s run=82"), [])
        self.assertEqual(self.lint("C2:0000-C2:8000 data data/bank2.s", "C2:8000-C3:0000 data data/bank2_2.s fixed"), [])


if __name__ == "__main__":
    unittest.main()
