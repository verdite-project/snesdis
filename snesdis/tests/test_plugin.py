"""A plug-in of the profile is read from its source, also right after an edit that Python's cache cannot see."""
import importlib.util
import os
import py_compile
import unittest

from snesdis import profile
from snesdis.tests import toyrom


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class StaleCache(unittest.TestCase):
    def test_same_size_and_time(self):
        g = toyrom.Game(profile='\n[plugins]\ncodecs = "plugin.py"\n')
        self.addCleanup(g.close)
        path = os.path.join(g.root, "plugin.py")
        g.write("plugin.py", "VALUE = 1\n")
        os.utime(path, (1_000_000_000, 1_000_000_000))
        py_compile.compile(path, cfile=importlib.util.cache_from_source(path), doraise=True)
        g.write("plugin.py", "VALUE = 2\n")
        os.utime(path, (1_000_000_000, 1_000_000_000))
        self.assertEqual(profile.load(os.path.join(g.root, "game.toml")).plugin("codecs").VALUE, 2)


if __name__ == "__main__":
    unittest.main()
