"""`new` on a made-up ROM: the first build is the ROM, the copy of the package is the package, and both
refusals work. No game's ROM is needed."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from snesdis.tests import toyrom

PACKAGE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(*args, cwd=None):
    env = {k: v for k, v in os.environ.items() if k != "GAME_PROFILE"}
    r = subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class NewGame(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.rom = os.path.join(self.dir, "toy.sfc")
        self.game = os.path.join(self.dir, "game")
        toy = toyrom.Game()
        try:
            shutil.copy(os.path.join(toy.root, "toy-original.sfc"), self.rom)
        finally:
            toy.close()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def new(self, *args):
        return run(PACKAGE, "new", self.rom, self.game, "--name", "toy", "--dirty", *args)

    def test_first_build(self):
        code, out = self.new()
        self.assertEqual(code, 0, out)
        self.assertIn("MATCH", out)
        self.assertNotIn("MISMATCH", out)
        # the game stands alone: trace, relocation and build with its own copy of the tools
        for args, want in ((("dis/trace.py", "--set-run"), "code bytes"), (("dis/reloc.py",), ""), (("lint.py",), "lint: 0 error(s)"),
                           (("build.py", "--build-dir", "build/x"), "MATCH: "), (("kit.py", "verify"), "unmodified"),
                           (("build.py", "--build-dir", "build/rot", "--shift", "rotate"), "SHIFTED BUILD OK")):
            code, out = run(os.path.join("tools", *args[0].split("/")), *args[1:], cwd=self.game)
            self.assertEqual(code, 0, out)
            self.assertIn(want, out)

    def test_changed_copy(self):
        code, out = self.new("--no-build")
        self.assertEqual(code, 0, out)
        path = os.path.join(self.game, "tools", "snesdis", "lint.py")
        with open(path, "a", encoding="utf-8") as f:
            f.write("# changed\n")
        code, out = run("tools/kit.py", "verify", cwd=self.game)
        self.assertEqual(code, 1, out)
        self.assertIn("lint.py", out)
        code, out = run("tools/kit.py", "sync", os.path.dirname(PACKAGE), "--dirty", cwd=self.game)
        self.assertEqual(code, 0, out)
        code, out = run("tools/kit.py", "verify", cwd=self.game)
        self.assertEqual(code, 0, out)

    def test_copier_header(self):
        with open(self.rom, "rb") as f:
            data = f.read()
        with open(self.rom, "wb") as f:
            f.write(bytes(512) + data)
        code, out = self.new()
        self.assertNotEqual(code, 0)
        self.assertIn("copier header", out)
        self.assertFalse(os.path.exists(os.path.join(self.game, "game.toml")))


if __name__ == "__main__":
    unittest.main()
