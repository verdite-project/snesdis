"""What the checks say about the database: the code map, names, RAM ranges and the list of unreferenced labels."""
import os
import unittest

from snesdis import profile
from snesdis.tests import toyrom


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class CodeMap(unittest.TestCase):
    """A directory of db/modules/ without a range in db/modules.txt has no code map."""
    def setUp(self):
        self.g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry"])
        self.addCleanup(self.g.close)
        self.path = os.path.join(self.g.root, "db", "modules", "shared", "code.txt")
        self.g.write("db/modules/shared/structs.txt", "")
        self.trace("changed for: main, far")

    def trace(self, want, *args, code=0):
        got, out = self.g.run("trace", *args)
        self.assertEqual(got, code, out)
        self.assertIn("code map " + want, out)

    def test_trace_and_check_agree(self):
        self.assertFalse(os.path.exists(self.path))
        self.trace("unchanged", "--check")
        self.trace("unchanged")
        self.assertFalse(os.path.exists(self.path))

    def test_a_header_alone(self):
        self.g.write("db/modules/shared/code.txt", self.g.read("db", "modules", "main", "code.txt").split("code ")[0])
        self.trace("unchanged", "--check")
        self.trace("changed for: shared")
        self.assertFalse(os.path.exists(self.path))
        self.trace("unchanged", "--check")

    def test_real_changes_are_still_found(self):
        self.g.write("db/modules/shared/code.txt", "code 80:8000-80:8001 m8 x8 t1\n")
        self.trace("would change for: shared", "--check", code=1)
        self.trace("changed for: shared")
        os.remove(os.path.join(self.g.root, "db", "modules", "far", "code.txt"))
        self.trace("would change for: far", "--check", code=1)


class Names(unittest.TestCase):
    def test_an_address_in_a_name(self):
        profile.current()
        for name in ("Screen_Fade", "Hero_Face", "Math_Add8", "to_fade", "Text_Facade", "Fade", "Screen_FadeOut", "Table_12"):
            self.assertFalse(profile.addr_in_name(name), name)
        for name in ("sub_C012", "Data_c012", "Table_FADE", "Table_12345", "Text_%02X8000" % profile.M.canon_banks[-1], "Old_7E1234_Copy", "to_c0de", "to_add8"):
            self.assertTrue(profile.addr_in_name(name), name)


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class RamRanges(unittest.TestCase):
    """What lint says about RAM names that share bytes."""
    def lint(self, *ram):
        g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry"], ram)
        self.addCleanup(g.close)
        for cmd in ("trace", "reloc"):
            code, out = g.run(cmd)
            self.assertEqual(code, 0, out)
        return [l.split("warning: ", 1)[1] for l in g.run("lint")[1].splitlines() if "warning: RAM" in l]

    def test_names_inside_a_larger_one(self):
        self.assertEqual(self.lint("7E:0100 $20 buffer", "7E:0120 2 after"), [])
        said, = self.lint("7E:0100 $40 buffer", "7E:0110 2 speed", "7E:0100 2 first", "7E:0140 2 after")
        self.assertRegex(said, r"^RAM buffer \(7E:0100, 64 bytes\) covers first \(7E:0100\), speed \(7E:0110\): is it that long\?")
        said, = self.lint("7E:0100 $40 buffer", *("7E:01%02X 2 cell%d" % (0x10 + 2 * i, i) for i in range(6)))
        self.assertIn("cell3 (7E:0116) and 2 more:", said)

    def test_partly(self):
        said, = self.lint("7E:0100 $10 one", "7E:010F 2 two")
        self.assertEqual(said, "RAM two (7E:010F, 2 bytes) partly overlaps one")

    def test_on_purpose(self):
        self.assertEqual(self.lint("7E:0100 $40 buffer", "7E:0110 2 speed part", "7E:0120 2 other scope=fight"), [])
        said, = self.lint("7E:0100 $10 buffer", "7E:0110 2 speed part")
        self.assertEqual(said, "RAM speed (7E:0110) is marked `part`, and no larger name is around it")


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class Unreferenced(unittest.TestCase):
    """unrefcheck.py --prune takes the stale lines out of db/unreferenced.txt."""
    def test_prune(self):
        source = toyrom.SOURCE.replace("nmi:    rti", "nmi:    rti\ndead:   lda a:$0010\n        rts")
        g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry"], source=source)
        self.addCleanup(g.close)
        dead, far = toyrom.at(g.names["dead"]), toyrom.at(g.names["far"])
        g.write("db/seeds.txt", g.read("db", "seeds.txt") + "seed %s m8 x8 t1\n" % dead)
        for cmd in ("trace", "reloc"):
            code, out = g.run(cmd)
            self.assertEqual(code, 0, out)
        keep = "# why these are here\n\n%s  code   Dead_One   # nothing calls it\n" % dead
        gone = "%s  code   Far_One\n81:9000  raw    Not_There\n" % far
        g.write("db/unreferenced.txt", keep + gone + "# the end\n")
        self.assertEqual(g.run("lint")[1].count("remove the line (tools/unrefcheck.py --prune)"), 2)
        seeds = g.read("db", "seeds.txt")
        g.write("db/seeds.txt", seeds + "nonsense\n")
        code, out = g.run("unrefcheck", "--prune")
        self.assertEqual(code, 1, out)
        self.assertIn("1 database error(s), nothing removed", out)
        self.assertIn(gone, g.read("db", "unreferenced.txt"))
        g.write("db/seeds.txt", seeds)
        code, out = g.run("unrefcheck", "--prune")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"removed: %s \w+ is listed as unreferenced but is referenced now" % far)
        self.assertIn("2 line(s) removed", out)
        self.assertEqual(g.read("db", "unreferenced.txt"), keep + "# the end\n")
        self.assertIn("0 line(s) removed", g.run("unrefcheck", "--prune")[1])
        self.assertNotIn("is listed as unreferenced", g.run("lint")[1])


if __name__ == "__main__":
    unittest.main()
