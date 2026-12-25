"""The command line of every tool, and the order in which reloc looks at the routines."""
import os
import re
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor

from snesdis import cli
from snesdis.tests import toyrom

SUBCOMMANDS = {
    "kit": ("sync", "verify", "commands", "link"),
    "shiftcheck": ("coverage", "selftest"),
    "emu coverage": ("merge", "sync", "show", "report"),
    "emu inputs": ("compact", "frames"),
}


def tree(root):
    """{path: (time, size)} of everything below a folder."""
    out = {}
    for d, dirs, files in os.walk(root):
        for n in dirs + files:
            st = os.stat(os.path.join(d, n))
            out[os.path.relpath(os.path.join(d, n), root)] = (st.st_mtime_ns, st.st_size) if n in files else None
    return out


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class CommandLines(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = toyrom.Game()
        cls.before = tree(cls.g.root)

    @classmethod
    def tearDownClass(cls):
        cls.g.close()

    def every(self, option):
        """Runs `option` on every command, and behind every command word: {command line: (code, text)}."""
        lines = [(n,) for n in cli.COMMANDS] + [(n, s) for n, subs in SUBCOMMANDS.items() for s in subs]
        with ThreadPoolExecutor(4) as pool:
            out = dict(zip(lines, pool.map(lambda c: self.g.run(*c, option), lines)))
        self.assertEqual(tree(self.g.root), self.before)
        return out

    def test_help_shows_the_help_and_does_nothing(self):
        for line, (code, out) in self.every("--help").items():
            with self.subTest(command=" ".join(line)):
                self.assertEqual(code, 0, out)
                self.assertRegex(out, r"(?i)^usage: ")

    def test_an_option_it_does_not_know_does_nothing(self):
        for line, (code, out) in self.every("--no-such-option").items():
            with self.subTest(command=" ".join(line)):
                self.assertEqual(code, 2, out)
                self.assertRegex(out, r"(?i)usage: ")


class Pipes(unittest.TestCase):
    def test_nobody_reads_on(self):
        """`show.py ... | head`: a short text is written only when Python ends, and nothing is said about the closed pipe."""
        for lines in (1, 20000):
            text = "import sys; from snesdis import cli\ncli.importlib = type('I', (), {'import_module': staticmethod(lambda n: type('M', (), {'main': " \
                   "staticmethod(lambda a: [print('x' * 40) for _ in range(%d)] and 0)}))})\nsys.stdin.read()\nsys.exit(cli.run('lint', []))" % lines
            p = subprocess.Popen([sys.executable, "-c", text], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 cwd=os.path.dirname(cli.PACKAGE))
            p.stdout.close()                        # the reader is gone before the first line
            p.stdin.close()
            said = p.stderr.read()
            p.stderr.close()
            self.assertEqual((p.wait(60), said), (0, b""))


CHAIN = 12
CALLS = toyrom.SOURCE.replace("        jsl f:far ", "        jsr r0\n        jsl f:far ").replace("nmi:    rti", "nmi:    rti\n" + "".join(
    "r%d: %s\n rts\n" % (i, "jsr r%d" % (i + 1) if i < CHAIN else "phb\n pla") for i in range(CHAIN + 1)))


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class OrderOfRoutines(unittest.TestCase):
    def analyses(self, source):
        g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry", "hook $0125 m8 x16"], source=source)
        try:
            code, out = g.run("trace")
            self.assertEqual(code, 0, out)
            code, out = g.run("reloc")
            self.assertEqual(code, 0, out)
            return [int(v) for v in re.search(r"contexts (\d+) .*, (\d+) analyses", out).groups()]
        finally:
            g.close()

    def test_a_called_routine_comes_first(self):
        contexts, analyses = self.analyses(CALLS)
        self.assertGreater(contexts, CHAIN)
        self.assertEqual(analyses, contexts)

    def test_a_recursion_settles(self):
        contexts, analyses = self.analyses(CALLS.replace(" phb\n pla", " phb\n pla\n beq rx\n jsr r5\nrx:"))
        self.assertLess(contexts, analyses)
        self.assertLess(analyses, 4 * contexts)


if __name__ == "__main__":
    unittest.main()
