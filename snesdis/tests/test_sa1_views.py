"""A made-up SA-1 game (toyrom.py) through the chain. Its bank $00 has the ROM at another place than bank $C0: $00:8000 is C0:0000."""
import os
import tempfile
import unittest
from unittest import mock

from snesdis import mapping
from snesdis.kit import new
from snesdis.model import views
from snesdis.tests import toyrom
from snesdis.tests.toyrom import at

SA1 = mapping.Mapping("sa1", 0x400000)
SEEDS = ["seed 00:8000 m16 x16 t1", "seed 00:FF90 m8 x8 t1", "hook $0009 m16 x16"]
VECTORS = "C0:7FE4-C0:7FE8 ptr16 to=code\nC0:7FFC-C0:7FFE ptr16 to=code\n"


class Views(unittest.TestCase):
    def test_low_view(self):
        """The text gives the address that the cartridge map has for it, and the map leads back."""
        for off in (0, 0x2BE, 0x7FFF, 0x8000, 0x12345, 0x1F8000, 0x200000, 0x3FFFFF):
            low = views.low_view(0xC00000 + off)
            self.assertEqual(SA1.rom_off(low), off)
            self.assertEqual(eval(views.low_text("0xC00000+%d" % off).replace("$", "0x")), low)

    def test_word(self):
        with mock.patch.object(views, "M", SA1):
            self.assertEqual(views.word("L", 0xC002BE, 0x02BE), ".loword(L)")
            self.assertEqual(views.word("L", 0xC002BE, 0x82BE), ".loword(L) & $7FFF | $8000")
            self.assertEqual(views.word("L", 0xC002BE, 0x82BD, 1), "-1 + (.loword(L) & $7FFF | $8000)")
            self.assertIsNone(views.word("L", 0xC002BE, 0x82BF))
        with mock.patch.object(views, "M", mapping.Mapping("hirom", 0x400000)):
            self.assertIsNone(views.word("L", 0xC002BE, 0x82BE))
            self.assertFalse(views.is_low(0x008000))


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Chain(unittest.TestCase):
    def game(self, seeds=SEEDS):
        g = toyrom.Game(seeds, source=toyrom.SA1_SOURCE, mode="sa1", files={"db/modules/main/data.txt": VECTORS})
        self.addCleanup(g.close)
        self.assertIn("map", g.read("game.toml"))
        return g

    def ok(self, g, text, *args):
        code, out = g.run(*args)
        self.assertEqual(code, 0, out)
        self.assertIn(text, out)
        return out

    def built(self, g, name):
        with open(os.path.join(g.root, "build", name, "toy.sfc"), "rb") as f:
            rom = f.read()
        labels = {}
        with open(os.path.join(g.root, "build", name, "toy.labels"), encoding="utf-8") as f:
            for line in f:
                t = line.split()
                labels[t[2].lstrip(".")] = int(t[1], 16)
        return rom, labels

    def test_chain(self):
        g = self.game()
        before = g.read("db/modules.txt")
        out = self.ok(g, "code map changed", "trace", "--set-run")
        self.assertNotIn("run=", out)                                   # entered through $00:FF90 and $00:8000, and no fault
        self.assertEqual(g.read("db/modules.txt"), before)              # nor a reason to cut a file, or to write an empty range
        code = g.read("db/modules/main/code.txt")
        for name in ("start2", "nmi2", "nmi", "main2"):                 # the register, the JML in I-RAM, the one in work RAM
            self.assertIn(at(g.names[name]), code, name)
        self.ok(g, "changed:", "reloc")
        self.ok(g, "code map unchanged", "trace", "--check")
        self.ok(g, "MATCH", "build", "--build-dir", "build/same", "--write-src")
        text = g.read("src", "main", "header.s") + g.read("src", "main", "low0.s")
        self.assertEqual(text.count("& $7FFF | $8000"), 4, text)        # three vectors and the start address of the SA-1
        self.assertIn("& $1F8000) << 1", text)                          # lda f:
        self.ok(g, "lint: 0 error(s)", "lint")

    def test_moved(self):
        """What bank $00 is told follows, and a branch round the end of the bank is one that the linker takes."""
        g = self.game()
        self.ok(g, "code map changed", "trace")
        self.ok(g, "changed:", "reloc")
        labels = "%s routine Main\n%s routine Nmi\n%s data Word\n%s routine Stop\n" % tuple(at(g.names[n]) for n in ("main", "nmi", "word", "stop"))
        g.write("db/modules/main/labels.txt", labels)
        far = 0
        for spec in ("rotate", "shuffle=1", "shuffle=2", "pad=16"):
            with self.subTest(spec):
                self.ok(g, "SHIFTED BUILD OK", "build", "--build-dir", "build/moved", "--shift", spec, "--map")
                rom, at_ = self.built(g, "moved")
                self.assertEqual(SA1.rom_off(int.from_bytes(rom[0x7FE4:0x7FE6], "little")), at_["Stop"] - 0xC00000)
                read = rom.index(b"\xAF", at_["Main"] - 0xC00000)
                word = SA1.rom_off(int.from_bytes(rom[read + 1:read + 4], "little"))
                self.assertEqual(rom[word:word + 3], b"\x34\x12\x12")
                far += at_["Stop"] != 0xC00000
        self.assertTrue(far)

    def test_out_of_the_piece(self):
        """Bank $00 shows 32 KB of bank $C0: a pointer to what moved behind them is a fault, not another address."""
        from types import SimpleNamespace
        from snesdis.build import shiftcheck
        with mock.patch.object(views, "M", SA1), mock.patch.object(shiftcheck, "canon", SA1.canon), mock.patch.object(shiftcheck, "to_off", SA1.rom_off):
            for new_at, want in ((0xC00300, 0x8300), (0xC07FFF, 0xFFFF), (0xC08000, None), (0xC10010, None)):
                lay = shiftcheck.Layout([(0x7FE4, 0x7FE6, 0xC07FE4), (0x2BE, 0x2C0, new_at)], SA1.canon)
                got = shiftcheck.expected(shiftcheck.Field(0x7FE4, 0x7FE4, 2, "ptr16", 0x2BE, 0x0082BE, "addr"), lay)
                self.assertEqual(got if want is not None else type(got), want if want is not None else str)

    def test_jump_there(self):
        """`run=` cannot say that code runs at another address; a jump with 16 bits is then worth a look."""
        source = toyrom.SA1_SOURCE.replace("        jml main\n", "        jmp LOW stop\n", 1).replace("main:   rep", "main:\n        rep")
        g = toyrom.Game(SEEDS, source=source.replace("        .res 9, $FF", "        .res 10, $FF"), mode="sa1")
        self.addCleanup(g.close)
        self.assertIn("jumps there with 16 bits", self.ok(g, "", "trace"))

    def test_call_of_iram(self):
        """A program in the I-RAM is one in RAM, whichever bank the call names."""
        source = toyrom.SA1_SOURCE.replace("        lda #^nmi2\n", "        jsl f:$003062\n        jsl f:$803062\n        lda #^nmi2\n").replace(".res 16, $12", ".res 8, $12")
        g = toyrom.Game(SEEDS, source=source, mode="sa1", files={"db/modules/main/data.txt": VECTORS})
        self.addCleanup(g.close)
        self.assertNotIn("io_call", self.ok(g, "", "trace"))
        self.assertEqual(self.ok(g, "2 open", "dispatch").count("into RAM"), 2)
        g.write("db/seeds.txt", "\n".join(SEEDS + ["skipcall 00:3062", ""]))
        self.ok(g, "code map", "trace")
        self.ok(g, " 0 open", "dispatch")

    def test_new(self):
        with tempfile.TemporaryDirectory(prefix="toynew") as folder:
            rom, names = toyrom.assemble(folder, toyrom.SA1_SOURCE, toyrom.SA1_CONFIG)
        m = mapping.Mapping("sa1", len(rom), canonical=0xC0, mirrors=())
        self.assertEqual(new.sa1_starts(rom, m), [0xFFA0])
        for code, want in ((b"\xA9\xA0\xFF\x8D\x03\x22", [0xFFA0]), (b"\xA2\xA0\xFF\x8E\x03\x22", [0xFFA0]), (b"\xA9\xA0\xFF\x8F\x03\x22\x00", [0xFFA0]),
                           (b"\xA2\xA0\xFF\x8D\x03\x22", []), (b"\xA2\x00\x21\xA9\xA0\xFF\x95\x03", []), (b"\xA9\xA0\xFF\x8D\x05\x22", [])):
            self.assertEqual(new.sa1_starts(b"\xEA" * 0x7FA0 + b"\x78" * 0x60 + code + bytes(40), m), want, code.hex())
        seeds = new.seeds_text(new.vectors(rom, m), False, new.ram_vectors(rom, m), [0xFFA0]).splitlines()
        self.assertEqual([t.split("#")[0].strip() for t in seeds if t[0] != "#"],
                         ["seed 00:8000 m16 x16 t1", "seed 00:FF90 m8 x8 t1", "hook $0009 m16 x16", "hook $000D m16 x16", "seed 00:FFA0 m8 x8 t1 cpu=sa1"])
        self.assertIn("seed 00:XXXX", new.seeds_text({}, False, {}, []))
        self.assertNotIn("SA-1", new.seeds_text({}, False, {}))
        self.assertIn("C0:7F90-C0:8000  system  system/header.s  fixed\n", new.module_map(m, len(rom)))


if __name__ == "__main__":
    unittest.main()
