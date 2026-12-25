"""A made-up LoROM game (toyrom.py) through the whole chain: trace, relocation, generated source, link,
shifted builds, an expanded ROM, a packed program that runs from RAM. No game's ROM is needed."""
import os
import sys
import unittest

from snesdis.tests import toyrom
from snesdis.tests.toyrom import at

SEEDS = ["seed 00:8000 m8 x8 t1 entry", "hook $0125 m8 x16"]
RAM = ["70:0010 1 saveCounter"]
SHIFTS = ["rotate", "pad=16", "data=16,pad=16"]

# programs that run from RAM: a length byte, then the program with every bit inverted
PACKING = """
class Inverted:
    fill = 0

    @staticmethod
    def unpack(data, off):
        n = data[off]
        return bytes(b ^ 0xFF for b in data[off + 1:off + 1 + n]), n + 1

    @staticmethod
    def pack(data):
        return bytes([len(data)]) + bytes(b ^ 0xFF for b in data)


PACKINGS = {"inverted": Inverted}
"""


# a codec that says where one address in the program is: the three bytes at its place 13, taken from the packed bytes
CODECS = """
from snesdis.codec import registry


class Codecs(registry.Codecs):
    def pointer_fields(self, rom):
        return [(0x7E200D, int.from_bytes(bytes(b ^ 0xFF for b in rom[0x1800E:0x18011]), "little"), "an address", "ptr24")]


CODECS = Codecs()
"""


# a packing whose programs an asset tree may change: tree/program.txt holds the bytes that come in the place of the two $1A
EDITED = PACKING.replace("""        return bytes([len(data)]) + bytes(b ^ 0xFF for b in data)
""", """        data = Inverted.contents(data)
        return bytes([len(data)]) + bytes(b ^ 0xFF for b in data)

    @staticmethod
    def contents(data):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tree", "program.txt")
        return data if "--mod" not in sys.argv or not os.path.exists(path) else data[:4] + bytes.fromhex(open(path).read()) + data[6:]
""").replace("class Inverted", "import os\nimport sys\n\n\nclass Inverted", 1)
# its codec knows how long the packed program will be, or says the old length (tree/size.txt)
SIZES = """
import os, sys
size = os.path.join(os.environ["TOY_ASSETS"], "size.txt")
os.makedirs(sys.argv[1] + "/assets/packed", exist_ok=True)
data = open("toy-original.sfc", "rb").read()[0x18000:0x18008]
open(sys.argv[1] + "/assets/packed/program.bin", "wb").write((data + bytes(99))[:int(open(size).read()) if os.path.exists(size) else 8])
"""


def packed_source():
    """The game with a packed program in bank 83 that main calls at 7E:2000."""
    program = """
.segment "B3"
packed: .byte 7, $AF ^ $FF, <~(.loword(wordsA)), <~(.hibyte(.loword(wordsA))), <~(^wordsA), $1A ^ $FF, $1A ^ $FF, $6B ^ $FF
"""
    return toyrom.SOURCE.replace("        jsl f:far", "        jsl $7E2000\n        jsl f:far") + program


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class LoRom(unittest.TestCase):
    def setUp(self):
        self.game = None

    def tearDown(self):
        if self.game:
            self.game.close()

    def ok(self, text, script, *args):
        code, out = self.game.run(script, *args)
        self.assertEqual(code, 0, out)
        self.assertIn(text, out)
        return out

    def build(self, name, text, *args):
        folder = os.path.join(self.game.root, "build", name)
        out = self.ok(text, "build", "--build-dir", folder, *args)
        with open(os.path.join(folder, "toy.sfc"), "rb") as f:
            rom = f.read()
        labels = {}
        with open(os.path.join(folder, "toy.labels"), encoding="utf-8") as f:
            for line in f:
                t = line.split()
                labels[t[2].lstrip(".")] = int(t[1], 16)
        return rom, labels, out

    def prepare(self, **kw):
        g = self.game = toyrom.Game(SEEDS + kw.pop("seeds", []), RAM, **kw)
        longs = g.names["longs"]
        g.write("db/modules/data/data.txt", "%s +$9 ptr24\n" % at(longs))
        g.write("db/modules/far/labels.txt", "%s routine Far_Handler\n" % at(g.names["handler"]))
        g.write("db/modules/data/labels.txt", "%s data Blob\n%s data Middle\n" % (
            at(g.names["blob"]), at(longs + 4)))
        self.ok("operand-width conflicts 0", "trace")
        self.ok("changed:", "reloc")
        self.ok("code map unchanged", "trace", "--check")
        self.ok("would change: nothing", "reloc", "--check")
        return g

    def test_whole_chain(self):
        g = self.prepare()
        far = g.read("db/modules/far/code.txt")
        self.assertIn("code 81:8000-", far)
        self.assertIn(at(g.names["handler"]), g.read("db/modules/main/code.txt"))     # found through the hook
        main = g.read("db/modules/main/code.txt")
        self.assertIn("-%s m16 x16" % at(g.names["three"] + 1), main)                  # ends at the trap
        rom, _labels, _out = self.build("same", "MATCH", "--write-src", "--map")
        self.assertEqual(rom, g.rom)
        self.assertIn("saveCounter", g.read("src", "main", "bank80.s"))
        self.assertIn("#.loword(Blob)", g.read("src", "far", "bank81.s"))
        self.assertIn("#^Blob", g.read("src", "far", "bank81.s"))
        self.ok("lint: 0 error(s)", "lint")
        # a label inside a pointer: exported, so defined
        data = g.read("src", "data", "bank82.s")
        self.assertRegex(data, r"\.export .*Middle\b")
        self.assertRegex(data, r"(?m)^ *Middle\b")

    def test_shifted(self):
        g = self.prepare()
        for spec in SHIFTS:
            with self.subTest(spec):
                name = spec.replace("=", "").replace(",", "_")
                rom, labels, _out = self.build(name, "SHIFTED BUILD OK", "--shift", spec, "--map")
                self.assertNotEqual(rom, g.rom)
                blob = labels["Blob"]
                far = 0x8000 + (labels["sub_818000"] & 0x7FFF)
                code = rom[far:far + 16]
                self.assertEqual(code[3:6], bytes([0xA9, blob & 0xFF, blob >> 8 & 0xFF]))
                self.assertEqual(code[10:12], bytes([0xA9, blob >> 16]))
                where = (blob >> 16 & 0x7F) * 0x8000 + (blob & 0x7FFF)
                self.assertEqual(rom[where:where + 12], b"MADE UP DATA")

    def test_unit_at_the_end_of_a_bank_is_not_free_space(self):
        """A table that ends in filler bytes looks like the free end of its bank; a `unit` line says that it is a table."""
        g = self.prepare(seeds=["unit 82:FF00-83:8000"])
        _rom, _labels, out = self.build("pad", "SHIFTED BUILD OK", "--shift", "pad=16,data=16")
        with open(os.path.join(g.root, "build", "pad", "shift-report.txt"), encoding="utf-8") as f:
            self.assertRegex(f.read(), r"BANK_82 +no room")
        with open(os.path.join(g.root, "build", "pad", "shift-map.tsv"), encoding="utf-8") as f:
            self.assertRegex(f.read(), r"(?m)^82:8000\t83:0000\t828000$")
        self.assertNotIn("nothing moved", out)

    def test_start_and_length_of_a_unit(self):
        """`unit <start> +<n>` is a range as in every other line, not its first byte; more words behind it are an error."""
        g = self.prepare(seeds=["unit 82:FF00 +$100"])
        self.build("pad", "SHIFTED BUILD OK", "--shift", "pad=16,data=16")
        with open(os.path.join(g.root, "build", "pad", "shift-report.txt"), encoding="utf-8") as f:
            self.assertRegex(f.read(), r"BANK_82 +no room")
        for line in ("unit 82:FF00 $100", "filler 82:FF00 +$80 +$80", "unit"):
            g.write("db/seeds.txt", "\n".join([*SEEDS, line, ""]))
            code, out = g.run("lint")
            self.assertNotEqual(code, 0)
            self.assertIn("want: %s <range>" % line.split()[0], out)

    def test_a_pointer_line_without_effect_is_said(self):
        """A pointer inside bytes typed as numbers stays a number, right in its place and wrong when it moves: lint names both
        lines, and no build passes."""
        g = self.prepare(seeds=["ptrfield 82:8004 ptr16 bank=82"])
        self.assertNotIn("has no effect", g.run("lint")[1])
        for typed in ("82:8000-82:8010 bytes", "82:8004 +2 words cols=1"):
            g.write("db/modules/data/data.txt", typed + "\n")
            code, out = g.run("lint")
            self.assertEqual(code, 1, out)
            self.assertRegex(out, r"db/seeds\.txt:\d+: error: ptrfield 82:8004 has no effect: data\.txt:1 types")
            for args in ((), ("--shift", "rotate")):
                code, out = g.run("build", "--build-dir", "build/dead", *args)
                self.assertEqual(code, 1, out)
                self.assertIn("NOT OK", out)

    def test_nothing_moved_is_said(self):
        self.prepare()
        self.build("none", "WARNING: nothing moved", "--shift", "none")

    def test_expanded(self):
        g = self.prepare()
        rom, labels, _out = self.build("large", "SHIFTED BUILD OK", "--shift", "none", "--move", "data/bank82.s=84", "--map")
        self.assertEqual(len(rom), 0x40000)
        self.assertEqual(rom[0x7FD7], 8)
        self.assertEqual((sum(rom) & 0xFFFF), int.from_bytes(rom[0x7FDE:0x7FE0], "little"))
        self.assertEqual(labels["Blob"] >> 16, 0x84)
        self.assertEqual(rom[0x20000 + (labels["Blob"] & 0x7FFF):][:12], b"MADE UP DATA")
        code, out = g.run("build", "--build-dir", os.path.join(g.root, "build", "no"), "--shift", "none",
                          "--move", "data/bank82.s=81")
        self.assertNotEqual(code, 0, out)

    def test_packed_program(self):
        g = self.prepare(source=packed_source(), seeds=["overlay 7E:2000 inverted 83:8000"],
                         profile='[plugins]\noverlays = "packing.py"\n', modules="7E:2000-7E:2007 ram ram/program.s image=ram\n",
                         files={"packing.py": PACKING,
                                "db/assets/packed.txt": "83:8000 83:8008 {build}/assets/packed/program.bin label=Program_Packed\n"})
        self.assertIn("code 7E:2000-7E:2007", g.read("db/modules/ram/code.txt"))
        rom, _labels, _out = self.build("same", "MATCH", "--map")
        self.assertEqual(rom, g.rom)
        for spec in SHIFTS[1:]:                     # the data the program reads moves, so its packed bytes change
            with self.subTest(spec):
                rom, _labels, _out = self.build("s" + spec[:3], "SHIFTED BUILD OK", "--shift", spec, "--map")
                slot = rom.index(bytes([7, 0xAF ^ 0xFF]), 0x18000)
                program = bytes(b ^ 0xFF for b in rom[slot + 1:slot + 8])
                target = int.from_bytes(program[1:4], "little")
                self.assertEqual(program[0], 0xAF)
                self.assertEqual(rom[(target >> 16 & 0x7F) * 0x8000 + (target & 0x7FFF):][:4], b"\x34\x12\x78\x56")
                self.assertNotEqual(program[1:4], g.rom[0x18002:0x18005])
        # packed again it takes two bytes more: too much for its slot, but not with --mod
        g.write("packing.py", PACKING.replace("for b in data)\n\n", "for b in data) + bytes(0 if data[1:4] == %r else 2)\n\n" % bytes(
            b ^ 0xFF for b in g.rom[0x18002:0x18005])))
        g.write("tree/none.txt", "")
        code, out = g.run("build", "--build-dir", "build/no", "--shift", "rotate")
        self.assertEqual(code, 2, out)
        self.assertIn("packs to 10 bytes; its slot holds 8", out)
        rom, _labels, out = self.build("grown", "SHIFTED BUILD OK", "--shift", "rotate", "--mod", "--assets", "tree", "--map")
        self.assertIn("(8 of 10 bytes) decodes to the linked image", out)
        self.assertIn(bytes([7, 0xAF ^ 0xFF]), rom)

    def test_addresses_in_the_data_of_a_packed_program(self):
        """`ptrfield` lines and the pointer fields of a codec name unpacked bytes; their addresses follow in the packed ones."""
        word, bank = "<~(.loword(wordsA)), <~(.hibyte(.loword(wordsA)))", "<~(^wordsA)"
        source = packed_source().replace("packed: .byte 7,", "packed: .byte 17,") + "    .byte %s\n" % ", ".join([word, bank, word, bank, word, bank, "$FF"])
        source = source.replace(", $FF\n", ", $FE\n")
        g = self.prepare(source=source, seeds=["overlay 7E:2000 inverted 83:8000", "ptrfield 7E:2007 ptr16 bankat=+2", "ptrfield 7E:200A ptr24"],
                         profile='[plugins]\noverlays = "packing.py"\ncodecs = "codecs.py"\n', modules="7E:2000-7E:2011 ram ram/program.s image=ram\n",
                         files={"packing.py": PACKING, "codecs.py": CODECS,
                                "db/assets/packed.txt": "83:8000 83:8012 {build}/assets/packed/program.bin label=Program_Packed\n"})
        fields = g.read("db/modules/ram/data.auto.txt")
        for line in ("7E:2007 +$2 ptr16 bank=80", "7E:200A +$3 ptr24", "7E:200D +$3 ptr24"):
            self.assertIn(line, fields)
        rom, _labels, _out = self.build("same", "MATCH", "--map")
        self.assertEqual(rom, g.rom)
        rom, _labels, _out = self.build("moved", "SHIFTED BUILD OK", "--shift", "rotate", "--map")
        slot = rom.index(bytes([17, 0xAF ^ 0xFF]), 0x18000)
        program = bytes(b ^ 0xFF for b in rom[slot + 1:slot + 18])
        new = program[1:4]
        self.assertNotEqual(new, bytes(b ^ 0xFF for b in g.rom[0x18002:0x18005]))
        self.assertEqual((program[7:9], program[10:13], program[13:16]), (new[:2], new, new))

    def test_a_changed_packed_program(self):
        """Its slot gets the length its codec says, or that of the packed program if that is more; and a build that moves checks
        the packed bytes against what the packing says they hold."""
        g = self.prepare(source=packed_source(), seeds=["overlay 7E:2000 inverted 83:8000"],
                         profile='[plugins]\noverlays = "packing.py"\n', modules="7E:2000-7E:2007 ram ram/program.s image=ram\n",
                         files={"packing.py": EDITED, "codec.py": SIZES,
                                "db/assets/packed.txt": "!build {python} codec.py {build}\n83:8000 83:8008 {build}/assets/packed/program.bin label=Program_Packed\n"})
        for new, size, slot, links in (("", 6, 6, 1), ("", 8, 8, 1), ("3A3A3A3A3A", 8, 11, 2), ("3A3A3A3A3A", 11, 11, 1)):
            g.write("tree/program.txt", new)
            g.write("tree/size.txt", str(size))
            for spec in ((), *(("--shift", x) for x in SHIFTS[1:])):
                with self.subTest((new, size, spec)):
                    rom, labels, out = self.build("edit", "SHIFTED BUILD OK" if spec else "MOD BUILD OK", "--mod", "--assets", "tree", "--map", *spec)
                    self.assertEqual(out.count("building again with the slot grown"), links - 1)
                    at = labels["__mod_838000"]
                    at = (at >> 16 & 0x7F) * 0x8000 + (at & 0x7FFF)
                    n = 5 + len(new) // 2
                    program = bytes(b ^ 0xFF for b in rom[at + 1:at + 1 + n])
                    self.assertEqual((rom[at], program[4:]), (n, bytes.fromhex(new) + b"\x6B"))
                    self.assertEqual(rom[at + 1 + n:at + slot + 2], bytes(slot - n - 1) + b"\xFF\xFF" if not spec else rom[at + 1 + n:at + slot + 2])
                    target = int.from_bytes(program[1:4], "little")
                    self.assertEqual(rom[(target >> 16 & 0x7F) * 0x8000 + (target & 0x7FFF):][:4], b"\x34\x12\x78\x56")
                    if spec:
                        self.assertIn("are not those of the link but the packing's own", out)

    def test_lost_code_is_reported(self):
        g = self.prepare()
        g.write("db/seeds.txt", "seed 81:801F m8 x16 t1\n")
        code, out = g.run("trace")
        self.assertEqual(code, 1, out)
        self.assertIn("CODE LOST", out)
        self.ok("CODE LOST", "trace", "--accept-drop")

    def test_wrong_rom_is_refused(self):
        g = self.game = toyrom.Game(SEEDS, RAM)
        g.write("toy-original.sfc", bytes(512) + g.rom)
        code, out = g.run("trace")
        self.assertNotEqual(code, 0)
        self.assertIn("copier header", out)


class Tables(unittest.TestCase):
    def test_a_table_ends_where_another_begins(self):
        from snesdis.model import reloc
        tables = {0x100: (8, 0xC0, "a"), 0x105: (4, 0xC0, "b"), 0x200: (8, 0xC0, "c"), 0x208: (4, 0xC0, "d"),
                  0x300: (8, 0xC0, "e"), 0x304: (4, 0xC1, "f")}
        self.assertEqual({a: t[0] for a, t in reloc.trim_tables(tables).items()},
                         {0x100: 2, 0x105: 4, 0x200: 8, 0x208: 4, 0x300: 2, 0x304: 4})

    def test_a_part_of_a_table_ends_with_it(self):
        """Code that reads a table from its middle on: the records behind the table are not entries."""
        from snesdis.model import reloc
        tables = {0x100: (8, 0xC0, "a"), 0x108: (40, 0xC0, "b"), 0x180: (4, 0xC0, "c")}
        self.assertEqual({a: t[0] for a, t in reloc.trim_tables(tables, {0x100: 0x110, 0x108: 0x140}).items()}, {0x100: 8, 0x108: 4, 0x180: 4})


if __name__ == "__main__":
    unittest.main()
