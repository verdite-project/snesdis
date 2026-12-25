"""faults.py -- do the job lists find relocation bugs? Put known ones back and see which jobs notice.

    python tools/emu/faults.py pick --rom DIR [--layout NAME] --seed N --out FILE     made-up faults, at random
    python tools/emu/faults.py build FAULTS DIR --rom NAME=DIR ... [--workers N] [--ids ...]   their ROMs and start states
    python tools/emu/faults.py record LIST... --states DIR [--workers N]              what each job reads, and when
    python tools/emu/faults.py touch FAULTS LIST... --states DIR [--ids ...]          which jobs can notice a fault at all
    python tools/emu/faults.py play FAULTS LIST... DIR --states DIR [--workers N] [--max N] [--full]
    python tools/emu/faults.py table FAULTS LIST... DIR                               fault by list: who catches it
    python tools/emu/faults.py choose FAULTS LIST... DIR --states DIR --rom NAME=DIR ... --frames N --out FILE
    python tools/emu/faults.py fields LIST... --states DIR --rom NAME=DIR ...         address fields a list reads

A list of jobs that covers much code need not find a wrong pointer. This tool measures it: a moved ROM
with one fault in it is played with the jobs, and a job **catches** the fault when it does not give its
recorded row (LIST_<layout>.tsv) or does not do what it must (`require`).

**FAULTS** is a text file with tab-separated columns: id, group, layout, edits, why. The layout is the name
of the moved ROM the fault is put into. `group` says what the fault is for: `known` (a bug that was there
once), `choose` (made up, the jobs are chosen by it), `measure` (made up, never looked at when choosing:
only these say how good the choice is). Edits, separated by `; `:

    old ADDR LEN            the bytes at ADDR (original address) hold what the original holds: an address nobody
                            marked as one
    bank ADDR BB            the 16-bit word at ADDR was taken for an address in bank BB: the wrong bank, or a
                            plain number that is no address
    db FILE - LINE          the database without a line (its start is enough), as the build reads it; the ROM is
    db FILE + LINE          then built with `--shift`, so the layout can be another one
    db FILE ~ OLD => NEW    a line of it with other text

A fault made with `old` or `bank` changes a copy of the moved ROM, so its rows can be held against
the recorded ones exactly. After a `db` edit things may stand elsewhere, and a row that differs only by timing
is no catch: look at it. The strict check of the build is run on such a ROM, and its verdict kept.

`record` plays the original once and notes for every job the first frame (in steps of 30) at which each
byte of the ROM was executed or read, by CPU or DMA. A job that never touches the bytes of a fault plays the
same on the faulty ROM as on the good one, so `play` leaves it out, and a fault no job touches is caught by no
job: that needs no run. `play` stops a job at the first frame that rules its recorded row out.

`choose` takes the cheapest jobs that catch every fault of the groups `known` and `choose` that any job
catches, then fills up to --frames with the starts of jobs that read the most address fields nothing chosen
reads. The faults of `measure` are only counted.
"""
import argparse
import collections
import heapq
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time

from snesdis.cli import command
from snesdis.emu import jobcmp
from snesdis.emu.env import M, P, ROM, ROOT

STEP = 30                               # frames between two looks at the code/data log and at the hashes
GROUPS = ("known", "choose", "measure")
# address kinds of shiftcheck.py that a person or a rule has to find (not the operands the decoder labels)
OPERANDS = {"imm": ("imm16", "imm16-1", "imm-lo", "imm-hi"), "base": ("long", "abs", "abs-label"), "code": ("jumptable",)}
DATA = ("ptr16", "ptr24", "codec16", "codec24", "packed24")
SIZE = {"long": 3, "ptr24": 3, "codec24": 3, "packed24": 3, "imm-lo": 1, "imm-hi": 1}


# ---- the fault file and the faulty ROMs ---------------------------------------------------------

def load_faults(path, ids=None):
    out = []
    with open(path, encoding="utf-8") as f:
        for n, l in enumerate(f, 1):
            if not l.strip() or l.startswith("#"):
                continue
            t = l.rstrip("\n").split("\t")
            if len(t) != 5 or t[1] not in GROUPS or t[0] in [x["id"] for x in out]:
                raise SystemExit("%s line %d: expected id, group (%s), layout, edits, why; every id once" % (path, n, ", ".join(GROUPS)))
            out.append({"id": t[0], "group": t[1], "layout": t[2], "edits": [parse_edit(e) for e in t[3].split("; ")], "why": t[4]})
    if ids:
        want = jobcmp.want_ids(ids)
        out = [x for x in out if x["id"] in want]
    return out


def parse_edit(text):
    kind, _, rest = text.strip().partition(" ")
    if kind in ("old", "bank"):
        a, b = rest.split()
        return kind, int(a.replace(":", ""), 16), int(b, 10 if kind == "old" else 16)
    if kind == "db":
        fn, op, arg = rest.split(" ", 2)
        if op in "+-":
            return kind, fn, op, arg
        if op == "~" and " => " in arg:
            return (kind, fn, op) + tuple(arg.split(" => ", 1))
    raise SystemExit("unknown edit %r" % text)


def places(fault):
    """[(offset in the original, length)] of the bytes a fault changes; None for a fault of the layout."""
    if any(e[0] == "db" for e in fault["edits"]):
        return None
    return [(M.rom_off(e[1]), e[2] if e[0] == "old" else 2) for e in fault["edits"]]


def patch(rom, base, image, edits):
    """The bytes of a moved ROM with the edits `old` and `bank` in it. image(address of the original) ->
    file offset in the moved ROM."""
    out = bytearray(rom)
    for kind, a, x in edits:
        o = M.rom_off(a)
        if kind == "old":
            for i in range(x):
                out[image(a + i)] = base[o + i]
        else:
            v = image(x << 16 | base[o] | base[o + 1] << 8)
            if v is None:
                raise ValueError("%06X: its value is no address in bank %02X" % (a, x))
            v = M.canon(v)
            out[image(a)], out[image(a + 1)] = v & 0xFF, v >> 8 & 0xFF
    return bytes(out)


def edit_db(folder, edits):
    for _, fn, op, *arg in edits:
        p = os.path.join(folder, *fn.split("/"))
        with open(p, encoding="utf-8") as f:
            ls = f.read().split("\n")
        if op == "+":
            ls.insert(len(ls) - 1, arg[0])
        else:
            hit = [i for i, l in enumerate(ls) if (l.startswith(arg[0]) if op == "-" else arg[0] in l)]
            if len(hit) != 1:
                raise SystemExit("%s: %d lines match %r" % (fn, len(hit), arg[0]))
            ls[hit[0]:hit[0] + 1] = [] if op == "-" else [ls[hit[0]].replace(arg[0], arg[1])]
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(ls))


def pool(cmds, n):
    """Run [(key, command, log, environment)], n at a time; yields (key, exit status)."""
    todo, running = list(cmds), {}
    while todo or running:
        while todo and len(running) < n:
            key, cmd, log, env = todo.pop(0)
            f = open(log, "a", encoding="utf-8")
            running[key] = (subprocess.Popen(cmd, cwd=ROOT, stdout=f, stderr=subprocess.STDOUT, env=env), f)
        time.sleep(0.1)
        for k, (p, f) in list(running.items()):
            if p.poll() is not None:
                f.close()
                del running[k]
                yield k, p.returncode


def rom_dirs(specs):
    return {s.partition("=")[0]: s.partition("=")[2] for s in specs}


def build(a):
    from snesdis.emu import jobs
    dirs, base = rom_dirs(a.rom), P.read_rom()
    good, trees = {}, []
    todo = []
    for x in load_faults(a.faults, a.ids):
        d = os.path.join(a.dir, x["id"], "rom")
        os.makedirs(d, exist_ok=True)
        out = os.path.join(d, P.output("sfc"))
        if os.path.exists(out):
            todo.append(x)
            continue
        src = dirs[x["layout"]]
        if any(e[0] == "db" for e in x["edits"]):
            db = os.path.join(a.dir, x["id"], "db")
            shutil.rmtree(db, ignore_errors=True)
            shutil.copytree(P.db_dir, db)
            edit_db(db, x["edits"])
            spec = a.shift and rom_dirs(a.shift).get(x["layout"])
            if not spec:
                raise SystemExit("%s builds a ROM: give --shift %s=SPEC" % (x["id"], x["layout"]))
            trees.append((x["id"], d, spec, dict(os.environ, **{P.var("DB"): db})))
        else:
            if x["layout"] not in good:
                with open(os.path.join(src, P.output("sfc")), "rb") as f:
                    good[x["layout"]] = f.read()
            sm = jobs.load_shift_map(os.path.join(src, "shift-map.tsv"))
            rom = patch(good[x["layout"]], base, sm.image, x["edits"])
            if rom == good[x["layout"]]:
                raise SystemExit("%s: the ROM is the good one: that address does not move in %s" % (x["id"], x["layout"]))
            shutil.copyfile(os.path.join(src, "shift-map.tsv"), os.path.join(d, "shift-map.tsv"))
            with open(out, "wb") as f:
                f.write(rom)
        todo.append(x)
    # what the database derives (reloc.py) is made anew, as after an edit; then the build with its check, and the
    # checks of `make check` that an edit can fail. A build uses every processor.
    steps = (("reloc", 4, lambda d, spec: ()), ("build", 2, lambda d, spec: ("--build-dir", d, "--shift", spec, "-q")),
             ("unreadfill", 4, lambda d, spec: ("--check",)), ("lint", 4, lambda d, spec: ()))
    said = {t[0]: [] for t in trees}
    for step, n, args in steps:
        for k, rc in pool([(i, command(step, *args(d, spec)), os.path.join(a.dir, i, step + ".log"), env) for i, d, spec, env in trees], n):
            with open(os.path.join(a.dir, k, step + ".log"), encoding="utf-8", errors="replace") as f:
                warns = re.findall(r"\b[1-9][0-9]* warning\(s\)", f.read()) if step == "lint" else []
            if rc or warns:
                said[k].append("%s (%s)" % (step, warns[0] if warns and not rc else "fails"))
    for k, bad in said.items():
        print("%-24s %s" % (k, "seen without playing: " + ", ".join(bad) if bad else "every check without the emulator passes"), flush=True)
    cmds = []
    for x in todo if a.workers else ():     # --workers 0: the ROMs only
        r = os.path.join(a.dir, x["id"], "rom", P.output("sfc"))
        if os.path.exists(r):
            cmds.append((x["id"], command("emu mkstate", "--rom", r, "--states", os.path.join(a.dir, x["id"], "states")),
                         os.path.join(a.dir, x["id"], "states.log"), None))
    for k, rc in pool(cmds, a.workers):
        print("%-24s start states %s" % (k, "made" if rc == 0 else "NOT made (exit %d): caught there" % rc), flush=True)
    return 0


# ---- made-up faults ------------------------------------------------------------------------------

def areas():
    """[(start offset, subsystem)] from db/layout.txt, sorted."""
    out = []
    with open(os.path.join(P.db_dir, "layout.txt"), encoding="utf-8") as f:
        for l in f:
            m = re.match(r"([0-9A-F]{2}:[0-9A-F]{4})\s+(\S+)\s+\S+\.s\b", l)
            o = M.rom_off(int(m[1].replace(":", ""), 16)) if m else None
            if o is not None:
                out.append((o, m[2]))
    return sorted(out)


def read_fields(folder):
    """[(field offset in the original, kind, value changed)] of a moved build (shift-fields.tsv)."""
    out = []
    with open(os.path.join(folder, "shift-fields.tsv"), encoding="utf-8") as f:
        for l in f:
            t = l.split()
            if not l.startswith("#") and len(t) == 5:
                out.append((M.rom_off(int(t[1].replace(":", ""), 16)), t[2], t[4] == "1"))
    return sorted({x for x in out if x[0] is not None})        # without the fields of programs in RAM


def runs_of(offs, most=32):
    """Sorted offsets cut into tables: neighbours at one distance (at most `most` bytes) belong together."""
    out, cur = [], []
    for o in offs:
        if len(cur) == 1 and o - cur[0] <= most or len(cur) > 1 and o - cur[-1] == cur[1] - cur[0]:
            cur.append(o)
        else:
            if cur:
                out.append(cur)
            cur = [o]
    return out + [cur] if cur else out


def pick(a):
    """Made-up faults of the kinds seen in practice, spread over the subsystems: first a subsystem that has the
    kind, then one of its fields."""
    import bisect
    from snesdis.emu import jobs
    rng = random.Random(a.seed)
    ar = areas()
    starts = [x[0] for x in ar]
    module = lambda o: ar[max(0, bisect.bisect_right(starts, o) - 1)][1]
    show = lambda o: "%02X:%04X" % (M.canon(o) >> 16, M.canon(o) & 0xFFFF)
    base = P.read_rom()
    sm = jobs.load_shift_map(os.path.join(a.rom, "shift-map.tsv"))
    with open(os.path.join(a.rom, P.output("sfc")), "rb") as f:
        moved = f.read()
    fields = [x for x in read_fields(a.rom) if x[2]]
    word = lambda o: base[o] | base[o + 1] << 8
    data = [x for x in fields if x[1] in DATA and SIZE.get(x[1], 2) == 2]
    pools = {k: [(o, kind) for o, kind, _ in fields if kind in v] for k, v in OPERANDS.items()}
    pools["word"] = [(o, k) for o, k, _ in fields if k in DATA]
    table = {}
    for k in DATA:
        for r in runs_of([o for o, kk, _ in fields if kk == k]):
            if len(r) > 2:
                for o in r:
                    table[o] = (r, k)
    pools["table"] = [(r[0], k) for r, k in {id(v[0]): v for v in table.values()}.values()]
    banks = sorted({M.bank_of(o) for o, _, _ in data})
    pools["bank"] = [(o, k) for o, k, _ in data]
    numbers = []
    with open(os.path.join(a.rom, "shift-report.txt"), encoding="utf-8") as f:
        for l in f:
            m = re.match(r"(imm-code|imm-data|data-ptr)\t([0-9A-F]{2}:[0-9A-F]{4})\t", l)
            o = M.rom_off(int(m[2].replace(":", ""), 16)) if m else None
            if o is not None:
                numbers.append((o + (m[1] != "data-ptr"), m[1]))
    pools["number"] = numbers
    counts = {"imm": 8, "base": 6, "code": 4, "word": 8, "table": 6, "bank": 6, "number": 4}
    counts.update({k: int(v) for k, _, v in (s.partition("=") for s in a.count)})
    lines, used = [], set()                 # used: bytes of a fault that is there: none is made twice
    if os.path.exists(a.out):
        used = {b for x in load_faults(a.out) for o, n in places(x) or () for b in range(o, o + n)}
    for cls in sorted(counts):
        by = collections.defaultdict(list)
        for x in pools[cls]:
            by[module(x[0])].append(x)
        got, mods, tries = [], [], 0
        while len(got) < counts[cls] and by and tries < 1000:
            tries += 1
            if not mods:
                mods = sorted(by)
                rng.shuffle(mods)
            mod = mods.pop()
            o, kind = rng.choice(by[mod])
            n = SIZE.get(kind, 2)
            mine = {b for x in (table[o][0] if cls == "table" else [o]) for b in range(x, x + n)}
            if mine & used:
                continue
            if cls in ("bank", "number"):
                b = M.bank_of(o) if cls == "number" else rng.choice(banks)
                v, at = sm.image(b << 16 | word(o)), sm.off(o)
                if v is None or M.canon(v) & 0xFFFF in (word(o), moved[at] | moved[at + 1] << 8):
                    continue                # not to be told from a number, or right after all
                ed = "bank %s %02X" % (show(o), b)
            elif cls == "table":
                ed = "; ".join("old %s %d" % (show(x), n) for x in table[o][0])
            else:
                ed = "old %s %d" % (show(o), n)
            used |= mine
            got.append("%s\t%%s\t%s\t%s\t%s" % ("%s_%s_%s_%s" % (a.layout, cls, mod, show(o).replace(":", "")), a.layout, ed, kind))
        rng.shuffle(got)
        lines += [l % GROUPS[1 + (i + len(lines)) % 2] for i, l in enumerate(got)]
    with open(a.out, "a", encoding="utf-8", newline="\n") as f:
        f.write("".join(l + "\n" for l in lines))
    print("%s: %d faults added (seed %d)" % (a.out, len(lines), a.seed))
    return 0


# ---- what a job touches, and when ----------------------------------------------------------------

def store_of():
    from snesdis.emu import mesen
    return jobcmp.BaseStore(jobcmp.store_dir(), jobcmp._sha(ROM), jobcmp._sha(mesen.DLL_PATH), jobcmp.harness_shas())


def key_of(st, job, states):
    return st.key(job, jobcmp._sha(os.path.join(states, "base", os.path.basename(job["state"]))) if job.get("state") and not job.get("sram") else None)


def touch_path(key):
    return os.path.join(jobcmp.store_dir(), "touch", key[:2], key + ".npz")


def load_touch(key):
    """uint16 per ROM byte: the step (1 = the first STEP frames) at which the job first touched it, 0 = never."""
    import numpy as np
    with np.load(touch_path(key)) as z:
        out = np.zeros(M.size, dtype=np.uint16)
        out[z["off"]] = z["step"]
        return out, int(z["met"])


def watched(m, look):
    """Make the next m.run() of a job call look(frame) after every frame; it may return True to stop."""
    real = type(m).run

    def run(on_frame, n, **kw):
        if n == 1:                          # the frame before the trace of a run from power-on
            return real(m, on_frame, n, **kw)
        return real(m, lambda mm, f: bool(on_frame(mm, f)) | bool(look(f)), n, **kw)
    m.run = run


class Player:
    """One emulator that plays jobs on any ROM with somebody looking on."""

    def __init__(self, home):
        from snesdis.emu import jobs, mesen
        self.m = mesen.Mesen(home)
        self.home = home
        self.first = True
        lua = jobcmp._lua
        jobcmp._lua = lambda name: lua(name).replace("frame % 600 == 0", "frame %% %d == 0" % STEP)      # so that a run can be read while it goes
        self.req = None
        me, real = self, jobs.Require

        class Require(real):
            def __init__(self, *x):
                super().__init__(*x)
                me.req = self
        jobs.Require = Require

    def play(self, rom, states, job, look=None):
        r = jobcmp.Runner(self.m, {"x": rom}, states)
        r.state_for = lambda _name, path: os.path.join(states, os.path.basename(path))
        if self.first:
            self.first = False
            r.run_one("x", dict(job, frames=min(300, job["frames"]), id="warmup"))
        if look:
            watched(self.m, look)
        try:
            return r.run_one("x", job)
        finally:
            self.m.__dict__.pop("run", None)


def record_one(pl, job, st, states, key):
    import numpy as np
    seen = np.zeros(M.size, dtype=np.uint16)
    met = [1]

    def look(f):
        if f % STEP == 0 or f == job["frames"]:
            k = (f + STEP - 1) // STEP
            log = np.frombuffer(pl.m.cdl(), dtype=np.uint8)
            new = (log != 0) & (seen == 0)
            if new.any():
                seen[new] = k
            for it in pl.req.items:         # exec is judged by the log at the end: its bytes have their step
                if it["met"] and "step" not in it:
                    it["step"] = k
                    met[0] = max(met[0], k)
    res = pl.play(ROM, os.path.join(states, "base"), job, look)
    # exec requirements: the last of their bytes to be reached
    for it in pl.req.items:
        if it["kind"] == "exec":
            met[0] = max([met[0]] + [int(seen[o]) for o in it["offs"]])
        elif "off" in it:
            met[0] = max(met[0], int(seen[it["off"]]))
    log = np.frombuffer(res[3], dtype=np.uint8)
    late = (log != 0) & (seen == 0)
    seen[late] = (len(res[1]) + STEP - 1) // STEP
    off = np.nonzero(seen)[0]
    p = touch_path(key)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    np.savez_compressed(p + ".tmp.npz", off=off.astype(np.uint32), step=seen[off], met=met[0], wall=res[0]["wall"])
    os.replace(p + ".tmp.npz", p)
    found = st.get(key)
    if found is None:
        st.put(key, res)
    return ", ".join(jobcmp.result_diff(found, res)) if found else ""


# ---- playing ------------------------------------------------------------------------------------

class Watch:
    """Follows a run on a faulty ROM and says at which frame its recorded row is ruled out."""

    def __init__(self, base, row, home):
        self.base, self.home = base, home           # base: the original's per-frame values
        self.want = {}
        for (name, cols), cell in zip(jobcmp.CHANNELS, row[1:]):
            n, _, first = cell.partition("@")
            self.want[name] = (0, 0) if cell == "=" else (math.inf if n == "?" else int(n), int(first or 0))     # ?: not judged (from frame `first` on)
        self.count = dict.fromkeys(self.want, 0)
        self.at = 0
        self.caught = None

    def feed(self, rows, only=None):
        """rows: per-frame values of the next frames, as in the store; only: the channels that are known yet."""
        for r in rows:
            if self.at >= len(self.base) or self.caught:
                return self.caught
            b = self.base[self.at]
            self.at += 1
            for name, cols in jobcmp.CHANNELS:
                if only and name not in only:
                    continue
                n, first = self.want[name]
                if any(int(b[c]) != int(r[c]) for c in cols):
                    self.count[name] += 1
                    if not n or self.at < first or self.count[name] > n:
                        self.caught = "%s@%d" % (name, self.at)
                elif n and n != math.inf and self.at == first:
                    self.caught = "%s@%d" % (name, self.at)
                if self.caught:
                    return self.caught
        return None


def play_one(pl, fault, folder, job, base, row, full):
    """(caught by what or None, frames played)"""
    w = Watch(base[1], row, pl.home)
    lua, off = os.path.join(pl.home, "lua_frames.txt"), 1 if job.get("sram") or not job.get("state") else 0

    def look(f):
        if f % STEP or f + off <= STEP or full:
            return False
        with open(lua, encoding="utf-8") as h:
            ls = [l.split() for l in h.read().split("\n")[:-1]]
        ls = [t for t in ls if len(t) == 4][w.at + off:]
        w.feed_video = [(int(t[1], 16), int(t[2], 16), int(t[3])) for t in ls]
        import numpy as np
        rows = np.zeros((len(ls), w.base.shape[1]), dtype=np.uint64)
        n = min(len(ls), len(w.base) - w.at)
        rows[:n] = w.base[w.at:w.at + n]            # the other channels are compared at the end of the run
        for i, v in enumerate(w.feed_video):
            rows[i, :3] = v
        return bool(w.feed(rows, ("video", "apu")))
    try:
        res, arr, spcio, _ = pl.play(os.path.join(folder, "rom", P.output("sfc")), os.path.join(folder, "states"), job, look)
    except RuntimeError as e:
        return "error: %s" % str(e)[:80], 0
    if w.caught:
        return w.caught, w.at
    w = Watch(base[1], row, pl.home)            # the whole run, every channel: at which frame it shows first
    if w.feed(arr):
        return w.caught, w.at
    got = jobcmp.result_row(jobcmp.compare(base[1], arr, base[2], spcio), len(row) > len(jobcmp.CHANNELS) + 2)
    if not jobcmp.as_expected(got, row):
        names = ["frames"] + [k for k, _ in jobcmp.CHANNELS] + ["spcio", "wram_safe"]
        k = [i for i, (x, y) in enumerate(zip(got, row)) if not jobcmp.as_expected([x], [y])]
        return "row: " + ", ".join("%s %s for %s" % (names[i], got[i], row[i]) for i in k), len(arr)
    if res.get("unmet"):
        return "failed: " + "; ".join(res["unmet"])[:80], len(arr)
    return None, len(arr)


def work(a):
    """A worker process: takes tasks from DIR/tasks.json until none is left."""
    import faulthandler
    faulthandler.enable()
    with open(os.path.join(a.dir, "tasks.json"), encoding="utf-8") as f:
        t = json.load(f)
    js = {j["id"]: (l, j) for l in t["lists"] for j in jobcmp.load_list(l)}
    st = store_of()
    pl = Player(os.path.join(a.dir, "home_%d" % a.worker))
    exp = {}
    faults = {x["id"]: x for x in load_faults(t["faults"])} if t.get("faults") else {}
    try:
        for n, (fid, jid) in enumerate(t["tasks"]):
            if os.path.exists(os.path.join(a.dir, "STOP")):
                break
            if t.get("first") and fid in {f for (f, _), (by, _) in caught(a.dir).items() if by}:
                continue
            if not jobcmp.claim(a.dir, str(n), a.worker):
                continue
            l, j = js[jid]
            key = key_of(st, j, t["states"])
            t0 = time.time()
            rec = {"job": jid, "fault": fid}
            if fid is None:
                d = record_one(pl, j, st, t["states"], key)
                if d:                       # the store must never give another result than the ROM does
                    rec["store_differs"] = d
                    print("%s: PLAYED AGAIN AND NOT AS STORED: %s" % (jid, d), flush=True)
            else:
                lay = faults[fid]["layout"]
                src = next((p for p, i in jobcmp.sample_lines(l) if i == jid), None) if jobcmp.sample_of(l) else l
                if (src, lay) not in exp:
                    exp[src, lay] = jobcmp.load_expect("%s_%s.tsv" % (os.path.splitext(src)[0], lay))[0]
                rec["by"], rec["frames"] = play_one(pl, faults[fid], os.path.join(t["roms"], fid), j, st.get(key), jobcmp.row_of(exp[src, lay], jid), t["full"])
            rec["wall"] = round(time.time() - t0, 1)
            jobcmp.append_record(os.path.join(a.dir, "results_%d.jsonl" % a.worker), rec)
    finally:
        pl.m.close()
    return 0


def run_tasks(folder, tasks, n, **more):
    os.makedirs(folder, exist_ok=True)
    shutil.rmtree(os.path.join(folder, "claims"), ignore_errors=True)
    os.makedirs(os.path.join(folder, "claims"))
    with open(os.path.join(folder, "tasks.json"), "w", encoding="utf-8") as f:
        json.dump(dict(more, tasks=tasks), f)
    t0 = time.time()
    n = min(n, len(tasks))
    rc = 0
    for k, r in pool([(i, command("emu faults", "worker", folder, "--worker", str(i)), os.path.join(folder, "log_%d.txt" % i), None) for i in range(n)], max(n, 1)):
        if r:
            print("worker %d ended with exit status %d: see log_%d.txt; run the same command again" % (k, r, k), flush=True)
            rc = 1
    print("%d run(s), %.0f s" % (len(tasks), time.time() - t0), flush=True)
    return rc


def record(a):
    st = store_of()
    js = {j["id"]: j for l in a.lists for j in jobcmp.load_list(l)}
    todo = [j for j in js.values() if not os.path.exists(touch_path(key_of(st, j, a.states)))]
    todo.sort(key=lambda j: -j["frames"])
    print("%d of %d job(s) to record, %d frames" % (len(todo), len(js), sum(j["frames"] for j in todo)), flush=True)
    return run_tasks(os.path.join(jobcmp.store_dir(), "touch", "run"), [(None, j["id"]) for j in todo], a.workers,
                     lists=a.lists, states=a.states, full=False) if todo else 0


def touches(faults, lists, states):
    """{fault id: {job id: first step} or None for a fault of the layout}, {job id: job}"""
    st = store_of()
    out = {x["id"]: ({} if places(x) is not None else None) for x in faults}
    js = {}
    for l in lists:
        for j in jobcmp.load_list(l):
            js[j["id"]] = j
            t, _ = load_touch(key_of(st, j, states))
            for x in faults:
                if out[x["id"]] is not None:
                    s = [int(v) for o, n in places(x) for v in t[o:o + n] if v]
                    if s:
                        out[x["id"]][j["id"]] = min(s)
    return out, js


def touch(a):
    t, js = touches(load_faults(a.faults, a.ids), a.lists, a.states)
    for fid, d in t.items():
        if d is None:
            print("%-34s a fault of the layout: any job" % fid)
        else:
            near = sorted(d, key=lambda i: d[i])[:4]
            print("%-34s %4d job(s)  %s" % (fid, len(d), ", ".join("%s from %d" % (i, d[i] * STEP) for i in near)))
    print("%d fault(s), %d touched by no job" % (len(t), sum(d == {} for d in t.values())))
    return 0


def note_of(job, n):
    """The id of a job cut after n frames."""
    return "%s_c%d" % (job["id"], n)


def field_weights(dirs):
    """{offset: weight} of the address fields whose value some layout changes and that a person or a rule had to
    find. An operand counts 1. A table counts 1 + log2(its entries), shared by its entries: the reader of the
    table is the same for all, but each entry can be wrong."""
    import math
    out = {}
    kinds = {k for v in OPERANDS.values() for k in v}
    by = collections.defaultdict(set)
    for d in dirs:
        for o, k, changed in read_fields(d):
            if changed and k in kinds:
                out[o] = 1.0
            elif changed and k in DATA:
                by[k].add(o)
    for k, offs in by.items():
        for r in runs_of(sorted(offs)):
            for o in r:
                out[o] = (1 + math.log2(len(r))) / len(r)
    return out


def field_steps(js, st, states, offs):
    """{job id: (step at which each field was first touched (0: never), step at which its requirements were met)}"""
    out = {}
    for j in js:
        t, met = load_touch(key_of(st, j, states))
        out[j["id"]] = (t[offs], met)
    return out


def choose(a):
    import numpy as np
    faults = load_faults(a.faults)
    group = {x["id"]: x["group"] for x in faults}
    js, src = {}, {}
    for l in a.lists:
        for j in jobcmp.load_list(l):
            js[j["id"]], src[j["id"]] = j, os.path.basename(l)
    weights = field_weights(rom_dirs(a.rom).values())
    offs = np.array(sorted(weights))
    wt = np.array([weights[o] for o in offs])
    st = store_of()
    steps = field_steps(js.values(), st, a.states, offs)
    nf = len(offs)                          # the fields come first in every array, then the bytes of code
    if a.code:
        ran = {i: np.packbits(np.frombuffer(st.get(key_of(st, j, a.states))[3], dtype=np.uint8) & 1) for i, j in js.items()}
        co = np.nonzero(np.unpackbits(np.bitwise_or.reduce(list(ran.values()))))[0]
        for i, (_, met) in field_steps(js.values(), st, a.states, co).items():
            steps[i] = (np.concatenate([steps[i][0], _ * np.unpackbits(ran[i])[co]]), met)
        offs, wt = np.concatenate([offs, co]), np.concatenate([wt, np.full(len(co), a.code)])
        del ran
    a.overhead += a.after
    whole = lambda i: js[i]["frames"]
    least = lambda i: min(whole(i), (steps[i][1] + 2) * STEP)       # it must still do what it is there for
    # who catches what, and by which frame
    by = collections.defaultdict(dict)
    for (f, i), (what, n) in caught(a.dir).items():
        if what and i in js and f in group:
            by[f][i] = whole(i) if what.startswith(("row", "failed", "error")) or not n else min(whole(i), max(least(i), n + STEP))
    want = {f for f in by if group[f] != "measure"}
    none = [x["id"] for x in faults if x["id"] not in by]
    chosen, why = {}, collections.defaultdict(list)
    cost = lambda i, n: n + a.overhead - (chosen[i] + a.overhead if i in chosen else 0)
    keep = set(jobcmp.want_ids(a.keep)) if a.keep else set()
    for i in keep:
        chosen[i] = whole(i)
        why[i].append("asked for")
    done = lambda: {f for f in want if any(i in chosen and chosen[i] >= n for i, n in by[f].items())}
    left = want - done()
    while left:
        best = max(((len([f for f in left if by[f].get(i, 1e9) <= n]) / max(cost(i, n), 1.0), -n, i) for f in left for i, n in by[f].items()))
        i, n = best[2], -best[1]
        got = [f for f in left if by[f].get(i, 1e9) <= n]
        chosen[i] = max(n, chosen.get(i, 0))
        why[i] += got
        left -= set(got)
    for i in sorted(set(chosen) - keep, key=lambda i: -chosen[i]):       # one chosen early may be needed no more
        n = chosen.pop(i)
        if want - done():
            chosen[i] = n
    frames = lambda: sum(chosen.values()) + a.overhead * len(chosen)
    print("%d fault(s) to choose by, %d of them caught by some job: %d job(s), %d frames catch them all" % (
        sum(g != "measure" for g in group.values()), len(want), len(chosen), sum(chosen.values())))
    have = np.zeros(len(offs), dtype=bool)
    for i, n in chosen.items():
        have |= (steps[i][0] > 0) & (steps[i][0] * STEP <= n)
    # then the starts of jobs that read the most new fields a frame
    longest = a.longest or max(map(whole, js))

    def gain(i):
        """(new fields a frame, how far to play i for that)"""
        s, now = steps[i][0], chosen.get(i, 0)
        new = (s > 0) & ~have
        if not new.any():
            return 0, 0
        g = np.cumsum(np.bincount(s[new], weights=wt[new], minlength=whole(i) // STEP + 2))
        n = np.arange(len(g)) * STEP
        ok = (n >= max(least(i), now + STEP)) & (n <= min(whole(i), longest))
        if whole(i) <= longest:
            n[-1] = whole(i)
            ok[-1] = whole(i) > now
        r = np.where(ok & (frames() + n - now <= a.frames + STEP), g / (n - now + (a.overhead if i not in chosen else 0) + 1.0), 0)
        k = int(np.argmax(r))
        return r[k], int(n[k])
    # What a job adds only shrinks while others are taken: an old value is an upper bound, so only the best is reckoned again
    heap = [(-float("inf"), i) for i in js]
    while heap and frames() < a.frames:
        _, i = heapq.heappop(heap)
        r, n = gain(i)
        if r <= 0:
            continue
        if heap and r < -heap[0][0]:
            heapq.heappush(heap, (-r, i))
            continue
        s = steps[i][0]
        new = (s > 0) & (s * STEP <= n) & ~have
        have |= new
        chosen[i] = n
        why[i].append((int(new[:nf].sum()), int(new[nf:].sum())))
        heapq.heappush(heap, (-float("inf"), i))        # the rest of it costs no new start any more
    print("address fields read: %d of the %d that move and that a person or a rule had to find (weighted: %.1f %%); all jobs read %d" % (
        have[:nf].sum(), nf, 100 * wt[:nf][have[:nf]].sum() / wt[:nf].sum(), np.any([s[:nf] > 0 for s, _ in steps.values()], axis=0).sum()))
    if a.code:
        print("bytes of code executed: %d of the %d that all jobs execute" % (have[nf:].sum(), len(offs) - nf))
    cuts, lines, total = [], [], 0
    old = {j["id"]: j for j in jobcmp.load_list(a.cuts)} if a.cuts and os.path.exists(a.cuts) else {}
    for i in sorted(chosen, key=lambda i: chosen[i]):
        n = min(whole(i), chosen[i] + a.after)
        total += n
        new = [sum(x[k] for x in why[i] if isinstance(x, tuple)) for k in (0, 1)]
        what = "; ".join([x for x in why[i] if isinstance(x, str)] + ["%d %s first here" % (n_, k) for n_, k in zip(new, ("address fields", "bytes of code")) if n_])
        if n < whole(i) * 0.9:
            c = dict(js[i], id=note_of(js[i], n), frames=n, note="the first %d of the %d frames of %s" % (n, whole(i), i))
            cuts.append(c)
            lines.append("%s %s  # %s" % (os.path.basename(a.cuts), c["id"], what))
        else:
            lines.append("%s %s  # %s" % (src[i], i, what))
    old.update({c["id"]: c for c in cuts})
    if a.cuts:
        with open(a.cuts, "w", encoding="utf-8", newline="\n") as f:
            f.write("".join(json.dumps(j) + "\n" for j in old.values()))
    with open(a.out, "w", encoding="utf-8", newline="\n") as f:
        f.write("# %s\n# Chosen by `faults.py choose` (docs/emulator.md, \"Faults put back\"). Lines: LIST ID  # what for: the faults it was\n"
                "# taken for, how many address fields it reads and how much code it runs that no job taken before does. %d jobs, about %d frames per ROM.\n" % (a.title, len(lines), total)
                + "".join(l + "\n" for l in lines))
    held = [f for f in group if group[f] == "measure"]
    print("%s: %d job(s), %d of them cut short, about %d frames per ROM, the longest %d" % (a.out, len(lines), len(cuts), total, max(chosen.values())))
    print("no job catches: %s" % (", ".join(none) or "-"))
    print("faults of the group measure caught, reckoned from the whole jobs: %d of %d that some job catches" % (
        sum(any(i in chosen and chosen[i] >= n for i, n in by.get(f, {}).items()) for f in held), sum(f in by for f in held)))
    return 0


def fields(a):
    """What part of the address fields a list reads."""
    import numpy as np
    weights = field_weights(rom_dirs(a.rom).values())
    offs = np.array(sorted(weights))
    wt = np.array([weights[o] for o in offs])
    st = store_of()
    for l in a.lists:
        js = jobcmp.load_list(l)
        have = np.any([s > 0 for s, _ in field_steps(js, st, a.states, offs).values()], axis=0)
        print("%-40s %4d jobs %9d frames: %6d of %d address fields read, weighted %.1f %%" % (
            os.path.basename(l), len(js), sum(j["frames"] for j in js), have.sum(), len(offs), 100 * wt[have].sum() / wt.sum()))
    return 0


def table(a):
    """fault by list"""
    faults = load_faults(a.faults, a.ids)
    got = caught(a.dir)
    lists = [(os.path.splitext(os.path.basename(l))[0], [j["id"] for j in jobcmp.load_list(l)]) for l in a.lists]
    n = collections.Counter()
    print("| Fault | Group | Layout | " + " | ".join(l for l, _ in lists) + " |\n|" + "---|" * (3 + len(lists)))
    for x in faults:
        row = []
        for l, ids in lists:
            by = [(got[x["id"], i][1], i, got[x["id"], i][0]) for i in ids if got.get((x["id"], i), (None,))[0]]
            tried = sum((x["id"], i) in got for i in ids)
            row.append("%d of %d: `%s` %s" % (len(by), tried, min(by)[1], min(by)[2]) if by else "no (%d played)" % tried if tried else "not read")
            n[l, x["group"]] += bool(by)
        print("| `%s` | %s | %s | %s |" % (x["id"], x["group"], x["layout"], " | ".join(row)))
    for g in GROUPS:
        k = sum(x["group"] == g for x in faults)
        print("%s: %s of %d" % (g, ", ".join("%s %d" % (l, n[l, g]) for l, _ in lists), k))
    return 0


def caught(folder):
    """{(fault, job): (by or None, frames)}"""
    out = {}
    for fn in sorted(os.listdir(folder)) if os.path.isdir(folder) else ():
        if fn.startswith("results_"):
            with open(os.path.join(folder, fn), encoding="utf-8") as f:
                for l in f:
                    x = json.loads(l)
                    out[x["fault"], x["job"]] = (x["by"], x["frames"])
    return out


def play(a):
    faults = load_faults(a.faults, a.ids)
    t, js = touches(faults, a.lists, a.states)
    have = caught(a.dir)
    want = jobcmp.want_ids(a.jobs) if a.jobs else None
    tasks = []
    for x in faults:
        ids = list(js) if t[x["id"]] is None or a.all else list(t[x["id"]])
        ids = [i for i in ids if want is None or i in want]
        ids.sort(key=lambda i: js[i]["frames"])
        tasks += [(x["id"], i) for i in (ids[:a.max] if a.max else ids) if (x["id"], i) not in have]
    if a.first:                 # the shortest job of every fault, then the second of every fault, ...
        done = {f for (f, _), (by, _) in have.items() if by}
        nth = collections.Counter()
        tasks = [(nth.update([f]) or nth[f], js[i]["frames"], f, i) for f, i in tasks if f not in done]
        tasks = [(f, i) for _, _, f, i in sorted(tasks)]
    else:
        tasks.sort(key=lambda t: -js[t[1]]["frames"])
    print("%d run(s), at most %d frames" % (len(tasks), sum(js[j]["frames"] for _, j in tasks)), flush=True)
    return run_tasks(a.dir, tasks, a.workers, lists=a.lists, states=a.states, faults=a.faults, roms=a.roms, full=a.full, first=a.first) if tasks else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = min(12, jobcmp.default_workers())

    def add(name, *pos, **opt):
        p = sub.add_parser(name)
        for x in pos:
            p.add_argument(x, nargs="+" if x == "lists" else None)
        for k, v in opt.items():
            p.add_argument("--" + k, **v)
        return p
    states = {"required": True, "help": "directory with base/ (mkstate.py)"}
    workers = {"type": int, "default": n}
    ids = {"help": "only these faults (comma-separated, or @FILE)"}
    add("pick", rom={"required": True, "help": "build directory of a moved ROM"}, layout={"default": "rot"}, seed={"type": int, "required": True},
        out={"required": True, "help": "fault file to add to"}, count={"action": "append", "default": [], "help": "CLASS=N"})
    add("build", "faults", "dir", rom={"action": "append", "required": True, "help": "NAME=DIR of a good moved build"},
        shift={"action": "append", "default": [], "help": "NAME=SPEC, for faults of the database"}, workers=workers, ids=ids)
    add("record", "lists", states=states, workers=workers)
    add("touch", "faults", "lists", states=states, ids=ids)
    add("play", "faults", "lists", dir={"required": True}, roms={"required": True, "help": "directory of `build`"}, states=states, workers=workers, ids=ids,
        jobs={"help": "only these jobs"}, max={"type": int, "default": 0, "help": "at most N jobs a fault, the shortest"},
        all={"action": "store_true", "help": "also the jobs that do not touch the fault"}, first={"action": "store_true", "help": "one job that catches a fault is enough: leave out its others"},
        full={"action": "store_true", "help": "no early stop"})
    rom = {"action": "append", "required": True, "help": "NAME=DIR of a good moved build"}
    add("table", "faults", "lists", dir={"required": True}, ids=ids)
    add("fields", "lists", states=states, rom=rom)
    add("choose", "faults", "lists", dir={"required": True, "help": "folder of `play`"}, states=states, rom=rom,
        frames={"type": int, "required": True, "help": "frames per ROM to fill up to"}, out={"required": True, "help": "the sample to write"},
        cuts={"required": True, "help": "job list for the jobs cut short (added to)"}, longest={"type": int, "default": 0, "help": "no job longer than this for its fields"},
        after={"type": int, "default": STEP, "help": "how far a job is played past what it is for, before it is cut"},
        keep={"help": "jobs that must be in it"}, overhead={"type": int, "default": 150, "help": "what starting a job costs, in frames"},
        code={"type": float, "default": 0.0, "help": "worth of a new code byte, in address fields"}, title={"default": "A sample."})
    add("worker", "dir", worker={"type": int, "default": 0})
    a = ap.parse_args(argv)
    return {"pick": pick, "build": build, "record": record, "touch": touch, "play": play, "worker": work, "table": table,
            "fields": fields, "choose": choose}[a.cmd](a)
