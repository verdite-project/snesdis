"""The harness around the emulator, without an emulator: savestates that cannot be loaded, start states that were not made,
the work RAM channel of job lists, jobs grouped by where they leave the path, and the builds of --moved."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from snesdis.emu import diverge, firstdiff, jobcmp, mesen, mkstate, ram, samereads
from snesdis.mapping import Mapping
from snesdis.tests import toyrom

ENV = dict(os.environ, PYTHONPATH=os.pathsep.join([os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))] + os.environ.get("PYTHONPATH", "").split(os.pathsep)))
HIROM = Mapping("hirom", 0x100000, mirrors=(0x80, 0x00))


class Core:
    """Stands for the emulator core: it loads a file that starts with MSS and says so; of any other it says nothing."""

    def __init__(self, m):
        self.m, self.machine = m, "the one before"

    def LoadStateFile(self, path):
        with contextlib.suppress(OSError), open(path, "rb") as f:
            if f.read(3) == b"MSS":
                self.machine = "from the file"
                self.m._notify(mesen.N_STATE_LOADED, None)

    def SaveStateFile(self, path):
        pass                                                # a full disk


class Batch(unittest.TestCase):
    def test_a_worker_tells_the_plug_in_its_rom(self):
        """Before the first job: a plug-in that looks up its addresses there has none otherwise."""
        import queue
        from snesdis.emu import batch, jobs, tracer
        said, tasks, results = [], queue.Queue(), queue.Queue()
        tasks.put(("run", {"id": "a"}, 1.0))
        tasks.put(("stop",))
        with mock.patch.object(jobs, "use_rom", lambda rom, *_: said.append(rom)), \
                mock.patch.object(jobs, "run_job", lambda *_a, **_k: said.append("job") or {"ok": True}), \
                mock.patch.object(tracer, "Tracer", mock.MagicMock()), mock.patch.object(mesen, "Mesen", mock.MagicMock()) as m, \
                mock.patch.object(batch.os, "_exit", lambda *_: None, create=True):
            m.return_value.dll.GetMemorySize.return_value = 16
            with contextlib.suppress(Exception):            # what it writes after the job is not asked here
                batch.worker_main(1, 0, "moved.sfc", "x", 1, tasks, results, None)
        self.assertEqual(said[:2], ["moved.sfc", "job"], list(results.queue))


class Probe(unittest.TestCase):
    def test_it_tells_the_plug_in_its_rom(self):
        from snesdis.emu import jobs, probe
        seen = []

        class Stop(Exception):
            pass

        def machine(*_a, **_k):
            seen.append("machine")
            raise Stop

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(jobs, "use_rom", seen.append), \
                mock.patch.object(mesen, "Mesen", machine), self.assertRaises(Stop):
            probe.main(['{"id": "x"}', "--rom", "moved.sfc", "--out", folder])
        self.assertEqual(seen, ["moved.sfc", "machine"])


class OneMachine(unittest.TestCase):
    def test_a_second_one_is_refused(self):
        """In the DLL it would end the process without a word."""
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(mesen.Mesen, "made", "first"), \
                self.assertRaisesRegex(RuntimeError, "one emulator per process.*first"):
            mesen.Mesen(folder)


class SaveStates(unittest.TestCase):
    def setUp(self):
        self.m = object.__new__(mesen.Mesen)
        self.m._finished, self.m._on_frame, self.m._loaded = True, None, False
        self.m.dll = Core(self.m)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name

    def file(self, name, data):
        p = os.path.join(self.dir, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def test_a_state(self):
        self.m.load_state(self.file("a.mss", b"MSS..."))
        self.assertEqual(self.m.dll.machine, "from the file")

    def test_no_state(self):
        """The next job must not go on from the machine of the one before."""
        self.m.load_state(self.file("a.mss", b"MSS..."))
        for p, text in ((os.path.join(self.dir, "none.mss"), "no savestate"), (self.file("b.mss", b""), "not a savestate")):
            with self.assertRaisesRegex(RuntimeError, text):
                self.m.load_state(p)

    def test_a_state_that_was_not_written(self):
        """An old file under the name is no proof."""
        with self.assertRaisesRegex(RuntimeError, "not written"):
            self.m.save_state(self.file("a.mss", b"MSS of yesterday"))


class StartStates(unittest.TestCase):
    """mkstate --states: a script that ends before its `save`, or a step that fails."""

    def make(self, saved, boot, recipes=(), fails=()):
        """saved: {script: [states it saves]}; -> (exit text, made.json, files)"""
        def call(argv):
            opt = lambda n: argv[argv.index(n) + 1]
            if "--inputs" in argv:
                d = os.path.join(opt("--out"), "states")
                os.makedirs(d)
                for n in saved[os.path.basename(opt("--inputs"))]:
                    open(os.path.join(d, n + ".mss"), "w").close()
                return 0
            if os.path.basename(opt("--out"))[:-4] in fails:
                return 1
            open(opt("--out"), "w").close()
            return 0
        with tempfile.TemporaryDirectory() as d, mock.patch.object(mkstate.subprocess, "call", call), \
                mock.patch.object(mkstate, "boot_scripts", lambda: boot), mock.patch.object(mkstate, "made_from", lambda *a: {"rom": "1"}), \
                mock.patch.object(type(mkstate.GAME), "recipes", list(recipes)):
            text = None
            try:
                mkstate.build_recipes("x.sfc", d)
            except SystemExit as e:
                text = str(e)
            with open(os.path.join(d, "made.json"), encoding="utf-8") as f:
                note = json.load(f)
            return text, note, sorted(f for f in os.listdir(d) if f.endswith(".mss")), mkstate.up_to_date("x.sfc", d)

    def test_all(self):
        text, note, files, n = self.make({"a.inp": ["one"]}, [("a.inp", ["one"])], [("two", "one", ["frames:1"])])
        self.assertEqual((text, files, n), (None, ["one.mss", "two.mss"], 2))
        self.assertNotIn("missing", note)

    def test_script_ends_before_its_save(self):
        text, note, files, n = self.make({"a.inp": ["one"], "b.inp": ["three"]}, [("a.inp", ["one", "late"]), ("b.inp", None)],
                                         [("two", "one", []), ("four", "late", []), ("five", "three", [])], fails=("five",))
        self.assertIn("a.inp ended before its `save late`", text)
        self.assertEqual(files, ["one.mss", "three.mss", "two.mss"])
        self.assertEqual((sorted(note["states"]), sorted(note["missing"])), (files, ["five", "four", "late"]))
        self.assertEqual(n, 0)                              # not up to date: the next run tries again

    def test_only_some(self):
        """--only: these and what they are made from; what is good stays, and the whole set is not taken for made."""
        ran = []

        def call(argv):
            opt = lambda n: argv[argv.index(n) + 1]
            if "--inputs" in argv:
                ran.append(os.path.basename(opt("--inputs")))
                os.makedirs(os.path.join(opt("--out"), "states"))
                open(os.path.join(opt("--out"), "states", {"a.inp": "one", "b.inp": "three"}[ran[-1]] + ".mss"), "w").close()
                return 0
            ran.append(os.path.basename(opt("--out"))[:-4])
            open(opt("--out"), "w").close()
            return 0
        boot = [("a.inp", ["one"]), ("b.inp", None)]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(mkstate.subprocess, "call", call), \
                mock.patch.object(mkstate, "boot_scripts", lambda: boot), mock.patch.object(mkstate, "made_from", lambda *a: {"rom": "1"}), \
                mock.patch.object(type(mkstate.GAME), "recipes", [("two", "one", []), ("four", "two", []), ("five", "one", [])]):
            for only, want in ((["four"], ["a.inp", "two", "four"]), (["two"], []), (["five", "one"], ["five"]), (["three"], ["b.inp"]), (None, ["a.inp", "b.inp", "two", "four", "five"]),
                               (None, []), (["one"], [])):
                ran.clear()
                mkstate.build_recipes("x.sfc", d, only=only)
                self.assertEqual(ran, want, only)
                self.assertTrue(mkstate.done(d))
            with self.assertRaisesRegex(SystemExit, "nine: no input script and no recipe makes it"):
                mkstate.build_recipes("x.sfc", d, only=["nine"])
            mkstate.clear(d, ["one"])                       # what movedcheck.py does before it starts it again
            self.assertFalse(mkstate.done(d))
            self.assertEqual(([f for f in os.listdir(d) if f.endswith(".mss")], mkstate.good_states("x.sfc", d)), (["one.mss"], {"one"}))


class Steps(unittest.TestCase):
    """mkstate: an action that hangs gives no state."""

    def make(self, step, ready, settled):
        class Machine:
            def __init__(self, _home):
                pass

            def run(self, on_frame, n):
                for f in range(1, n + 1):
                    if on_frame(self, f):
                        return f
                return n

            def save_state(self, p):
                open(p, "w").close()
            load = set_input = close = ram = lambda self, *a, **k: None
        game = mock.Mock(confirm=(), describe_rom=lambda: "", ready=lambda w: ready, settled=lambda w: settled, room=lambda w: 0,
                         step_action=lambda kind, arg: {"do": arg} if kind == "do" else None)
        action = mock.Mock(ready=lambda w: ready)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(mkstate.mesen, "Mesen", Machine), mock.patch.object(mkstate, "GAME", game), \
                mock.patch.object(mkstate.jobs, "use_rom"), mock.patch.object(mkstate.jobs, "Action", lambda a: action):
            out = os.path.join(d, "s.mss")
            for f in (out, out[:-4] + ".json"):
                open(f, "w").close()                        # of an earlier run
            text = None
            try:
                mkstate.main(["--rom", "x.sfc", "--from", os.path.join(d, "a.mss"), "--out", out, "--timeout-frames", "100", step, "frames:3"])
            except SystemExit as e:
                text = str(e)
            left = [f for f in ("s.mss", "s.json", "s.mss.part") if os.path.exists(os.path.join(d, f))]
            if text is None:
                with open(out[:-4] + ".json", encoding="utf-8") as f:
                    text = json.load(f)["steps"][0]
            return text, left

    def test_over(self):
        self.assertEqual(self.make("do:x", True, True), ("do:x fired=1 frames=31 idle room=000", ["s.mss", "s.json"]))

    def test_never_begins(self):
        for step in ("do:x", "open:do:x"):
            text, left = self.make(step, False, False)
            self.assertIn("did not begin in 100 frames", text)
            self.assertEqual(left, [])

    def test_never_over(self):
        text, left = self.make("do:x", True, False)
        self.assertRegex(text, "NO STATE: do:x: it began and was not over in 100 frames .*open:do:x")
        self.assertEqual(left, [])

    def test_meant_to_stay_open(self):
        text, left = self.make("open:do:x", True, False)
        self.assertEqual((text, left), ("open:do:x fired=1 frames=100 open room=000", ["s.mss", "s.json"]))


class MovedCheck(unittest.TestCase):
    """movedcheck.py: what stops it, and what it says and goes on."""

    def check(self, jobs, missing={}, begins=True):
        """missing: {ROM name: {state: why}}; -> (exit status or text, what it printed, the commands)"""
        import contextlib
        import io
        from types import SimpleNamespace
        from snesdis.emu import movedcheck
        ran = []

        def start(cmd, log):
            ran.append(cmd)
            opt = lambda n: cmd[cmd.index(n) + 1]
            rc = 0
            open(log, "w").close()
            if "mkstate" in " ".join(cmd):
                bad = missing.get(os.path.basename(opt("--states")), {})
                os.makedirs(opt("--states"), exist_ok=True)
                with open(os.path.join(opt("--states"), "made.json"), "w", encoding="utf-8") as f:
                    json.dump({"from": 1, "states": {}, "missing": bad}, f)
                rc = int(bool(bad))
            elif "jobcmp" in " ".join(cmd):
                out = cmd[cmd.index("run") + 2]
                with open(log, "w", encoding="utf-8") as f:
                    f.write("the real reason\n")
                if begins:
                    open(os.path.join(out, "manifest.json"), "w").close()
                rc = int(not begins or bool(missing))
            else:
                os.makedirs(opt("--build-dir"), exist_ok=True)
                open(os.path.join(opt("--build-dir"), "g.sfc"), "w").close()
            return SimpleNamespace(wait=lambda: rc, poll=lambda: rc, returncode=rc)
        said = io.StringIO()
        with tempfile.TemporaryDirectory() as d:
            rom, lst = os.path.join(d, "o.sfc"), os.path.join(d, "l.jsonl")
            open(rom, "w").close()
            with open(lst, "w", encoding="utf-8") as f:
                f.write("".join(json.dumps(j) + "\n" for j in jobs))
            with mock.patch.object(movedcheck, "start", start), mock.patch.object(movedcheck, "ROM", rom), mock.patch.object(movedcheck, "inputs_of", lambda *a: {}), \
                    mock.patch.object(movedcheck, "passed", lambda x: None), mock.patch.object(movedcheck, "note_passed", lambda *a: None), \
                    mock.patch.object(movedcheck, "P", mock.Mock(output=lambda e: "g.sfc")), mock.patch.object(jobcmp, "harness_shas", lambda: {}), \
                    mock.patch.object(jobcmp, "job_sha", lambda j: self.sha), mock.patch.object(mkstate, "made_from", lambda *a: 1), \
                    mock.patch.object(movedcheck.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="", returncode=0)), contextlib.redirect_stdout(said):
                try:
                    rc = movedcheck.main([os.path.join(d, "x"), "--list", lst, "--layout", "rot=rotate"])
                except SystemExit as e:
                    rc = str(e)
            ids = [c[c.index("--ids") + 1][1:] for c in ran if "--ids" in c]
            for i, p in enumerate(ids):
                with open(p, encoding="utf-8") as f:
                    ids[i] = f.read().split()
        return rc, said.getvalue(), ran, ids

    sha = "1"
    JOBS = [{"id": "a", "frames": 5, "state": "s/one.mss"}, {"id": "b", "frames": 5, "state": "s/two.mss"}, {"id": "c", "frames": 5}]

    def test_the_states_the_jobs_use(self):
        rc, _said, ran, ids = self.check(self.JOBS)
        self.assertEqual((rc, ids), (0, []))
        self.assertEqual([c[c.index("--only") + 1] for c in ran if "--only" in c], ["one,two"] * 2)
        self.assertFalse(any("--only" in c for c in self.check(self.JOBS[2:])[2]))

    def test_a_bad_list(self):
        rc, _said, ran, _ids = self.check([{"id": "a", "frames": 5}, {"id": "a", "frames": 5}])
        self.assertRegex(rc, r"l\.jsonl:\n  a: the id is used twice")
        self.assertEqual(ran, [])                           # before anything is built
        with mock.patch.object(self, "sha", None):
            self.assertRegex(self.check(self.JOBS[2:])[0], "c: input or battery file not found")

    def test_a_run_that_does_not_begin(self):
        rc, said, _ran, _ids = self.check(self.JOBS, begins=False)
        self.assertIn("did not begin", rc)
        self.assertIn("the real reason", said)

    def test_a_state_the_original_does_not_give(self):
        rc, said, ran, ids = self.check(self.JOBS, {"base": {"one": "a step failed"}})
        self.assertEqual((rc, ids), (1, [["b", "c"]]))
        self.assertIn("NO START STATE one on the original: a step failed; 1 job(s) begin there", said)
        self.assertEqual([c[c.index("--only") + 1] for c in ran if "--only" in c], ["one,two", "two"])

    def test_a_state_a_moved_rom_does_not_give(self):
        rc, said, ran, ids = self.check(self.JOBS, {"rot": {"two": "a step failed"}})
        self.assertEqual((rc, ids), (1, []))
        self.assertIn("NO START STATE two on rot: a step failed; 1 job(s) begin there", said)
        self.assertTrue(any("--wait-states" in c for c in ran))


class Orphans(unittest.TestCase):
    """The workers of `jobcmp.py run` learn from a pipe that it has ended."""
    def test_killed_driver(self):
        """A process that waits as a worker does ends when the one that started it is killed."""
        worker = "import sys; from snesdis.emu import jobcmp; g = jobcmp.end_of(sys.stdin.fileno()); print('up', flush=True); print(g.wait(60), flush=True)"
        driver = ("import subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', %r], stdin=subprocess.PIPE); time.sleep(60)" % worker)
        p = subprocess.Popen([sys.executable, "-c", driver], env=ENV, stdout=subprocess.PIPE, text=True)
        with p.stdout:
            self.assertEqual(p.stdout.readline().strip(), "up")
            p.kill()
            p.wait()
            self.assertEqual(p.stdout.readline().strip(), "True")

    def test_worker_that_is_done(self):
        """It ends as any program does while the run still holds the pipe; an exit status other than 0 is a crash to `run`."""
        worker = "import sys; from snesdis.emu import jobcmp; jobcmp.end_of(sys.stdin.fileno()); print('done')"
        p = subprocess.Popen([sys.executable, "-c", worker], env=ENV, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with p.stdin, p.stdout, p.stderr:
            self.assertEqual((p.wait(60), p.stdout.read().strip(), p.stderr.read()), (0, "done", ""))

    def test_open_pipe(self):
        r, w = os.pipe()
        with os.fdopen(r, "rb") as f:
            gone = jobcmp.end_of(f.fileno())
            self.assertFalse(gone.wait(0.1))
            os.close(w)
            self.assertTrue(gone.wait(10))


class WorkRam(unittest.TestCase):
    """The channel wram_safe of jobcmp."""
    ROWS = "# rom 12\n# id\tframes\tvideo\tapu\tspc\tmap\tppu\tspcio%s\nj\t20\t=\t=\t=\t=\t=\t=%s\n"

    def result(self, *changed, cols=12):
        import numpy as np
        a = np.zeros((20, cols), dtype=np.uint64)
        b = a.copy()
        for frame, col in changed:
            b[frame - 1, col] = 1
        return jobcmp.compare(a, b, "", "")

    def test_ranges(self):
        from snesdis.emu import run
        self.enterContext(mock.patch.object(ram, "M", HIROM))                              # not the map of the game the test runs in
        with mock.patch.object(run, "DEFAULT_WRAM_EXCLUDE", "0100-01FF,1FF00-1FFFF"):
            self.assertEqual(jobcmp.safe_ranges(), [(0, 0x100), (0x200, 0x1FF00)])
        with mock.patch.object(run, "DEFAULT_WRAM_EXCLUDE", None):
            self.assertIsNone(jobcmp.safe_ranges())

    def test_shown_and_judged(self):
        c = self.result((5, 11), (9, 11))
        self.assertEqual(c["wram_safe"], [2, 5])
        self.assertEqual((jobcmp.differs(c), jobcmp.differs(c, True)), (False, True))
        self.assertRegex(jobcmp.line(c), r"^identical .*wram_safe 2 from 5, not judged$")
        self.assertRegex(jobcmp.line(c, True), r"^differ: wram_safe 2 from 5$")
        self.assertEqual((jobcmp.result_row(c)[1:], jobcmp.result_row(c, True)[1:]), (["="] * 6, ["="] * 6 + ["2@5"]))
        old = self.result((5, 0), cols=11)
        self.assertNotIn("wram_safe", old)
        self.assertEqual(jobcmp.result_row(old, True)[-1], "-")

    def summary(self, c, *args, rows=None):
        with tempfile.TemporaryDirectory() as d:
            man = {"roms": {"base": {"rom": "0"}, "rot": {"rom": "12"}}, "jobs": {"j": "1"}}
            with open(os.path.join(d, "manifest.json"), "w") as f:
                json.dump(man, f)
            with open(os.path.join(d, "results_0.jsonl"), "w") as f:
                f.write(json.dumps({"id": "j", "a": {}, "part": ["rot"], "wall": 1, "rot": dict(c, b={})}) + "\n")
            with open(os.path.join(d, "e.tsv"), "w") as f:
                f.write(rows or "")
            said = io.StringIO()
            with contextlib.redirect_stdout(said):
                rc = jobcmp.main(["summary", d, "--b", "rot", *(["--expect", os.path.join(d, "e.tsv")] if rows else []), *args])
            return rc, said.getvalue()

    def test_expected_results(self):
        """A file without the column says nothing about it, unless --wram asks; one with it is compared."""
        same, other = self.result(), self.result((5, 11))
        old, new = self.ROWS % ("", ""), self.ROWS % ("\twram_safe", "\t1@5")
        self.assertEqual([self.summary(c, rows=old)[0] for c in (same, other)], [0, 0])
        self.assertEqual([self.summary(c, "--wram", rows=old)[0] for c in (same, other)], [0, 1])
        self.assertEqual([self.summary(c, rows=new)[0] for c in (same, other)], [1, 0])
        self.assertIn("was not recorded", self.summary(self.result(cols=11), "--wram")[1])

    def test_channels_that_are_not_judged(self):
        row = lambda jid, *v: "\t".join((jid,) + v) + "\n"
        c = self.result((5, 0))                              # another picture in frame 5
        for cells, rc in (("? ? = = = = =", 0), ("? = ? ? ? ? ?", 1), ("? ?@5 = = = = =", 0), ("? ?@6 = = = = =", 1)):
            for jid in "*", "j":
                with self.subTest(cells, row=jid):
                    self.assertEqual(self.summary(c, rows=row(jid, *cells.split()))[0], rc)
        self.assertIn("1 with a difference in a channel that is not judged", self.summary(c, rows=row("*", *"? ? = = = = =".split()))[1])
        self.assertEqual(self.summary(c, rows=row("*", *["?"] * 7) + row("j", *["?"] + ["="] * 6))[0], 1)        # its own row counts
        with self.assertRaisesRegex(SystemExit, "neither"):
            self.summary(c, rows=row("*", *"? ?5 = = = = =".split()))

    def test_recorded_rows_of_a_sample(self):
        """Those in the files of its lists; when it has a file of its own, that one alone."""
        with tempfile.TemporaryDirectory() as d:
            def write(name, text):
                with open(os.path.join(d, name), "w") as f:
                    f.write(text)
                return os.path.join(d, name)
            job = json.dumps({"id": "j", "frames": 20}) + "\n"
            write("one.jsonl", job)
            write("two.jsonl", job.replace('"j"', '"k"'))
            sample = write("few.txt", "one.jsonl j\ntwo.jsonl k\n")
            write("manifest.json", json.dumps({"roms": {"base": {"rom": "0"}, "rot": {"rom": "12"}}, "jobs": {i: jobcmp.job_sha({"id": i, "frames": 20}) for i in "jk"}}))
            write("results_0.jsonl", "".join(json.dumps({"id": i, "a": {}, "part": ["rot"], "wall": 1, "rot": dict(self.result(*c), b={})}) + "\n"
                                             for i, c in (("j", [(5, 0)]), ("k", []))))

            def summary():
                with contextlib.redirect_stdout(io.StringIO()) as said:
                    rc = jobcmp.main(["summary", d, "--list", sample, "--b", "rot", "--expect", "auto"])
                return rc, said.getvalue()
            same, picture = "*\t?\t=\t=\t=\t=\t=\t=\n", "j\t?\t?@5\t=\t=\t=\t=\t=\n"
            one, two = write("one_rot.tsv", same), write("two_rot.tsv", same)
            self.assertEqual(jobcmp.expected_files(sample, "rot"), [one, two])
            self.assertEqual(summary()[0], 1)
            write("one_rot.tsv", same + picture)
            rc, said = summary()
            self.assertEqual(rc, 0, said)
            self.assertIn("2 as expected, 0 not, 1 with a difference in a channel that is not judged", said)
            os.remove(two)
            write("one_rot.tsv", same)
            own = write("few_rot.tsv", same + picture)
            self.assertEqual(jobcmp.expected_files(sample, "rot"), [own])
            self.assertEqual(summary()[0], 0, summary()[1])
            write("few_rot.tsv", same)
            self.assertEqual(summary()[0], 1)


class DefaultLayouts(unittest.TestCase):
    """movedcheck: which moved ROMs are played when none are named."""

    def layouts(self, mapping):
        from snesdis.emu import movedcheck
        with mock.patch.object(movedcheck, "M", mapping):
            return movedcheck.default_layouts()

    def test_by_cartridge(self):
        from snesdis.build.build import NOTHING, instead
        kinds, other = self.layouts(HIROM)
        self.assertEqual(kinds, {"rot": "rotate", "pad": "pad=16,data=16"})
        self.assertEqual(instead("pad", NOTHING, other)[:2], ("shuffle", "shuffle=1"))
        kinds, other = self.layouts(Mapping("sa1", 0x100000))
        self.assertEqual(kinds, {"even": "shuffle=1,keep=2", "pad": "pad=16,data=16"})
        self.assertEqual(instead("pad", NOTHING, other)[:2], ("even2", "shuffle=2,keep=2"))
        self.assertIsNone(instead("even", NOTHING, other))


class SameReads(unittest.TestCase):
    """samereads: which places of the ROM an instruction reads in the original and in a moved ROM."""

    CODE, TABLE, MOVED = 0x100, 0x400, 0x40           # the table lies 0x40 further on in the moved ROM, the code 0x10

    @staticmethod
    def key(place, width, pc):
        return place << 26 | width << 24 | pc

    def back(self, o):
        for at, new, n in ((self.CODE, self.CODE + 0x10, 0x20), (self.TABLE, self.TABLE + self.MOVED, 0x20)):
            if new <= o < new + n:
                return at + o - new
        return -1 - o

    def compared(self, *places):
        pc = [samereads.M.canon(o) for o in (self.CODE, self.CODE + 0x10)]
        a = samereads.split([self.key(self.TABLE + 2 * i, 2, pc[0]) for i in range(3)])
        return samereads.compare(a, samereads.split([self.key(o, 2, pc[1]) for o in places], self.back))

    def test_the_same_table_in_another_place(self):
        t = self.TABLE + self.MOVED
        self.assertEqual(self.compared(t, t + 2, t + 4), ({}, {}))

    def test_an_address_that_stayed(self):
        t = self.TABLE + self.MOVED
        outside, other = self.compared(t, t + 2, self.TABLE + 4)         # where the third word was: nothing is there now
        self.assertEqual((outside, other), ({self.CODE: {-1 - self.TABLE - 4}}, {}))
        text = samereads.report({("sa1", self.CODE): {"job": (outside[self.CODE], set(), set())}}, 1, 3, 1)
        self.assertRegex(text[1], r"\(SA-1\)  reads .* of the moved ROM; in 1 job\(s\): job")

    def test_another_entry(self):
        t = self.TABLE + self.MOVED
        outside, other = self.compared(t, t + 2, t + 6)
        self.assertEqual((outside, other), ({}, {self.CODE: ({self.TABLE + 6}, {self.TABLE + 4})}))
        text = samereads.report({("main", self.CODE): {"job": (set(),) + other[self.CODE]}}, 1, 3, 1)
        self.assertRegex("\n".join(text), r"outside: 0 instruction.*\nother: 1 instruction.*\n.*also reads .*; does not read ")

    def test_code_in_ram_keeps_its_address(self):
        k = [self.key(self.TABLE, 1, 0x7E2000)]
        self.assertEqual(samereads.split(k), {(samereads.RAM + 0x7E2000, 1, self.TABLE)})
        self.assertEqual(samereads.show(samereads.RAM + 0x7E2000), "RAM 7E:2000")


class FirstDifference(unittest.TestCase):
    """firstdiff: the jobs of a results folder, grouped by where they leave the path."""

    def text(self, stream):
        """[(address, instruction, A, effective address)] -> a log as diverge writes it"""
        return "".join("%06X  %06X $EA             %-20s A:%04X X:0000 Y:0000 S:01FF D:0000 DB:80 P:nvmxdizc 00%s\n" % (
            pc, pc, t, a, " [$%06X]" % ea if ea else "") for pc, t, a, ea in stream)

    def group(self, a, b, frame=1):
        def popen(argv, **kw):
            _job, rom, _state, start, _frames, out = argv[-6:]
            log = a if rom == "a" else b
            with open(out, "w", encoding="utf-8") as f:             # one for all, or {frame: the log that begins there or before the next}
                f.write(self.text(log if isinstance(log, list) else log[min(log, key=lambda n: abs(n - int(start)))]))
            with open(out + ".wram", "wb") as f:
                f.write(bytes(0x20000))
            return mock.Mock(wait=lambda: 0)
        back = mock.Mock(side_effect=lambda o: o, pieces=[(0, 0x100000, 0)])
        real = open

        def opened(p, *x, **kw):
            return io.BytesIO(self.rom) if p in ("a", "b") else real(p, *x, **kw)
        self.rom = bytearray(HIROM.size)
        self.rom[0x9004:0x9006] = b"\x85\x10"
        self.rom[0x9006:0x9009] = b"\x8D\x18\x21"
        with tempfile.TemporaryDirectory() as d, mock.patch.object(diverge, "M", HIROM), mock.patch.object(diverge, "Back", lambda rom: back), \
                mock.patch.object(diverge, "handlers", lambda rom: set()), mock.patch.object(firstdiff.subprocess, "Popen", popen), \
                mock.patch("builtins.open", opened):
            return firstdiff.one({"id": "j", "state": "x.mss"}, "a", "b", ("s", "s"), frame, os.path.join(d, "w"))

    HEAD = [(0x809000, "NOP", 0, None), (0x809001, "LDA $C12000", 0, 0xC12000)]
    TAIL = [(0x809010 + i, "NOP", 0, None) for i in range(12)]

    def test_another_path(self):
        a = self.HEAD + [(0x809005, "BNE $809010", 7, None)] + self.TAIL
        b = self.HEAD + [(0x809005, "BNE $809010", 9, None), (0x809040, "RTS", 9, None)] + [(0x80A000 + i, "NOP", 9, None) for i in range(60)]
        self.assertEqual(self.group(a, b).split(), "809005 BNE $809010 -> 809010 value from 809001 LDA $C12000".split())

    def test_a_short_detour(self):
        a = self.HEAD + self.TAIL
        b = self.HEAD + [(0x809040, "STA $20", 0, 0x20), (0x809042, "NOP", 0, None)] + self.TAIL
        self.assertEqual(self.group(a, b), "short detours only")

    def test_another_picture(self):
        a, b = (self.HEAD + [(0x809004, "STA $10", v, 0x10), (0x809006, "STA $2118", v, 0x802118)] + self.TAIL for v in (7, 9))
        self.assertEqual(self.group(a, b), "the same instructions, other bytes to $2118 by 809006, stored by 809006 STA $2118")
        self.assertEqual(self.group(a, a), "the same instructions, other data")

    def test_another_picture_from_before(self):
        """The bytes were sent long before the frame that shows them: the log begins earlier until they are in it."""
        a, b = ({0: self.HEAD + self.TAIL, 86: self.HEAD + [(0x809004, "STA $10", v, 0x10), (0x809006, "STA $2118", v, 0x802118)] + self.TAIL} for v in (7, 9))
        self.assertEqual(self.group(a, b, 100), "the same instructions, other bytes to $2118 by 809006, stored by 809006 STA $2118")

    def test_which_jobs(self):
        c = {"video": [0, 0], "apu": [0, 0], "spc": [0, 0], "map": [0, 0], "ppu": [0, 0], "spcio": [0, 3], "frames": 9, "len_a": 9, "len_b": 9}
        recs = {i: ([{"rot": dict(c, **kw)}], []) for i, kw in {
            "same": {}, "late": {"video": [2, 7], "ppu": [3, 5]}, "short": {"len_b": 8, "frames": 8}, "sound": {"spcio": [1, 4, 2]}}.items()}
        self.assertEqual(firstdiff.differing(recs, "rot"), {"late": 5, "short": 8, "sound": 4})
        self.assertEqual(firstdiff.differing(recs, "rot", {"late"}), {"late": 5})
        self.assertEqual(firstdiff.differing(recs, "pad"), {})
        self.assertEqual(firstdiff.differing(recs, "rot", channels=("video",)), {"late": 7, "short": 8})
        self.assertEqual(firstdiff.differing(recs, "rot", channels=("spcio",)), {"short": 8, "sound": 4})


@unittest.skipUnless(toyrom.have_toolchain(), "ca65/ld65 are not installed")
class Moved(unittest.TestCase):
    def setUp(self):
        self.g = toyrom.Game(["seed 00:8000 m8 x8 t1 entry", "hook $0125 m8 x16"])
        self.addCleanup(self.g.close)
        for cmd in ("trace", "reloc"):
            code, out = self.g.run(cmd)
            self.assertEqual(code, 0, out)

    def moved(self, *kinds):
        code, out = self.g.run("build", "--build-dir", "build/m", "-q", "--moved", *kinds)
        return code, out.rstrip().splitlines()[-1]

    def test_one_line_for_both(self):
        self.assertEqual(self.moved(), (0, "MOVED BUILDS OK: rot, pad"))
        self.assertTrue(os.path.isfile(os.path.join(self.g.root, "build", "m-pad", "shift-map.tsv")))
        # the one that fails comes first, and what is said last is not the OK of the other
        self.assertEqual(self.moved("rot=nonsense", "pad=pad=16"), (1, "MOVED BUILDS FAILED: rot (OK: pad)"))

    def test_the_makefile_of_a_new_game(self):
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "kit", "template", "Makefile"), encoding="utf-8") as f:
            self.assertIn("--moved", f.read().split("\nmoved:")[1].split("\n\n")[0])


if __name__ == "__main__":
    unittest.main()
