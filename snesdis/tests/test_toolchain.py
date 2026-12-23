"""Two builds in a fresh tree both put the assembler in place (toolchain.py). Nothing is fetched or compiled here."""
import contextlib
import io
import os
import tempfile
import threading
import unittest
from unittest import mock

from snesdis import toolchain


class AtOnce(unittest.TestCase):
    def test_two_at_once(self):
        with tempfile.TemporaryDirectory() as d:
            both, bad = threading.Barrier(2, timeout=20), []

            def build_in(ext, _cc):
                both.wait()                                 # both are at work before one is done
                os.makedirs(os.path.join(ext, "bin"))
                for p in toolchain.PROGRAMS:
                    open(os.path.join(ext, "bin", p + toolchain.EXE), "w").close()
                with open(os.path.join(ext, "VERSION"), "w") as f:
                    f.write("made up")
                both.wait()
                return "made up"

            def one():
                try:
                    toolchain.build()
                except BaseException as x:                  # also SystemExit
                    bad.append(repr(x))

            with mock.patch.multiple(toolchain, EXT_ROOT=d, EXT=os.path.join(d, "cc65"), _build_in=build_in), \
                    mock.patch.object(toolchain.shutil, "which", lambda _n: "cc"), contextlib.redirect_stdout(io.StringIO()):
                ts = [threading.Thread(target=one) for _ in range(2)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join()
                self.assertEqual(bad, [])
                self.assertTrue(toolchain.is_ready())
            self.assertEqual(os.listdir(d), ["cc65"])


if __name__ == "__main__":
    unittest.main()
