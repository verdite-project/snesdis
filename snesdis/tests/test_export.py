"""The export for SNESRecomp, held against the rules of its importer (tools/ingest_disassembly_authority.py there). Made-up ROMs."""
import hashlib
import json
import unittest

from snesdis.tests import test_cop, toyrom

SEEDS = ("seed 00:8000 m8 x8 t1", "hook $0125 m8 x16")
OUT = "build/export/snesrecomp"


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Export(unittest.TestCase):
    def make(self, seeds=SEEDS, args=(), **kw):
        self.game = g = toyrom.Game(seeds=seeds, **kw)
        self.addCleanup(g.close)
        self.run_ok("trace")
        self.run_ok("reloc")
        self.out = self.run_ok("export snesrecomp", *args)
        self.layout = json.loads(g.read(OUT, "disassembly-layout.json"))
        self.check(g.rom)
        return self.layout

    def run_ok(self, *args):
        code, out = self.game.run(*args)
        self.assertEqual(code, 0, out)
        return out

    def off(self, a):
        a = int(a, 0)
        if len(self.game.rom) == toyrom.SIZE:
            self.assertGreaterEqual(a & 0xFFFF, 0x8000)
            return (a >> 16 & 0x7F) << 15 | a & 0x7FFF
        self.assertTrue(a >> 16 & 0x40 or a & 0x8000)
        return a & 0x3FFFFF

    def check(self, rom):
        v = self.layout
        self.assertEqual(v["schema"], "snesrecomp disassembly layout v1")
        self.assertEqual(v["rom_sha256"], hashlib.sha256(rom).hexdigest())
        code, starts = set(), set()
        for a, n in v["instructions"]:
            o = self.off(a)
            self.assertFalse(code & set(range(o, o + n)))
            code |= set(range(o, o + n))
            starts.add(o)
        for r in v["data_regions"]:
            s, e = int(r["start_pc24"], 0), int(r["end_pc24"], 0)
            self.assertLess(s, e)
            self.assertEqual(s >> 16, e - 1 >> 16)
            o = self.off(r["start_pc24"])
            self.assertFalse(code & set(range(o, o + e - s)))
        seen = [e["pc24"] for e in v["entries"]]
        self.assertEqual(len(seen), len(set(seen)))
        for a in seen + [t for d in v["dispatches"] for t in d["targets"] + [d["site_pc24"]]]:
            self.assertIn(self.off(a), starts)

    def data(self):
        return {int(r["start_pc24"], 0): int(r["end_pc24"], 0) for r in self.layout["data_regions"]}

    def test_lorom(self):
        self.make()
        n = self.game.names
        self.assertEqual(self.data()[n["jumps"]], n["one"])
        self.assertEqual(self.layout["dispatches"], [{
            "site_pc24": "0x%06X" % (n["jumps"] - 8), "kind": "ptrcall", "targets": ["0x%06X" % n[k] for k in ("one", "two", "three")]}])
        self.assertIn({"pc24": "0x%06X" % n["far"], "m": 1, "x": 0}, self.layout["entries"])
        self.assertIn("bank = 00\nauto_vectors\nfunc sub_808000 8000 entry_mx:1,1\n", self.game.read(OUT, "bank00.cfg"))
        self.assertIn("bank = 01\nfunc sub_818000 8000 entry_mx:1,0\n", self.game.read(OUT, "bank01.cfg"))
        self.assertIn("1 indirect jumps: targets not known", self.out)

    def test_hirom_uses_the_bank_the_code_runs_in(self):
        source = toyrom.SOURCE[:toyrom.SOURCE.index('.segment "HEAD"')].replace("$700010", "$306010") + toyrom.HIROM_HEAD
        self.make(hirom=True, source=source)
        self.assertEqual({a[:4] for a, _n in self.layout["instructions"]}, {"0x80", "0x81"})
        self.assertIn("bank = 81\nfunc ", self.game.read(OUT, "bank81.cfg"))
        self.assertEqual(self.data(), {0xC00000 | self.game.names["jumps"] & 0xFFFF: 0xC00000 | self.game.names["one"] & 0xFFFF})

    def test_parameters_are_data(self):
        self.make(seeds=test_cop.SEEDS + SEEDS[1:], source=test_cop.SOURCE)
        at = 0x818000 | self.game.rom.index(b"\x02\x10\x33") & 0x7FFF
        self.assertEqual(self.data()[at + 2], at + 7)
        self.assertIn(["0x%06X" % at, 2], self.layout["instructions"])
        self.assertIn("1 routines hold 3 COP or BRK with parameters", self.out)

    def test_guesses_only_when_asked(self):
        n = toyrom.Game()
        self.addCleanup(n.close)
        nmi = n.names["nmi"]
        seeds = SEEDS + ("seed %s m8 x8 t3" % toyrom.at(nmi & 0x7FFFFF),)
        entry = ["0x%06X" % nmi, 1]
        self.assertNotIn(entry, self.make(seeds)["instructions"])
        self.assertIn("1 instructions of tier 2 and 3", self.out)
        self.assertIn(entry, self.make(seeds, ("--guesses",))["instructions"])

    def test_configs_of_a_port_are_kept(self):
        self.make()
        self.game.write(OUT + "/bank01.cfg", "bank = 01\n# mine\n")
        self.assertIn("not written, already there (--force writes them): bank00.cfg, bank01.cfg", self.run_ok("export snesrecomp"))
        self.assertIn("# mine", self.game.read(OUT, "bank01.cfg"))
        self.run_ok("export snesrecomp", "--force")
        self.assertNotIn("# mine", self.game.read(OUT, "bank01.cfg"))

    def test_named_routines(self):
        self.make()
        self.game.write("db/modules/far/labels.txt", "81:8000 routine Far_Load\n")
        self.run_ok("export snesrecomp", "--force")
        self.assertIn("func Far_Load 8000 entry_mx:1,0\n", self.game.read(OUT, "bank01.cfg"))


if __name__ == "__main__":
    unittest.main()
