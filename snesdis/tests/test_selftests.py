"""The commands with a test of their own."""
import os
import subprocess
import unittest

from snesdis import cli

PROFILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "game.toml")


class Selftests(unittest.TestCase):
    def ok(self, name, *args):
        p = subprocess.run(cli.command(name, *args), env=dict(os.environ, GAME_PROFILE=PROFILE), capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_check_of_moved_roms(self):
        self.ok("shiftcheck", "selftest")

    def test_sound_cpu(self):
        self.ok("spc700 selftest")
