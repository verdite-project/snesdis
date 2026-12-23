"""`new` on a made-up ROM: the first build is the ROM. The game is linked to the toolkit: what `kit` checks, moves and
converts, and what a clone says. No game's ROM and no network is needed."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from snesdis.tests import toyrom


def run(*args, cwd=None, **env):
    r = subprocess.run([sys.executable, *args], cwd=cwd, env={**toyrom.outside(), **env}, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


class Folder(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(toyrom.remove, self.dir)
        self.rom = os.path.join(self.dir, "toy.sfc")
        self.game = os.path.join(self.dir, "game")
        self.kit = os.path.join(self.dir, "kit")
        toy = toyrom.Game()
        try:
            shutil.copy(os.path.join(toy.root, "toy-original.sfc"), self.rom)
        finally:
            toy.close()

    def new(self, *args):
        return run(*toyrom.new_command(self.dir, "toy.sfc", self.game, "toy"), *args)

    def ok(self, want, *args, **more):
        code, out = run(*args, **{"cwd": self.game, **more})
        self.assertEqual(code, 0, out)
        self.assertIn(want, out)
        return out

    def fails(self, want, *args, **more):
        code, out = run(*args, **{"cwd": self.game, **more})
        self.assertNotEqual(code, 0, out)
        self.assertIn(want, out)
        return out

    def change(self, folder, rel, a, b):
        path = os.path.join(folder, *rel.split("/"))
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn(a, text)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text.replace(a, b))


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class NewGame(Folder):
    def test_first_build(self):
        code, out = self.new()
        self.assertEqual(code, 0, out)
        self.assertIn("MATCH", out)
        self.assertNotIn("MISMATCH", out)
        # with nothing but the game and its submodule: trace, relocation and build
        shutil.rmtree(os.path.join(self.kit, "ext"), ignore_errors=True)
        for args, want in ((("dis/trace.py", "--set-run"), "code bytes"), (("dis/reloc.py",), ""), (("lint.py",), "lint: 0 error(s)"),
                           (("build.py", "--build-dir", "build/x"), "MATCH: "),
                           (("build.py", "--build-dir", "build/rot", "--shift", "rotate"), "SHIFTED BUILD OK"), (("kit.py", "verify"), "unmodified")):
            self.ok(want, os.path.join("tools", *args[0].split("/")), *args[1:])
        made = toyrom.git(os.path.join(self.game, "toolkit"), "status", "--porcelain", "--ignored").splitlines()
        self.assertEqual([line for line in made if "__pycache__" not in line], [])

    def test_copier_header(self):
        with open(self.rom, "rb") as f:
            data = f.read()
        with open(self.rom, "wb") as f:
            f.write(bytes(512) + data)
        code, out = self.new()
        self.assertNotEqual(code, 0)
        self.assertIn("copier header", out)
        self.assertFalse(os.path.exists(os.path.join(self.game, "game.toml")))


@unittest.skipUnless(toyrom.have_toolchain(), "the assembler is not built (tools/setup.py)")
class LinkedGame(Folder):
    def setUp(self):
        super().setUp()
        code, out = self.new("--no-build")
        self.assertEqual(code, 0, out)
        toyrom.commit(self.game)
        self.toolkit = os.path.join(self.game, "toolkit")

    def test_verify(self):
        self.ok("unmodified", "tools/kit.py", "verify")
        self.change(self.toolkit, "snesdis/lint.py", "import", "import  ")
        self.assertIn("lint.py", self.fails("1 problem", "tools/kit.py", "verify"))
        self.fails("uncommitted changes", "tools/kit.py", "sync")
        toyrom.commit(self.toolkit)
        self.fails("this repository pins", "tools/kit.py", "verify")
        toyrom.git(self.game, "submodule", "update")
        self.change(self.game, "tools/lint.py", "sys.exit", "exit")
        self.fails("differs: tools/lint.py", "tools/kit.py", "verify")
        self.ok("", "tools/kit.py", "commands")
        self.ok("unmodified", "tools/kit.py", "verify")

    def test_another_commit(self):
        first = toyrom.git(self.kit, "rev-parse", "HEAD")
        self.change(self.kit, "snesdis/cli.py", "problems in the database", "faults in the database")
        second = toyrom.commit(self.kit)
        self.assertNotIn("nobody else", self.ok(second[:12], "tools/kit.py", "sync"))
        with open(os.path.join(self.game, "tools", "lint.py"), encoding="utf-8") as f:
            self.assertIn("faults in the database", f.read())
        self.ok(second[:12], "tools/kit.py", "verify")
        self.assertEqual(toyrom.git(self.game, "diff", "--cached", "--name-only").split(), ["toolkit", "tools/lint.py"])
        self.ok(first[:12], "tools/kit.py", "sync", first)
        self.assertEqual(toyrom.git(self.game, "status", "--porcelain"), "")
        self.fails("no commit, tag or branch", "tools/kit.py", "sync", "nowhere")
        # a commit that only a checkout has
        other = os.path.join(self.dir, "other")
        toyrom.git(self.dir, "clone", "-q", self.kit, other)
        self.change(other, "snesdis/lint.py", "import", "import  ")
        self.fails("uncommitted changes", "tools/kit.py", "sync", other)
        third = toyrom.commit(other)
        self.assertIn("nobody else", self.ok(third[:12], "tools/kit.py", "sync", other))
        self.ok(third[:12], "tools/kit.py", "verify")

    def test_tools_from_a_checkout(self):
        self.change(self.kit, "snesdis/kit/link.py", "kit verify: ", "changed verify: ")
        self.fails("changed verify: ", "tools/kit.py", "verify", SNESDIS_TOOLKIT=self.kit)
        self.ok(os.path.join(self.game, "game.toml"), "-c", "import sys; sys.path.insert(0, 'tools')\nfrom snesdis import profile; print(profile.find())",
                SNESDIS_TOOLKIT=self.kit)
        self.fails("no checkout of the toolkit", "tools/lint.py", SNESDIS_TOOLKIT=self.dir)

    def test_clones(self):
        for name, args in (("full", ["--recursive"]), ("empty", [])):
            to = os.path.join(self.dir, name)
            toyrom.git(self.dir, "clone", "-q", *args, self.game, to)
            if args:
                self.ok("unmodified", "tools/kit.py", "verify", cwd=to)
                continue
            for command in ("tools/build.py", "tools/dis/trace.py", "tools/snesdis.py"):
                self.assertEqual(self.fails("", command, cwd=to), "toolkit/ is empty. Run: git submodule update --init\n")
            toyrom.git(to, "submodule", "update", "--init")
            self.ok("unmodified", "tools/kit.py", "verify", cwd=to)
        toyrom.remove(os.path.join(to, ".git"))
        toyrom.remove(os.path.join(to, "toolkit"))
        self.assertIn("ZIP", self.fails("git clone --recursive", "tools/build.py", cwd=to))


@unittest.skipUnless(shutil.which("git") and toyrom.have_toolchain(), "needs git and the assembler (tools/setup.py)")
class GameWithACopy(Folder):
    def test_link(self):
        toyrom.checkout(self.kit)
        files = {"game.toml": "", "CLAUDE.md": "`tools/snesdis/` is a copy of the toolkit\n", "README.md": "| `tools/snesdis/` | a copy of the toolkit |\n",
                 "Makefile": "\tpython -m unittest discover -s tools/snesdis/tests -t tools\n", "tools/snesdis.version": "commit 0\n",
                 "tools/kit.py": "import sys\nsys.exit('edited:' if open('tools/snesdis/cli.py').read() else 0)\n", "tools/snesdis/cli.py": "",
                 "db/x/data.auto.txt": "# (tools/snesdis/model/ptrs.py)\n", ".gitignore": "__pycache__/\n"}
        for rel, text in files.items():
            path = os.path.join(self.game, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        link = (os.path.join(self.kit, "snesdis"), "kit", "link", self.game, "--url", self.kit)
        self.fails("not the top of a git checkout", *link)
        toyrom.git(self.game, "init", "-q")
        toyrom.commit(self.game)
        self.change(self.game, "README.md", "copy", "Copy")
        self.fails("uncommitted changes", *link)
        toyrom.git(self.game, "checkout", "README.md")
        self.change(self.game, "tools/kit.py", "else 0", "else 1")
        toyrom.commit(self.game)
        self.fails("not touched", *link)
        self.change(self.game, "tools/kit.py", "else 1", "else 0")
        toyrom.commit(self.game)
        out = self.ok("in 3 files", *link)
        for line in ("CLAUDE.md:1:", "README.md:1:"):
            self.assertIn(line, out)
        self.assertFalse(os.path.exists(os.path.join(self.game, "tools", "snesdis")))
        self.assertFalse(os.path.exists(os.path.join(self.game, "tools", "snesdis.version")))
        self.assertEqual(sorted(line for line in toyrom.git(self.game, "grep", "-h", "-e", "snesdis/", "--", ".", ":!tools", ":!.gitmodules").splitlines()),
                         ["\tpython -m unittest discover -s toolkit/snesdis/tests -t toolkit", "# (toolkit/snesdis/model/ptrs.py)", files["CLAUDE.md"].strip(),
                          "| `toolkit/snesdis/` | a copy of the toolkit |"])
        toyrom.commit(self.game)
        self.ok("unmodified", "tools/kit.py", "verify")
        self.fails("linked already", *link)


if __name__ == "__main__":
    unittest.main()
