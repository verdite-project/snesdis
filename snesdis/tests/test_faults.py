"""Bugs put back (emu/faults.py), records of single ROMs (emu/jobcmp.py), and runs that are not repeated
(emu/movedcheck.py). No ROM and no emulator: the tests run in a process with a profile of their own."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
INNER = os.environ.get("SNESDIS_INNER_TEST") == "faults"


@unittest.skipIf(INNER, "the outer half")
class Outer(unittest.TestCase):
    def test_with_a_profile(self):
        env = dict(os.environ, GAME_PROFILE=os.path.join(HERE, "game.toml"), SNESDIS_INNER_TEST="faults")
        p = subprocess.run([sys.executable, "-m", "unittest", "snesdis.tests.test_faults"], env=env, capture_output=True, text=True,
                           cwd=os.path.dirname(os.path.dirname(HERE)))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("Ran 0", p.stderr)


@unittest.skipUnless(INNER, "run by Outer")
class Faults(unittest.TestCase):
    def test_edits(self):
        from snesdis.emu import faults
        self.assertEqual(faults.parse_edit("old C1:0010 3"), ("old", 0xC10010, 3))
        self.assertEqual(faults.parse_edit("bank C1:0010 C2"), ("bank", 0xC10010, 0xC2))
        self.assertEqual(faults.parse_edit("db seeds.txt ~ a b => a c"), ("db", "seeds.txt", "~", "a b", "a c"))
        with self.assertRaises(SystemExit):
            faults.parse_edit("guess C1:0010")

    def test_patch(self):
        """A word at C0:0010 that means C1:0020; bank C1 moved up by $100, bank C2 by $200."""
        from snesdis.emu import faults
        base = bytearray(0x200000)
        base[0x10:0x12] = b"\x20\x00"

        def image(a):
            o = a & 0x3FFFFF
            return o + {1: 0x100, 2: 0x200}.get(o >> 16, 0)
        moved = bytearray(base)
        moved[0x10:0x12] = b"\x20\x01"
        self.assertEqual(faults.patch(moved, base, image, [("old", 0xC00010, 2)]), bytes(base))
        self.assertEqual(faults.patch(moved, base, image, [("bank", 0xC00010, 0xC2)])[0x10:0x12], b"\x20\x02")

    def test_edit_db(self):
        from snesdis.emu import faults
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "seeds.txt")
            with open(p, "w", encoding="utf-8") as f:
                f.write("one 1\ntwo 2\nthree 3\n")
            faults.edit_db(d, [("db", "seeds.txt", "-", "two"), ("db", "seeds.txt", "~", "three 3", "three 4"), ("db", "seeds.txt", "+", "four")])
            with open(p, encoding="utf-8") as f:
                self.assertEqual(f.read(), "one 1\nthree 4\nfour\n")
            with self.assertRaises(SystemExit):         # a fix that is not there cannot be undone
                faults.edit_db(d, [("db", "seeds.txt", "-", "two")])

    def test_tables(self):
        from snesdis.emu import faults
        self.assertEqual(faults.runs_of([0, 2, 4, 6, 100, 116, 132, 500]), [[0, 2, 4, 6], [100, 116, 132], [500]])

    def test_watch(self):
        """A run stops at the frame that rules its recorded row out, not at a difference that is expected."""
        import numpy as np
        from snesdis.emu import faults
        base = np.zeros((100, 11), dtype=np.uint64)

        def seen(row, *changes):
            x = base.copy()
            for frame, col in changes:
                x[frame - 1, col] = 1
            return faults.Watch(base, ["100"] + row.split(), "").feed(x)
        self.assertIsNone(seen("= = = = = ="))
        self.assertEqual(seen("= = = = = =", (40, 0)), "video@40")
        self.assertIsNone(seen("2@40 = = = = =", (40, 0), (41, 0)))
        self.assertEqual(seen("2@40 = = = = =", (39, 0), (41, 0)), "video@39")      # earlier than recorded
        self.assertEqual(seen("2@40 = = = = =", (41, 0), (42, 0)), "video@40")      # not at the recorded frame
        self.assertEqual(seen("2@40 = = = = =", (40, 0), (41, 0), (50, 0)), "video@50")     # one more than recorded
        self.assertEqual(seen("= = = = 1@7 =", (7, 5), (9, 1)), "apu@9")
        self.assertIsNone(seen("? = = = ?@40 =", (3, 0), (40, 5)))
        self.assertIsNone(seen("?@40 = = = = ="))
        self.assertEqual(seen("?@40 = = = = =", (39, 0)), "video@39")
        # while the run is on only picture and sound are known: the others must not be judged
        w = faults.Watch(base, ["100"] + "= = 3@20 = 1@7 =".split(), "")
        self.assertIsNone(w.feed(base, ("video", "apu")))
        self.assertEqual(faults.Watch(base, ["100"] + "= = 3@20 = 1@7 =".split(), "").feed(base), "ppu@7")

    def test_join_parts(self):
        from snesdis.emu import jobcmp
        a = {"fired": 1, "wall": 2.0}
        x = lambda rom, **kw: {"id": "j", "a": a, "base": "stored", "part": [rom], rom: {"frames": 9}, "wall": 1.0, **kw}
        one = jobcmp.join_parts([x("rot"), x("pad")])
        self.assertEqual(len(one), 1)
        self.assertEqual((one[0]["part"], one[0]["wall"], "rot" in one[0], "pad" in one[0]), (["pad", "rot"], 2.0, True, True))
        self.assertEqual(len(jobcmp.join_parts([x("rot"), x("rot")])), 2)               # twice the same ROM
        self.assertEqual(len(jobcmp.join_parts([x("rot"), x("pad", a={"fired": 2})])), 2)   # another original
        whole = {"id": "j", "a": a, "rot": {"frames": 9}}
        self.assertEqual(len(jobcmp.join_parts([whole, whole])), 2)
        self.assertEqual(jobcmp.missing({"j": ([x("rot")], [])}, "j", ["rot", "pad"]), ["pad"])
        self.assertEqual(jobcmp.missing({}, "j", []), ["base"])

    def test_list_on_another_drive(self):
        """The name of a list in the note of a run: from the game's folder, or whole when no way leads there."""
        from snesdis.emu import jobcmp, mkstate, movedcheck
        from snesdis.kit import link
        with tempfile.TemporaryDirectory() as d:
            lst = os.path.join(d, "l.jsonl")
            with open(lst, "w", encoding="utf-8") as f:
                f.write('{"id": "one", "frames": 5}\n')
            for error, name in ((ValueError("path is on mount 'C:', start on mount 'E:'"), lst), (None, "lists/l.jsonl")):
                with mock.patch.object(jobcmp.os.path, "relpath", side_effect=error, return_value="lists/l.jsonl"), \
                        mock.patch.object(link, "tree", return_value={}), \
                        mock.patch.object(mkstate, "made_from", return_value={}), mock.patch.object(jobcmp, "job_sha", return_value="55"):
                    x = movedcheck.inputs_of([lst], {"rot": "rotate"}, {})
                self.assertEqual(list(x["lists"]), [name])

    def test_save_ram_left_by_a_run(self):
        from snesdis.emu import compare
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(compare.left_sram(d), b"")
            os.makedirs(os.path.join(d, "home", "Saves"))
            with open(os.path.join(d, "home", "Saves", "x.srm"), "wb") as f:
                f.write(b"abcd")
            self.assertEqual(compare.left_sram(d), b"abcd")
        self.assertEqual(compare.compare_sram(b"abcd", b"abcd"), [])
        self.assertEqual(compare.compare_sram(b"abcd", b"aXc"), [1, 3])

    def test_only_later(self):
        """The same pictures and writes, a frame later: compare.py says so, and names the first that is another."""
        from snesdis.emu import compare

        def rows(pictures, writes):
            return [[str(i + 1), "", p, "h" + w, str(len(w)), "", "", ""] for i, (p, w) in enumerate(zip(pictures, writes))]
        a = rows("AABBCDD", ["", "x", "x", "xy", "xyz", "xyz", "xyz"])
        b = rows("AAABBBC", ["", "", "x", "x", "xyz", "xyz", "xyz"])
        self.assertEqual(compare.same_pictures(a, b), (3, 3, 0, 2, None))
        self.assertEqual(compare.same_writes(a, b), (3, 6, None))
        self.assertEqual(compare.same_pictures(a, rows("AAXBCDD", [""] * 7)), (1, 4, 0, 0, 3))
        self.assertEqual(compare.same_writes(a, rows("A" * 4, ["", "x", "xq", "xqz"])), (1, 3, 2))
        with tempfile.TemporaryDirectory() as d:
            files = []
            for name, r in (("a", a), ("b", b)):
                files.append(os.path.join(d, name))
                with open(files[-1], "w", encoding="utf-8") as f:
                    f.write("#frame\n" + "".join("\t".join(x) + "\n" for x in r))
            self.assertEqual(compare.only_later(*files, {"video": 3}), ["  video     the same 3 pictures in the same order, 0 to 2 frame(s) later in B"])
            self.assertEqual(compare.only_later(*files, {"apu": 2}), ["  apu       the same 3 writes in the same order (compared at 6 frame ends)"])
            self.assertEqual(compare.only_later(*files, {"spc": 2}), [])

    def test_passed_before(self):
        """A run is not repeated only when everything it depends on is the same."""
        from snesdis.emu import movedcheck
        with tempfile.TemporaryDirectory() as d:
            movedcheck.ROOT = d
            x = {"roms": {"rot": ["11", "22"]}, "package": {"emu/jobs.py": "33"}, "lists": {"a.txt": {"file": "44"}}}
            self.assertIsNone(movedcheck.passed(x))
            movedcheck.note_passed(x, 100)
            self.assertEqual(movedcheck.passed(x)["seconds"], 100)
            for path in (("roms", "rot"), ("package", "emu/jobs.py"), ("lists", "a.txt")):
                y = json.loads(json.dumps(x))
                y[path[0]][path[1]] = "other"
                self.assertIsNone(movedcheck.passed(y), path)
            # a note under the right name that says something else is no proof
            p = movedcheck.passed_path(x)
            with open(p, encoding="utf-8") as f:
                n = json.load(f)
            n["inputs"]["roms"]["rot"] = ["11", "00"]
            with open(p, "w", encoding="utf-8") as f:
                json.dump(n, f)
            self.assertIsNone(movedcheck.passed(x))
            with open(p, "w", encoding="utf-8") as f:
                f.write("{")
            self.assertIsNone(movedcheck.passed(x))
