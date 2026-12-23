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


if __name__ == "__main__":
    unittest.main()
