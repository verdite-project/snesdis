"""jobcmp.py -- run jobs.py jobs on the original ROM and on moved ROMs, compare them frame by frame.

    python tools/emu/jobcmp.py run LIST OUT --states DIR [--b NAME=ROM ...]     (or: run --sample OUT ...)
                              [--a ROM] [--workers N] [--fresh-base] [--no-store] [--adopt FILE,...]
                              [--redo] [--ids ID,ID...|@FILE] [--keep-frames] [--no-warm] [--wram]
    python tools/emu/jobcmp.py summary OUT [--list LIST | --sample] [--b NAME] [--expect FILE|auto]
                              [--ids ID,ID...|@FILE] [--partial] [--wram]
    python tools/emu/jobcmp.py lint LIST [--a ROM]
    python tools/emu/jobcmp.py diff OUT OUT2
    python tools/emu/jobcmp.py sample LIST... --states DIR --out FILE [--jobs N]
    python tools/emu/jobcmp.py store [--clear]
    python tools/emu/jobcmp.py cdl OUT FILE
    python tools/emu/jobcmp.py branches FILE

`run` plays every job of LIST (one JSON job per line, the form jobs.py reads) on ROM A
(default: the game's ROM, named `base`) and then on each ROM B, in one emulator per worker, and
compares per frame:

    video   every pixel of the frame                (lua/framehash.lua)
    apu     running hash of the writes to $2140-$2143 and the write count
    spc     the sound CPU's RAM and DSP registers at the frame end
    map     the number of the place the game shows (EmuGame.room; 0 without a plug-in)
    ppu     VRAM, CGRAM and OAM at the frame end
    wram_safe  work RAM without the ranges of [emulator] wram_exclude, at the frame end. Only when the profile has that
            list. It is recorded and shown, and judged only with --wram: a job can use cells for pointers that no
            run before it used, and then a sound ROM differs there (add them to the list). On an SA-1 cartridge
            its I-RAM and BW-RAM count as well (ram.py)
    spcio   every value the sound CPU reads from its ports, in blocks of 1,024 reads (lua/spcio.lua)

A save state cannot be carried from one ROM to another (it holds return addresses and stored
pointers), so each ROM has its own: a job's "state" is looked up by its file name in
DIR/<rom name>/ (DIR/base/ for ROM A), which `mkstate.py --rom ROM --states DIR/<name>` makes
by the same steps on every ROM. Addresses the plug-in waits for are taken from the shift map
beside each ROM (jobs.use_rom). A job with "port2" ("pad" or "multitap") runs with that in
controller port 2; the others run with port 2 empty.

**The original is played once.** Its result of a job (every per-frame value, the port reads, the
code/data log) is kept in build/emu/base_store/ (or where <NAME>_BASE_STORE says) under a key made of
everything it can depend on: the ROM, the job with the files it names, its start state, the emulator
core and the harness files (as in manifest.json, below). A later run with the same key takes it from
there and plays the moved ROMs only. --fresh-base plays the original all the same and fails when it
does not do exactly what is stored; --no-store neither reads nor writes the store; `store` shows its
size, --clear empties it. A record says whether the original was "played", "played, as stored" or
"stored".

**A sample** is a text file with lines `LIST.jsonl ID  # why`: jobs of the lists beside it. --sample
takes the one the profile names. Everything said about a sample says SAMPLE: it is a check for
everyday changes and says nothing about the other jobs. `sample` chooses one (its docstring says how).

**What a job must have done.** A job that asks for an action must have fired it, and every
requirement in its "require" (jobs.Require: instructions executed, RAM values, and the kinds of the
plug-in, such as a map reached) must be met, on ROM A and on every ROM B, where the addresses go
through that ROM's shift map. What was not done is recorded as "unmet" in the job's result; such a job
has FAILED, whatever its channels say. Without --b the list runs on ROM A alone, which checks just
that. `lint` checks a list without an emulator: unique ids, known actions and requirement kinds, an
action has a requirement, "pad2" has a "port2" to go through, and what the plug-in checks.

Everything goes to OUT:

    results_<i>.jsonl           one line per job of worker i: the result of A (jobs.py) and, per ROM B,
                                for each channel [frames that differ, first such frame] (spcio:
                                [0, blocks] when identical, else [1, frame hint, block index])
    base/, <name>/              for a job that differs on some ROM (all jobs with --keep-frames):
                                ID.npy (frames x 11, or 12 with wram_safe at the end: video, apu, apu count, spc, map, ppu, CPU
                                cycles, SPC cycles, K:PC, SPC RAM, DSP registers) and ID.spcio.txt
    cdl_base_<i>.bin            the emulator's code/data log of ROM A over the jobs, OR-ed
                                (one line per ROM B; they are put together when read)
    claims/, original/          which worker has taken which job on which ROM, and what the original
                                did, while a run is on
    manifest.json               what the results were made from (below)

The workers (--workers, default: processors - 2, one emulator each, no window, no sound) take one job on
one ROM at a time, the longest first, so none is idle while there is something to play, and a long job is
played on all moved ROMs at once. Each makes one 300-frame warm-up run first.

Runs are resumable (jobs with a result in any results file are skipped; a job that raised a
Python error is recorded as {"id", "error"} and run again by the next run); OUT/STOP ends them
after the current jobs, and so does the end of `run` itself, however it ended. **A folder is resumed only with the same inputs**: manifest.json holds
the SHA-1 of every ROM and its shift map, of every job run there (its definition and the input
script or battery file it names), of every start state used, of the emulator core and of the
harness files that decide what a job does or what is recorded (HARNESS below, the plug-in and its
sources; Python files by their syntax tree, so comments and docstrings do not count, and of this file
only the code that makes a result). `run` refuses a folder whose manifest differs and names what
differs; jobs and states that are new to the folder are added. Two ways past the refusal: --redo when
jobs of the list were changed (their records are dropped and only they run again; their old coverage
stays in the code/data log), and --adopt FILE,... when a hashed harness file was changed in a way that
cannot alter a result (kept in the manifest as "adopted"). A worker process that ends with a non-zero
exit status (docs/emulator.md, "Jobs") gives its job back and is started
again, up to --respawns times (default 10); `run` exits 1 and names the jobs left without a result.
Workers enable faulthandler, so a crash leaves its Python stack in OUT/log_<i>.txt.

`summary` prints one line per job and ROM B: `identical` or the differing channels, and the
totals. The jobs it wants are those of --list, or without it all jobs of the folder's manifest;
it wants exactly one successful record for each of them on each ROM B (of --b, or all of the
folder). It exits 1 and names the jobs when any is missing, has only an error record, has two
records, was not asked for, was run from another definition than the list's, or failed (above).
With --expect FILE it also compares every result with an expected-results file (joblists/*.tsv:
`id frames video apu spc map ppu spcio`, tab-separated; each channel `=` or COUNT@FIRST frame,
spcio `=` or BLOCK@FRAME; behind it a column wram_safe when it was written with --wram, which is then compared; frames `A/B` when the two runs ended at different frames; a line
`# rom SHA-1` names the ROM B the rows belong to), whose ids must be exactly the wanted ones, and
exits 1 if any job does not give its row. In a row written by hand a channel can be `?`, not judged, or `?@N`, identical before
frame N and not judged from there on; the row `*` is for all jobs of the list without one of their own. `--expect auto` takes LIST_<name>.tsv beside the list (for a
sample: SAMPLE_<name>.tsv, or without one its rows in the files beside the lists it is taken from). With more than one ROM B in OUT,
--expect needs --b NAME. A part of a run is checked only when asked for, and the output then says
PARTIAL: --ids wants just those jobs, --partial the jobs that have a record.

`diff` compares the records of two folders job by job, everything but times.

`cdl` ORs OUT/cdl_base_*.bin (ROM A's code/data log over the jobs, one file per worker) into FILE:
the coverage tools/dis/unreadfill.py writes db/unread_fill.txt from.

`branches` counts, from such a file, the conditional branches that were both taken and not taken.
The log marks the place a taken branch arrives at (flag 4), not the branch: a branch counts as
taken for certain when no other jump that ran refers to that place, and as not taken for certain
when the next instruction ran and nothing jumped to it. The rest is given as a range.
"""
import argparse
import ast
import collections
import ctypes as C
import faulthandler
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
from snesdis.cli import command
from snesdis.emu.env import P, ROM, ROOT

CHANNELS = (("video", (0,)), ("apu", (1, 2)), ("spc", (3,)), ("map", (4,)), ("ppu", (5,)))
WRAM = (("wram_safe", (11,)),)          # there only with [emulator] wram_exclude, judged only with --wram


# Files that decide what a job does or what is recorded about it (manifest.json), with the plug-in and
# its `sources`. This file is listed by the names of its own parts that make a result.
HARNESS = ("mesen.py", "jobs.py", "game.py", "explore.py", "inputs.py", "wramptr.py", "ram.py", "lua/framehash.lua", "lua/spcio.lua")
STALE = 4                   # exit status of a worker that found other harness files than the manifest's
OWN_PARTS = ("CHANNELS", "WRAM", "safe_ranges", "_SpcState", "_h", "Runner", "spcio_cmp", "compare")


class _SpcState(C.Structure):
    _fields_ = [("Cycle", C.c_uint64), ("PC", C.c_uint16), ("rest", C.c_uint8 * 512)]


def _h(*chunks):
    x = hashlib.blake2b(digest_size=8)
    for c in chunks:
        x.update(c)
    return int.from_bytes(x.digest(), "little")


def _lua(name):
    with open(os.path.join(HERE, "lua", name), encoding="utf-8") as f:
        return f.read()


class Runner:
    def __init__(self, m, roms, states):
        self.m = m
        self.roms = roms                    # name -> ROM path, A first
        self.states = states
        self.spc = _SpcState()
        self.rom_bytes = {}
        self.safe = safe_ranges()           # the parts of work RAM that are compared, or None

    def state_for(self, name, path):
        p = os.path.join(self.states, name, os.path.basename(path))
        if not os.path.exists(p):
            raise RuntimeError("no state %s for ROM %s (mkstate.py --rom ROM --states %s)"
                               % (os.path.basename(path), name, os.path.join(self.states, name)))
        return p

    def run_one(self, name, job):
        """Play one job on one ROM: (result dict, per-frame array, spcio text, code/data log)."""
        import numpy as np
        from snesdis.emu import jobs
        from snesdis.emu import mesen
        m = self.m
        rom = self.roms[name]
        jobs.use_rom(rom)
        m.set_port2(job.get("port2", "none"))
        if name not in self.rom_bytes:
            with open(rom, "rb") as f:
                self.rom_bytes[name] = f.read()
        req = jobs.Require(job.get("require"), self.rom_bytes[name], jobs.shift_map_of(rom))
        job = dict(job)
        sram = job.get("sram")
        if not sram and job.get("state"):
            job["state"] = self.state_for(name, job["state"])
        m.load(rom, sram=jobs.rpath(sram) if sram else None)
        if not sram and job.get("state"):   # load() leaves an empty log but for the first instruction,
            m.reset_cdl()                   # which a job from power-on has run and one from a state has not
        lua_out = os.path.join(m.home, "lua_frames.txt").replace("\\", "/")
        if os.path.exists(lua_out):
            os.remove(lua_out)
        sid = m.load_script("framehash", "OUT_PATH = %r\nVIDEO = true\nAPU = true\n" % lua_out + _lua("framehash.lua"))
        sio_out = os.path.join(m.home, "spcio_%s.txt" % name).replace("\\", "/")
        sio = m.load_script("spcio", "OUT_PATH = %r\n" % sio_out + _lua("spcio.lua"))
        rows = []

        def extra(m_, f, w):
            m_.dll.GetCpuState(C.byref(self.spc), mesen.CPU_SPC)
            c = m_.cpu()
            dsp = m_.view(mesen.MEM_DSPREG)
            ram = hashlib.blake2b(m_.view(mesen.MEM_SPCRAM), digest_size=8)
            both = ram.copy()
            both.update(dsp)
            rows.append((int.from_bytes(both.digest(), "little"), jobs.GAME.room(w),
                         _h(m_.view(mesen.MEM_VRAM), m_.view(mesen.MEM_CGRAM), m_.view(mesen.MEM_OAM)),
                         c.CycleCount, self.spc.Cycle, c.K << 16 | c.PC, int.from_bytes(ram.digest(), "little"), _h(dsp)) +
                        ((_h(*[w[a:b] for a, b in self.safe]),) if self.safe else ()))
        powered = bool(sram or not job.get("state"))
        if powered:                         # loaded above with the Lua scripts in place
            m.load = lambda *a, **k: None
        for port in (0, 1):                 # the previous run's pad override would be the first frame's input
            m.set_input([], port=port)
        try:
            res = jobs.run_job(m, job, on_frame_extra=extra, timeout=3600, require=req)
        finally:
            if "load" in m.__dict__:
                del m.__dict__["load"]
        m.remove_script(sid)
        m.remove_script(sio)
        with open(sio_out, encoding="utf-8") as f:
            spcio = f.read()
        cdl = m.cdl()
        unmet = (["the action never fired"] if job.get("action") and res["fired"] is None else []) + req.finish(cdl)
        if unmet:
            res["unmet"] = unmet
        lua = {}
        with open(lua_out, encoding="utf-8") as f:
            for line in f:
                t = line.split()
                if len(t) == 4:
                    lua[int(t[0])] = (int(t[1], 16), int(t[2], 16), int(t[3]))
        off = 1 if powered else 0
        if len(lua) != len(rows) + off and not (res.get("crash") and len(lua) == len(rows) + off + 1):
            raise RuntimeError("frame hash log has %d lines for %d frames" % (len(lua), len(rows) + off))
        arr = np.zeros((len(rows), 12 if self.safe else 11), dtype=np.uint64)
        for i, r in enumerate(rows, 1):
            arr[i - 1] = lua.get(i + off, (0, 0, 0)) + tuple(r)
        return res, arr, spcio, cdl


def safe_ranges():
    """The ranges of work RAM that wram_safe compares, or None without [emulator] wram_exclude."""
    from snesdis.emu import run
    if not run.DEFAULT_WRAM_EXCLUDE:
        return None
    return run.include_ranges(run.parse_ranges(run.DEFAULT_WRAM_EXCLUDE))


def spcio_cmp(ta, tb):
    """[0, blocks] if identical, else [1, frame hint of the first differing block, block index]."""
    la = [l.split() for l in ta.splitlines() if l.strip()]
    lb = [l.split() for l in tb.splitlines() if l.strip()]
    ea = la.pop() if la and la[-1][0] == "end" else None
    eb = lb.pop() if lb and lb[-1][0] == "end" else None
    for i, (x, y) in enumerate(zip(la, lb)):
        if x[:2] != y[:2]:
            return [1, int(x[2]), i]
    if len(la) != len(lb) or (ea and eb and ea[1:3] != eb[1:3]):
        return [1, int(la[-1][2]) if la else 0, min(len(la), len(lb))]
    return [0, len(la)]


def compare(a, b, sio_a, sio_b):
    import numpy as np
    n = min(len(a), len(b))
    out = {"frames": n, "len_a": len(a), "len_b": len(b)}
    for name, cols in CHANNELS + (WRAM if a.shape[1] > 11 and b.shape[1] > 11 else ()):
        d = np.zeros(n, dtype=bool)
        for c in cols:
            d |= a[:n, c] != b[:n, c]
        idx = np.nonzero(d)[0]
        out[name] = [int(len(idx)), int(idx[0]) + 1 if len(idx) else 0]
    out["spcio"] = spcio_cmp(sio_a, sio_b)
    return out


def differs(c, wram=False):
    return bool(wram and c.get("wram_safe", [0])[0]) or any(c[k][0] for k, _ in CHANNELS) or c["spcio"][0] or c["len_a"] != c["len_b"]


# ---- results of the original ROM, kept for the next comparison ---------------------------------

class BaseStore:
    """The original's result of a job, one file per key. The key is the SHA-1 of everything the result
    can depend on: the ROM, the job (its definition and the files it names), its start state, the
    emulator core and the harness (all as in manifest.json). A file that cannot be read is no result."""

    def __init__(self, folder, rom_sha, emulator, harness):
        self.dir = folder
        self.common = {"rom": rom_sha, "emulator": emulator, "harness": harness}
        os.makedirs(folder, exist_ok=True)

    def key(self, job, state_sha):
        return hashlib.sha1(json.dumps({**self.common, "job": job_sha(job), "state": state_sha}, sort_keys=True).encode()).hexdigest()

    def path(self, key):
        return os.path.join(self.dir, key[:2], key + ".npz")

    def get(self, key):
        import numpy as np
        try:
            with np.load(self.path(key), allow_pickle=False) as z:
                return (json.loads(bytes(z["res"])), z["frames"], zlib.decompress(bytes(z["spcio"])).decode(),
                        zlib.decompress(bytes(z["cdl"])))
        except Exception:                   # noqa: BLE001  missing, cut short, or no result file at all
            return None

    def put(self, key, result):
        import numpy as np
        res, frames, spcio, cdl = result
        p = self.path(key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = "%s.%d.tmp" % (p, os.getpid())
        with open(tmp, "wb") as f:
            np.savez(f, res=np.frombuffer(json.dumps(res).encode(), dtype=np.uint8), frames=frames,
                     spcio=np.frombuffer(zlib.compress(spcio.encode()), dtype=np.uint8),
                     cdl=np.frombuffer(zlib.compress(cdl, 1), dtype=np.uint8))
        os.replace(tmp, p)


def store_dir():
    return P.env("BASE_STORE") or os.path.join(ROOT, "build", "emu", "base_store")


def result_diff(a, b):
    """What differs between two results of one job on one ROM (run_one): texts. Time does not count."""
    import numpy as np
    out = [k for k in sorted(set(a[0]) | set(b[0])) if k != "wall" and json.dumps(a[0].get(k)) != json.dumps(b[0].get(k))]
    if a[1].shape != b[1].shape or not np.array_equal(a[1], b[1]):
        out.append("per-frame values")
    return out + [w for w, i in (("spcio", 2), ("code/data log", 3)) if a[i] != b[i]]


# ---- the manifest: what the results of a folder were made from ------------------------------

def _sha(path):
    x = hashlib.sha1()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            x.update(b)
    return x.hexdigest()


def code_sha(source, names=None):
    """SHA-1 of Python source without its comments, docstrings and layout; names: only the
    top-level definitions and assignments of these names."""
    t = ast.parse(source)
    for n in ast.walk(t):
        if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body \
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant) \
                and isinstance(n.body[0].value.value, str):
            n.body = n.body[1:]
    body = [n for n in t.body if names is None or getattr(n, "name", None) in names
            or (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) in names)]
    return hashlib.sha1("\n".join(ast.dump(n) for n in body).encode()).hexdigest()


def harness_shas():
    from snesdis.emu import jobs
    out = {}
    files = {fn: os.path.join(HERE, *fn.split("/")) for fn in HARNESS}
    for fn in (P.plugin_files["emulator"],) + tuple(jobs.GAME.sources):
        if fn:
            files[fn] = P.at(*fn.split("/"))
    for fn, path in files.items():
        with open(path, encoding="utf-8") as f:
            src = f.read()
        out[fn] = code_sha(src) if fn.endswith(".py") else hashlib.sha1(src.encode()).hexdigest()
    with open(os.path.abspath(__file__), encoding="utf-8") as f:
        out["jobcmp.py"] = code_sha(f.read(), OWN_PARTS)
    if P.wram_exclude:
        with open(P.at(*P.wram_exclude.split("/")), encoding="utf-8") as f:
            out[P.wram_exclude] = hashlib.sha1("\n".join(l.split("#")[0].strip() for l in f).encode()).hexdigest()
    return out


def input_lines(path):
    """An input script without comments and layout, its includes spliced in (a .inlog as it is)."""
    out = []
    with open(path, encoding="utf-8") as f:
        for l in f:
            t = l.split("#", 1)[0].split() if not path.endswith(".inlog") else [l.rstrip("\n")]
            if t and t[0].lower() == "include" and len(t) > 1:
                out += input_lines(os.path.join(os.path.dirname(os.path.abspath(path)), t[1]))
            elif t:
                out.append(" ".join(t))
    return out


def job_sha(job):
    """SHA-1 of a job: its definition (without "note" and the "why" of a requirement, and the state by file name only, which is
    all jobcmp.py uses) and the files it names. None when a named file is missing."""
    from snesdis.emu import jobs
    j = {k: v for k, v in job.items() if k != "note"}
    if j.get("require"):
        j["require"] = [{k: v for k, v in r.items() if k != "why"} for r in j["require"]]
    if j.get("state"):
        j["state"] = os.path.basename(j["state"])
    for k in ("inputs", "sram"):
        if j.get(k):
            p = jobs.rpath(j[k])
            if not os.path.exists(p):
                return None
            j[k] = (hashlib.sha1("\n".join(input_lines(p)).encode()).hexdigest() if k == "inputs" else _sha(p))
    return hashlib.sha1(json.dumps(j, sort_keys=True).encode()).hexdigest()


def make_manifest(roms, js, states, wait=False):
    """wait: a start state of a moved ROM that is not there yet is left out (add_states puts it in)."""
    from snesdis.emu import jobs
    from snesdis.emu import mesen
    m = {"roms": {}, "emulator": _sha(mesen.DLL_PATH), "harness": harness_shas(), "jobs": {}, "states": {}}
    for name, rom in roms.items():
        sm = jobs.shift_map_of(rom)
        m["roms"][name] = {"rom": _sha(rom), "shift_map": _sha(sm) if sm else None}
        for fn in sorted({os.path.basename(j["state"]) for j in js if j.get("state") and not j.get("sram")}):
            p = os.path.join(states, name, fn)
            if not os.path.exists(p):
                if wait and name != "base":
                    continue
                raise SystemExit("no state %s (mkstate.py --rom %s --states %s)" % (p, rom, os.path.join(states, name)))
            m["states"]["%s/%s" % (name, fn)] = _sha(p)
    for j in js:
        h = job_sha(j)
        if h is None:
            raise SystemExit("job %s: input or battery file not found" % j["id"])
        m["jobs"][j["id"]] = h
    return m


def manifest_diff(old, new):
    """What differs between a folder's manifest and the one of the run about to start: texts.
    Jobs and states only one of them has do not count (a list may be run in parts)."""
    out = []
    for name in sorted(set(old["roms"]) | set(new["roms"])):
        a, b = old["roms"].get(name), new["roms"].get(name)
        if a is None or b is None:
            out.append("ROM %s is %s" % (name, "new" if a is None else "not in this run"))
        elif a != b:
            out += ["%s of %s" % ({"rom": "ROM", "shift_map": "shift map"}[k], name) for k in ("rom", "shift_map") if a[k] != b[k]]
    if old["emulator"] != new["emulator"]:
        out.append("emulator core")
    for k, what in (("harness", "harness file"), ("states", "start state"), ("jobs", "job")):
        for x in sorted(set(old[k]) | set(new[k])):
            if (x in old[k] and x in new[k] or k == "harness") and old[k].get(x) != new[k].get(x):
                out.append("%s %s" % (what, x))
    return out


def load_manifest(out):
    p = os.path.join(out, "manifest.json")
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def write_manifest(out, m):
    tmp = os.path.join(out, "manifest.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, indent=1, sort_keys=True)
    os.replace(tmp, os.path.join(out, "manifest.json"))


def add_states(out, roms, js, states):
    """After a run with --wait-states: the start states made while it was on go into the manifest."""
    m = load_manifest(out)
    for k, v in make_manifest(roms, js, states, True)["states"].items():
        m["states"].setdefault(k, v)
    write_manifest(out, m)


def drop_records(out, ids):
    """Remove every record and per-frame file of the jobs `ids` from a results folder."""
    for fn in os.listdir(out):
        if fn.startswith("results_") and fn.endswith(".jsonl"):
            p = os.path.join(out, fn)
            with open(p, encoding="utf-8") as f:
                keep = [l for l in f if l.strip() and json.loads(l)["id"] not in ids]
            with open(p, "w", encoding="utf-8") as f:
                f.writelines(keep)
        elif os.path.isdir(os.path.join(out, fn)):
            for i in ids:
                for ext in (".npy", ".spcio.txt"):
                    q = os.path.join(out, fn, i + ext)
                    if os.path.exists(q):
                        os.remove(q)


def settle_manifest(out, new, adopt=(), redo=False):
    """Write the manifest of a new folder, extend a matching one, refuse any other. adopt: harness
    files whose change the caller vouches for; redo: drop the records of jobs defined anew."""
    old = load_manifest(out)
    if old is None:
        if any(fn.startswith("results_") for fn in os.listdir(out)):
            raise SystemExit("%s has results but no manifest.json: what they were made from is unknown; use another folder" % out)
        old = new
    else:
        bad = [x for x in adopt if x not in new["harness"]]
        if bad:
            raise SystemExit("--adopt: not a file of the manifest: %s (they are %s)"
                             % (", ".join(bad), ", ".join(sorted(new["harness"]))))
        for x in adopt:
            if old["harness"].get(x) != new["harness"][x]:
                old.setdefault("adopted", []).append([x, old["harness"].get(x), new["harness"][x]])
                old["harness"][x] = new["harness"][x]
        again = {i for i in new["jobs"] if redo and old["jobs"].get(i, new["jobs"][i]) != new["jobs"][i]}
        for i in again:
            old["jobs"][i] = new["jobs"][i]
        d = manifest_diff(old, new)
        if d:
            raise SystemExit("%s holds results made from other inputs; use another folder. Different: %s%s"
                             % (out, "; ".join(d[:12]), "; and %d more" % (len(d) - 12) if len(d) > 12 else ""))
        if again:
            drop_records(out, again)
            old["redone"] = sorted(set(old.get("redone", ())) | again)
            print("%d job(s) defined anew, their old records removed: %s" % (len(again), ", ".join(sorted(again))), flush=True)
        old["jobs"].update(new["jobs"])
        old["states"].update(new["states"])
    write_manifest(out, old)


def load_list(path):
    """The jobs of a list (.jsonl), or of a sample: a text file whose lines `LIST ID  # why` name jobs of
    lists beside it."""
    if path.endswith(".jsonl"):
        with open(path, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]
    out, lists = [], {}
    for lst, jid in sample_lines(path):
        if lst not in lists:
            lists[lst] = {j["id"]: j for j in load_list(lst)}
        if jid not in lists[lst]:
            raise SystemExit("%s: no job %s in %s" % (path, jid, lst))
        out.append(lists[lst][jid])
    return out


def sample_lines(path):
    """[(path of the list, job id)] of a sample."""
    out = []
    with open(path, encoding="utf-8") as f:
        for n, l in enumerate(f, 1):
            t = l.split("#")[0].split()
            if t:
                if len(t) != 2 or not t[0].endswith(".jsonl"):
                    raise SystemExit("%s line %d: expected LIST.jsonl ID" % (path, n))
                out.append((os.path.join(os.path.dirname(os.path.abspath(path)), t[0]), t[1]))
    return out


def sample_of(path):
    """For a sample: (jobs in it, jobs in the lists it is taken from); None for a list."""
    if path is None or path.endswith(".jsonl"):
        return None
    ls = sample_lines(path)
    return len(ls), sum(len(load_list(p)) for p in dict.fromkeys(p for p, _ in ls))


def list_path(a):
    """The job list of the command line: LIST, or the profile's sample with --sample."""
    if a.sample:
        if a.list:
            raise SystemExit("--sample takes no list")
        if not P.sample:
            raise SystemExit("%s names no sample ([emulator] sample)" % (P.path or "game.toml"))
        return P.at(*P.sample.split("/"))
    return a.list


def lint_list(js, rom=None):
    """What is wrong with a job list, as texts (no emulator): see the docstring."""
    from snesdis.emu import jobs
    out, seen, unproven = [], set(), []
    rom = rom if rom is not None else bytes(0x400000)
    for j in js:
        i, act, req = j.get("id"), j.get("action") or {}, j.get("require") or []
        if i in seen:
            out.append("%s: the id is used twice" % i)
        seen.add(i)
        try:
            jobs.Require(req, rom)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            out.append("%s: %s" % (i, e))
            continue
        if act and not req:
            unproven.append(str(i))
        try:
            if act:
                jobs.Action(act)
        except (ValueError, KeyError, IndexError, TypeError) as e:
            out.append("%s: %s" % (i, e))
            continue
        if j.get("pad2") and j.get("port2", "none") == "none":
            out.append("%s: pad2 without port2: that input never reaches the game" % i)
        out += ["%s: %s" % (i, x) for x in jobs.GAME.lint_job(j)]
    if unproven:
        out.append("%d job(s) ask for an action and say nothing it must have done: add a \"require\" to each, for "
                   "example [{\"exec\": \"C1:1ED4\"}] "
                   "(jobs.py, class Require): %s%s"
                   % (len(unproven), ", ".join(unproven[:8]), ", ..." if len(unproven) > 8 else ""))
    return out


def lint(a):
    js = load_list(a.list)
    with open(a.a, "rb") as f:
        bad = lint_list(js, f.read())
    for x in bad:
        print(x)
    kinds = {}
    for j in js:
        for k in {k for r in j.get("require") or () for k in r if k not in ("why", "from", "until")}:
            kinds[k] = kinds.get(k, 0) + 1
    print("%s: %d jobs, %d with an action, %d with a requirement (%s); %d problem(s)"
          % (a.list, len(js), sum(1 for j in js if j.get("action")), sum(1 for j in js if j.get("require")),
             ", ".join("%s %d" % kv for kv in sorted(kinds.items(), key=lambda t: -t[1])), len(bad)))
    return 1 if bad else 0


def want_ids(spec):
    """--ids: comma-separated ids, or @FILE with one id per line (blank lines and # comments skipped)."""
    if spec.startswith("@"):
        with open(spec[1:], encoding="utf-8") as f:
            return {l.split("#")[0].strip() for l in f} - {""}
    return set(spec.split(","))


def cell(v, spcio=False):
    """One channel of a result in the form of an expected-results file: `=` when identical,
    else COUNT@FIRST (spcio: BLOCK@FRAME, the first differing block and its frame hint)."""
    if not v[0]:
        return "="
    return "%d@%d" % (v[2], v[1]) if spcio else "%d@%d" % (v[0], v[1])


def result_row(c, wram=False):
    """wram: with the column wram_safe, `-` when it was not recorded."""
    frames = str(c["frames"]) if c["len_a"] == c["len_b"] else "%d/%d" % (c["len_a"], c["len_b"])
    return [frames] + [cell(c[k]) for k, _ in CHANNELS] + [cell(c["spcio"], True)] + \
        ([cell(c["wram_safe"]) if "wram_safe" in c else "-"] if wram else [])


def as_expected(got, want):
    """Is a row of results what the row of the file says? `?` leaves a channel open, `?@N` one that is identical before frame N."""
    def ok(g, w):
        if not w.startswith("?"):
            return g == w
        return w == "?" or g == "=" or int(g.partition("@")[2]) >= int(w[2:])
    return len(got) == len(want) and all(map(ok, got, want))


def row_of(rows, jid):
    """The row of a job in what load_expect gave: its own, else the one for all others (`*`), or None."""
    return rows.get(jid, rows.get("*"))


def load_expect(path):
    """An expected-results file: `id frames video apu spc map ppu spcio`, tab-separated, # comments.
    Returns ({id: row}, SHA-1 of the ROM B from its `# rom` line or None)."""
    out, rom = {}, None
    with open(path, encoding="utf-8") as f:
        for l in f:
            if l.startswith("# rom "):
                rom = l.split()[2]
            elif l.strip() and not l.startswith("#"):
                t = l.rstrip("\n").split("\t")
                if t[0] in out:
                    raise SystemExit("%s: two rows for %s" % (path, t[0]))
                bad = [v for v in t[1:] if v.startswith("?") and not re.fullmatch(r"\?(@\d+)?", v)]
                if bad:
                    raise SystemExit("%s: %s: `%s` is neither ? nor ?@FRAME" % (path, t[0], bad[0]))
                out[t[0]] = t[1:]
    return out, rom


def expected_files(lst, name, own=False):
    """The files with the recorded results of a list on ROM `name`: LIST_<name>.tsv beside it; for a sample without one those
    of the lists it is taken from. own: the first in any case."""
    beside = lambda p: "%s_%s.tsv" % (os.path.splitext(p)[0], name)
    if own or lst.endswith(".jsonl") or os.path.isfile(beside(lst)):
        return [beside(lst)]
    return [beside(p) for p in dict.fromkeys(p for p, _ in sample_lines(lst))]


def short_path(p):
    """For a message: from the game's folder, when it is there (it can be on another drive)."""
    try:
        return os.path.relpath(p, ROOT).replace("\\", "/") if os.path.isabs(p) else p
    except ValueError:
        return p


def parse_b(specs):
    out = {}
    for s in specs:
        name, _, rom = s.partition("=")
        if not rom or name in ("base",) or name in out:
            raise SystemExit("--b wants NAME=ROM with a new name other than base: %r" % s)
        out[name] = rom
    return out


def join_parts(xs):
    """The records of one job, those of single ROMs ("part") put together. Two of the same ROM, or two that
    say different things of the original, stay apart: more than one record."""
    out = []
    for x in xs:
        same = lambda y: {k: v for k, v in y["a"].items() if k != "wall"}
        y = next((y for y in out if "part" in x and "part" in y and not set(x["part"]) & set(y["part"]) and same(x) == same(y)), None)
        if y is None:
            out.append(dict(x))
        else:
            y.update({k: v for k, v in x.items() if k in x["part"] or k == "store_differs"},
                     part=sorted(y["part"] + x["part"]), wall=round(y["wall"] + x["wall"], 1))
    return out


def results(out):
    """{job id: [its records without an error, its records with one]} over every results file of OUT."""
    recs = {}
    for fn in sorted(os.listdir(out)) if os.path.isdir(out) else ():
        if fn.startswith("results_") and fn.endswith(".jsonl"):
            with open(os.path.join(out, fn), encoding="utf-8") as f:
                for l in f:
                    if l.strip():
                        try:
                            x = json.loads(l)
                        except ValueError:          # a line cut short by a crash: its job has no record from it
                            print("%s: a line that is not a record was skipped" % fn)
                            continue
                        recs.setdefault(x["id"], ([], []))[1 if "error" in x else 0].append(x)
    return {i: (join_parts(good), errs) for i, (good, errs) in recs.items()}


def missing(recs, jid, names):
    """The ROMs of names a job has no result for yet (without names: ["base"] when it has none at all)."""
    good = recs.get(jid, ([], []))[0]
    return [n for n in names if not any(n in x for x in good)] if names else [] if good else ["base"]


def append_record(path, rec):
    """Add one line; a line that a crash cut short is ended first."""
    with open(path, "ab+") as f:
        if f.tell():
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")
        f.write(json.dumps(rec).encode() + b"\n")


def _test_hook(var):
    """Test hooks for selftest.py: when the file named by environment variable `var` exists,
    delete it and return True (so each hook fires once)."""
    p = os.environ.get(var)
    if p and os.path.exists(p):
        os.remove(p)
        return True
    return False


def claim(out, what, me):
    """Take a run, JOB@ROM, for worker `me`; False when another worker has it."""
    try:
        fd = os.open(os.path.join(out, "claims", what), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    os.write(fd, str(me).encode())
    os.close(fd)
    return True


def free_claims(out, me):
    """Give back what the ended worker `me` had taken and not finished."""
    recs = results(out)
    d = os.path.join(out, "claims")
    for what in os.listdir(d):
        p = os.path.join(d, what)
        jid, _, rom = what.rpartition("@")
        with open(p, encoding="utf-8") as f:
            mine = f.read() == str(me)
        if mine and (not os.path.exists(os.path.join(out, "original", jid + ".how")) if rom == "base" else missing(recs, jid, [rom])):
            os.remove(p)
            if rom == "base" and os.path.exists(os.path.join(out, "original", jid + ".failed")):
                os.remove(os.path.join(out, "original", jid + ".failed"))


def end_of(fd):
    """An event that is set when the other end of a pipe is closed: `run` holds that of its workers and writes nothing, so a worker
    learns that the run has ended, killed or not. It takes the number of the file: Python cannot end while a thread waits in a buffered read."""
    gone = threading.Event()

    def wait():
        try:
            while os.read(fd, 1):
                pass
        except (OSError, ValueError):
            pass
        gone.set()
    threading.Thread(target=wait, daemon=True).start()
    return gone


def worker(a):
    """Plays one job on one ROM at a time, the longest first. The original comes before the moved ROMs of the
    same job, unless its result is stored; whoever plays it leaves it in OUT/original/ for the others."""
    import numpy as np
    from snesdis.emu import mesen
    faulthandler.enable()               # a crash in the emulator core leaves the Python stack in the log
    roms = {"base": a.a, **parse_b(a.b)}
    js = load_list(a.list)
    if a.ids:
        want = want_ids(a.ids)
        js = [j for j in js if j["id"] in want]
    man = load_manifest(a.out)
    if man is None or man["harness"] != harness_shas():
        # an edit made while the run is on must not mix two harnesses in one folder
        print("the harness files are not those of %s/manifest.json" % a.out, flush=True)
        return STALE
    js.sort(key=lambda j: -j["frames"])
    out = a.out
    names_b = [n for n in roms if n != "base"]
    gone = end_of(sys.stdin.fileno()) if a.of_run else None
    for name in roms:
        os.makedirs(os.path.join(out, name), exist_ok=True)
    resf = os.path.join(out, "results_%d.jsonl" % a.worker)
    with open(os.path.join(out, "play_base.json"), encoding="utf-8") as f:
        play_base = set(json.load(f))   # the jobs whose original this run plays
    common = (man["roms"]["base"]["rom"], man["emulator"], man["harness"])
    here = BaseStore(os.path.join(out, "original"), *common)
    store = None if a.no_store else BaseStore(store_dir(), *common)
    recs = results(out)
    units = []
    for j in js:
        left = missing(recs, j["id"], names_b)
        if left:
            units += [(j, n) for n in ((["base"] if j["id"] in play_base else []) + left if names_b else left)]
    cdlp = os.path.join(out, "cdl_base_%d.bin" % a.worker)
    note = lambda j, end: os.path.join(out, "original", j["id"] + end)
    m = r = cdl_acc = None
    rc = 0

    def key_of(j):
        return here.key(j, man["states"].get("base/" + os.path.basename(j["state"])) if j.get("state") and not j.get("sram") else None)

    def ready(j, name):
        """True, False (not yet) or None (never in this run)."""
        if name != "base" and names_b and j["id"] in play_base and not os.path.exists(note(j, ".how")):
            return None if os.path.exists(note(j, ".failed")) else False
        if name == "base" or not j.get("state") or j.get("sram") or not a.wait_states:
            return True
        from snesdis.emu import mkstate
        done = mkstate.done(os.path.join(a.states, name))                       # first: a state may come in between
        return os.path.exists(os.path.join(a.states, name, os.path.basename(j["state"]))) or (None if done else False)

    def play(name, j):
        nonlocal m, r
        if m is None:
            m = mesen.Mesen(os.path.join(out, "home_%d" % a.worker))
            r = Runner(m, roms, a.states)
            if not a.no_warm:
                r.run_one(name, dict(j, frames=min(300, j["frames"]), id="warmup"))
        if _test_hook("JOBCMP_TEST_RAISE"):
            raise RuntimeError("test hook JOBCMP_TEST_RAISE")
        return r.run_one(name, j)

    def log_code(base):
        nonlocal cdl_acc
        cdl = np.frombuffer(base[3], dtype=np.uint8)
        if cdl_acc is None:
            cdl_acc = np.fromfile(cdlp, dtype=np.uint8) if os.path.exists(cdlp) else np.zeros(len(cdl), dtype=np.uint8)
        cdl_acc |= cdl
        cdl_acc.tofile(cdlp)

    def one(j, name):
        """Play a unit; its record, or None for the original of a job with moved ROMs."""
        t0 = time.time()
        key = key_of(j)
        if name == "base":
            found = store.get(key) if store else None
            if found is not None and not a.fresh_base:      # only without moved ROMs: nothing to play
                base, how, d = found, "stored", []
            else:
                base = play("base", j)
                d = result_diff(found, base) if found is not None else []
                how = "played, as stored" if found is not None and not d else "played"
                if store and (found is None or d):
                    store.put(key, base)
            if base[0].get("unmet"):
                print("%s base FAILED: %s" % (j["id"], "; ".join(base[0]["unmet"])), flush=True)
            if d:                       # the store must never give another result than the ROM does
                print("%s base: PLAYED AGAIN AND NOT AS STORED: %s" % (j["id"], ", ".join(d)), flush=True)
            log_code(base)
            if names_b:
                here.put(key, base)
                with open(note(j, ".tmp"), "w", encoding="utf-8") as f:
                    json.dump({"base": how, **({"store_differs": d} if d else {})}, f)
                os.replace(note(j, ".tmp"), note(j, ".how"))
                return None
            if a.keep_frames:
                keep_frames(out, "base", j["id"], base)
            return {"id": j["id"], "a": base[0], "base": how, **({"store_differs": d} if d else {}), "wall": round(time.time() - t0, 1)}
        if j["id"] in play_base:
            base = here.get(key)
            with open(note(j, ".how"), encoding="utf-8") as f:
                how = json.load(f)
        else:
            base, how = store.get(key) if store else None, {"base": "stored"}
            if name == next(n for n in names_b if n in missing(recs, j["id"], names_b)) and base is not None:
                log_code(base)
        if base is None:                # the stored result was damaged
            base, how = play("base", j), {"base": "played"}
            log_code(base)
            if store:
                store.put(key, base)
        b = play(name, j)
        if b[0].get("unmet"):
            print("%s %s FAILED: %s" % (j["id"], name, "; ".join(b[0]["unmet"])), flush=True)
        c = compare(base[1], b[1], base[2], b[2])
        if differs(c, a.wram) or a.keep_frames:
            keep_frames(out, name, j["id"], b)
            keep_frames(out, "base", j["id"], base)
        print("%s %s %s" % (j["id"], name, line(c, a.wram)), flush=True)
        return {"id": j["id"], "a": base[0], **how, "part": [name], name: dict(c, b=b[0]), "wall": round(time.time() - t0, 1)}
    try:
        while units and not os.path.exists(os.path.join(out, "STOP")) and not (gone and gone.is_set()):
            later, took = [], False
            for i, (j, name) in enumerate(units):
                ok = ready(j, name)
                if ok is None:
                    continue
                if not ok:
                    later.append((j, name))
                    continue
                if not claim(out, "%s@%s" % (j["id"], name), a.worker):
                    continue
                took = True
                try:
                    rec = one(j, name)
                except Exception as e:      # noqa: BLE001  one failed job must not end the list
                    append_record(resf, {"id": j["id"], "error": repr(e)[:300]})
                    if name == "base":
                        open(note(j, ".failed"), "w").close()
                    print("ERROR", j["id"], repr(e)[:200], flush=True)
                    if isinstance(e, RuntimeError) and "timeout" in str(e):
                        return rc
                    rec = None
                if rec:
                    append_record(resf, rec)
                    if _test_hook("JOBCMP_TEST_EXIT"):
                        # end the process with a non-zero status after this job, as a crash would. The
                        # emulator is closed first: a process that exits with the core still open
                        # (os._exit, TerminateProcess) can be left hanging in its termination on Windows.
                        return 3
                later += units[i + 1:]      # from the start again: a longer job may be ready by now
                break
            units = later
            if units and not took:
                time.sleep(0.3)
    finally:
        if m is not None:
            m.close()
    return rc


def keep_frames(out, name, jid, result):
    import numpy as np
    p = os.path.join(out, name, jid)
    tmp = "%s.%d" % (p, os.getpid())            # two workers may keep the original's frames of a job at once
    np.save(tmp + ".npy", result[1])
    with open(tmp + ".spcio.txt", "w", encoding="utf-8") as f:
        f.write(result[2])
    for ext in (".npy", ".spcio.txt"):
        try:
            os.replace(tmp + ext, p + ext)
        except PermissionError:                 # the other one is writing the same bytes just now
            os.remove(tmp + ext)


def line(c, wram=False):
    n, first = c.get("wram_safe", (0, 0))
    more = "; wram_safe %d from %d, not judged" % (n, first) if n and not wram else ""
    if not differs(c, wram):
        return "identical (%d frames, spcio %d blocks)%s" % (c["frames"], c["spcio"][1], more)
    parts = ["wram_safe %d from %d" % (n, first)] if n and wram else []
    parts += ["%s %d from %d" % (k, c[k][0], c[k][1]) for k, _ in CHANNELS if c[k][0]]
    if c["spcio"][0]:
        parts.append("spcio from block %d (frame %d)" % (c["spcio"][2], c["spcio"][1]))
    if c["len_a"] != c["len_b"]:
        parts.append("length %d / %d" % (c["len_a"], c["len_b"]))
    return "differ: " + ", ".join(parts) + more


def default_workers():
    """Emulator processes at once when --workers is not given: one per processor the system shows, less
    two for everything else."""
    return max(1, (os.cpu_count() or 2) - 2)


def run(a):
    """Start the workers and start again those that end with a non-zero exit status."""
    from snesdis.emu import mesen
    a.list = list_path(a)
    if a.list is None:
        raise SystemExit("a job list, or --sample")
    js = load_list(a.list)
    if a.ids:
        want = want_ids(a.ids)
        unknown = want - {j["id"] for j in js}
        if unknown:
            raise SystemExit("not in %s: %s" % (a.list, ", ".join(sorted(unknown))))
        js = [j for j in js if j["id"] in want]
    roms = {"base": a.a, **parse_b(a.b)}
    with open(a.a, "rb") as f:
        bad = lint_list(js, f.read())
    if bad:
        raise SystemExit("%s:\n  %s" % (a.list, "\n  ".join(bad)))
    for j in js:
        if j.get("port2", "none") not in mesen.PORT2_KINDS:
            raise SystemExit("job %s: port2 %r" % (j["id"], j["port2"]))
    os.makedirs(a.out, exist_ok=True)
    settle_manifest(a.out, make_manifest(roms, js, a.states, a.wait_states),
                    [x for x in (a.adopt or "").split(",") if x], a.redo)
    claims = os.path.join(a.out, "claims")          # of a run that has ended
    shutil.rmtree(claims, ignore_errors=True)
    os.makedirs(claims, exist_ok=True)
    recs = results(a.out)
    names_b = [n for n in roms if n != "base"]
    left_of = {j["id"]: missing(recs, j["id"], names_b) for j in js}
    todo = [j for j in js if left_of[j["id"]]]
    # the original is played for the jobs it has no stored result of
    man = load_manifest(a.out)
    st = None if a.no_store else BaseStore(store_dir(), man["roms"]["base"]["rom"], man["emulator"], man["harness"])
    base_state = lambda j: man["states"].get("base/" + os.path.basename(j["state"])) if j.get("state") and not j.get("sram") else None
    play_base = [j["id"] for j in todo if st is None or a.fresh_base or not os.path.exists(st.path(st.key(j, base_state(j))))]
    with open(os.path.join(a.out, "play_base.json"), "w", encoding="utf-8") as f:
        json.dump(play_base, f)
    shutil.rmtree(os.path.join(a.out, "original"), ignore_errors=True)
    os.makedirs(os.path.join(a.out, "original"))
    t0 = time.time()
    base = command("emu jobcmp", "worker", a.list, a.out, "--states", a.states, "--a", a.a)
    for s in a.b:
        base += ["--b", s]
    for flag, on in (("--keep-frames", a.keep_frames), ("--no-warm", a.no_warm), ("--fresh-base", a.fresh_base), ("--no-store", a.no_store),
                     ("--wait-states", a.wait_states), ("--wram", a.wram)):
        base += [flag] if on else []
    if a.ids:
        base += ["--ids", a.ids]
    units = sum(len(v) for v in left_of.values()) + (len(play_base) if names_b else 0)
    tasks = list(range(min(a.workers or default_workers(), units)))
    if tasks:
        print("%d job(s), %d frames per ROM, %d worker(s)" % (len(todo), sum(j["frames"] for j in todo), len(tasks)), flush=True)
    running, rc, respawned = {}, 0, {}
    while tasks or running:
        while tasks:
            i = tasks.pop(0)
            log = open(os.path.join(a.out, "log_%d.txt" % i), "a", encoding="utf-8")
            p = subprocess.Popen(base + ["--worker", str(i), "--of-run"], cwd=ROOT, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
            running[i] = (p, log)
        time.sleep(0.2)
        for i, (p, log) in list(running.items()):
            if p.poll() is None:
                continue
            del running[i]
            log.close()
            if p.returncode:
                n = respawned.get(i, 0)
                print("worker %d (pid %d) ended with exit status %d (0x%X); see %s"
                      % (i, p.pid, p.returncode, p.returncode & 0xFFFFFFFF, log.name), flush=True)
                free_claims(a.out, i)
                if n < a.respawns and p.returncode != STALE:
                    respawned[i] = n + 1
                    tasks.append(i)
                    print("worker %d: started again (%d of at most %d)" % (i, n + 1, a.respawns), flush=True)
                else:
                    print("worker %d: gave up after %d restart(s)" % (i, n), flush=True)
                    rc = rc or p.returncode
    shutil.rmtree(os.path.join(a.out, "original"), ignore_errors=True)
    if a.wait_states:
        add_states(a.out, roms, js, a.states)
    if respawned:
        print("restarted: %s" % ", ".join("worker %d %dx" % kv for kv in respawned.items()), flush=True)
    a.expect, a.partial, a.other_rom, a.write_expect = None, False, False, None
    srec = summary(a)
    recs = results(a.out)
    new = [recs[j["id"]][0][-1] for j in todo if recs.get(j["id"], ([], []))[0]]
    if new:
        n = sum(sum(x[k]["len_b"] for k in left_of[x["id"]] if k != "base" and k in x) + (0 if x["base"] == "stored" else x_frames(x, js)) for x in new)
        wall = time.time() - t0
        print("%d job(s) in %.0f s: %d frames played, %.0f per second; the original's result was stored for %d of them"
              % (len(new), wall, n, n / wall, sum(x["base"] == "stored" for x in new)), flush=True)
    left = [j["id"] for j in js if missing(recs, j["id"], names_b)]
    if left:
        # a job that raised a Python error, or those of a worker that gave up: the same command
        # runs them, as jobs with a result are skipped
        print("%d job(s) without a result: run the same command again to run them (%s%s)"
              % (len(left), ", ".join(left[:5]), ", ..." if len(left) > 5 else ""), flush=True)
        rc = rc or 1
    return rc or srec


def x_frames(rec, js):
    """Frames of the original's run of a record."""
    return next((c["len_a"] for c in rec.values() if isinstance(c, dict) and "len_a" in c),
                next(j["frames"] for j in js if j["id"] == rec["id"]))


def summary(a):
    a.list = list_path(a)
    sample = sample_of(a.list)
    recs = results(a.out)
    man = load_manifest(a.out)
    bad = []                                    # (what is wrong, the jobs): any of them is exit 1

    def wrong(what, ids=None):
        """ids None: a fault of the folder or the call; else of these jobs, if there are any."""
        if ids is None or ids:
            bad.append((what, list(ids or ())))

    # the jobs wanted
    js = load_list(a.list) if a.list else None
    partial = bool(a.ids or a.partial)
    if js is not None:
        order = [j["id"] for j in js]
        if len(set(order)) != len(order):
            wrong("ids twice in %s" % a.list, sorted({i for i in order if order.count(i) > 1}))
            order = list(dict.fromkeys(order))
    else:
        order = sorted(man["jobs"] if man else recs)
    known = set(order)
    if a.ids:
        want = want_ids(a.ids)
        if want - known:
            wrong("asked for, not in the list", sorted(want - known))
        order = [i for i in order if i in want]
    elif a.partial:
        order = [i for i in order if i in recs]
    if man is None:
        if not partial:
            wrong("%s has no manifest.json: what the results were made from is unknown" % a.out)
    elif js is not None:
        wrong("run from another definition than the one in %s" % a.list,
              [j["id"] for j in js if j["id"] in order and man["jobs"].get(j["id"]) not in (None, job_sha(j))])

    # the ROMs wanted
    names = sorted((set(man["roms"]) if man else
                    {k for good, _ in recs.values() for x in good for k, c in x.items() if isinstance(c, dict) and "frames" in c})
                   - {"base"})
    if a.b:
        want_b = [s.partition("=")[0] for s in a.b]
        if man and set(want_b) - set(names):
            wrong("no results for ROM %s (the folder has: %s)" % (", ".join(sorted(set(want_b) - set(names))), ", ".join(names) or "base only"))
        names = want_b
    expect = None
    if a.expect:
        if len(names) != 1:
            raise SystemExit("summary --expect: %s holds results for %s; give --b NAME" % (a.out, ", ".join(names) or "the original only"))
        files = [a.expect]
        if a.expect == "auto":                  # LIST_<ROM name>.tsv beside the list, or beside each list of a sample
            if a.list is None:
                raise SystemExit("--expect auto needs --list or --sample")
            files = expected_files(a.list, names[0])
        expect, erom = {}, None
        for fn in files:
            rows, rom_ = load_expect(fn)
            if "*" in rows:
                own = fn if a.expect != "auto" else expected_files(a.list, names[0], True)[0]
                mine = order if fn == own else [i for p, i in sample_lines(a.list) if expected_files(p, names[0]) == [fn]]
                rows = {**{i: list(rows["*"]) for i in mine}, **{i: r for i, r in rows.items() if i != "*"}}
            if erom not in (None, rom_):
                wrong("%s was recorded on another ROM than the file before it" % fn)
            expect.update({k: v for k, v in rows.items() if not sample or k in known})
            erom = rom_
        a.expect = ", ".join(short_path(f) for f in files)
        if erom and man and names[0] in man["roms"] and man["roms"][names[0]]["rom"] != erom:
            (print if a.other_rom else wrong)("%s was recorded on ROM %s, the results are from %s" % (a.expect, erom, man["roms"][names[0]]["rom"]))
        wrong("no row in %s" % a.expect, [i for i in order if i not in expect])
        if not partial:
            wrong("a row in %s and not in the list" % a.expect, [i for i in expect if i not in known])

    # the records
    wrong("no record", [i for i in order if i not in recs])
    wrong("only an error (a rerun of `run` retries it)", [i for i in order if i in recs and not recs[i][0]])
    wrong("more than one record", [i for i in order if i in recs and len(recs[i][0]) > 1])
    if not a.ids:
        wrong("a record, but not in the list", sorted(set(recs) - known))
    tot, chk, failed, norom, nowram, nb, loose = {n: [0, 0, 0] for n in names}, [0, 0], [], [], [], 0, 0
    for jid in order:
        good, errs = recs.get(jid, ([], []))
        if not good:
            for x in errs[-1:]:
                print("%-28s ERROR %s" % (jid, x["error"]))
            continue
        rows = {}
        for x in good:                          # normally one
            un = {n: (x["a"] if n == "base" else x.get(n, {}).get("b", {})).get("unmet") for n in ["base"] + names if n in x or n == "base"}
            for n, u in un.items():
                if u:
                    print("%-28s %-6s FAILED: %s" % (jid, n, "; ".join(u)))
            if any(un.values()):
                failed.append(jid)
            else:
                nb += 1
            for name in names:
                c = x.get(name)
                if c is None:
                    norom.append(jid)
                    continue
                t = tot[name]
                bad_here = un.get("base") or un.get(name)
                t[2 if bad_here else 1 if differs(c, a.wram) else 0] += 1
                if a.wram and "wram_safe" not in c:
                    nowram.append(jid)
                got = result_row(c, a.wram or bool(expect) and len(expect.get(jid, ())) > len(CHANNELS) + 2)
                if rows.setdefault(name, got) != got:
                    wrong("records that contradict each other on ROM %s" % name, [jid])
                note = ""
                if expect is not None and jid in expect:
                    if len(expect[jid]) < len(got):     # a file without wram_safe: with --wram there must be no difference
                        expect[jid] = expect[jid] + ["="] * (len(got) - len(expect[jid]))
                    ok = as_expected(got, expect[jid]) and not bad_here
                    loose += ok and any(w.startswith("?") and (g != "=" if i else "/" in g) for i, (g, w) in enumerate(zip(got, expect[jid])))
                    chk[0 if ok else 1] += 1
                    note = ("  [as expected]" if ok else "  [FAILED, see above]" if bad_here else
                            "  [EXPECTED %s, GOT %s]" % (" ".join(expect[jid]), " ".join(got)))
                print("%-28s %-6s %s%s" % (jid, name, line(c, a.wram), note))
    wrong("no result for a wanted ROM", dict.fromkeys(norom))
    wrong("--wram, and wram_safe was not recorded ([emulator] wram_exclude)", dict.fromkeys(nowram))
    wrong("did not do what the job says (FAILED above)", dict.fromkeys(failed))
    for name, (same, diff, f) in tot.items():
        print("%s: %d identical, %d differ%s" % (name, same, diff, ", %d failed" % f if f else ""))
    if not names:
        print("base: %d job(s) did what they say, %d failed" % (nb, len(failed)))
    if expect is not None:
        print("expected results (%s): %d as expected, %d not%s" % (a.expect, chk[0], chk[1], ", %d with a difference in a channel that is not judged (?)" % loose if loose else ""))
        if chk[1]:
            wrong("%d result(s) not as expected" % chk[1])
    wrong("the original's stored result was not what it did when played again", [i for i in order for x in recs.get(i, ([],))[0] if x.get("store_differs")])
    for fn, *_ in (man or {}).get("adopted", ()):
        print("note: %s changed while this folder was filled, and was adopted (--adopt)" % fn)
    if a.write_expect and not bad:
        if len(names) != 1:
            raise SystemExit("summary --write-expect: give --b NAME")
        with open(a.write_expect, "w", encoding="utf-8", newline="\n") as f:
            f.write("# rom %s\n# id\t%s\n" % (man["roms"][names[0]]["rom"], "\t".join(["frames"] + [k for k, _ in CHANNELS] + ["spcio"] + (["wram_safe"] if a.wram else []))))
            f.writelines("\t".join([i] + list(result_row(recs[i][0][0][names[0]], a.wram))) + "\n" for i in order)
        print("%s: %d row(s) written" % (a.write_expect, len(order)))
    for w, ids in bad:
        print("PROBLEM: %s%s" % (w, ": %d job(s): %s" % (len(ids), ", ".join(ids)) if ids else ""))
    if sample:
        print("SAMPLE: %d of the %d jobs of the lists it is taken from; it says nothing about the others" % sample)
    print("%s of %d wanted job(s)%s: %s" % ("PARTIAL check" if partial else "SAMPLE check" if sample else "check", len(order),
          " (%d in the list)" % len(known) if partial else "", "NOT OK" if bad else "ok"))
    return 1 if bad else 0


def cdl(a):
    import numpy as np
    parts = sorted(fn for fn in os.listdir(a.out) if fn.startswith("cdl_base_") and fn.endswith(".bin"))
    if not parts:
        raise SystemExit("no cdl_base_*.bin in %s" % a.out)
    acc = None
    for fn in parts:
        x = np.fromfile(os.path.join(a.out, fn), dtype=np.uint8)
        acc = x if acc is None else acc | x
    acc.tofile(a.file)
    print("%s: OR of %s; %d of %d bytes executed or read" % (a.file, ", ".join(parts), int((acc != 0).sum()), len(acc)))
    return 0


def branches(a):
    """Outcomes of the conditional branches in a code/data log (see `branches` in the docstring)."""
    from snesdis import show
    prog = show.load()[1]
    with open(a.file, "rb") as f:
        log = f.read()
    code, jump, call = 1, 4, 8
    n = {"all": 0, "run": 0, "both": 0, "maybe": 0, "always": 0, "never": 0}
    for off in prog.insn_offs:
        op = prog.img[off]
        if op & 0x1F != 0x10 or off + 2 >= len(log):         # BPL BMI BVC BVS BCC BCS BNE BEQ; ROM only
            continue
        n["all"] += 1
        if not log[off] & code:
            continue
        n["run"] += 1
        d = prog.img[off + 1]
        fall = off + 2
        to = fall + d - (256 if d & 0x80 else 0)
        # who else can have jumped to TO: every reference except an instruction that never ran
        others = [r for r, *_ in prog.refs.get(to, ()) if r != off and (r not in prog.insn or r >= len(log) or log[r] & code)]
        taken = 0 if not log[to] & jump else 1 if others else 2
        passed = 0 if not log[fall] & code else 1 if log[fall] & (jump | call) else 2
        n["both"] += taken == 2 and passed == 2
        n["maybe"] += taken > 0 and passed > 0 and taken + passed < 4
        n["always"] += passed == 0
        n["never"] += taken == 0
    print("%s: %d conditional branches in the ROM's code, %d executed" % (a.file, n["all"], n["run"]))
    print("both outcomes seen: %d for certain, %d at most (%.1f to %.1f %% of the executed, %.1f to %.1f %% of all)" % (
        n["both"], n["both"] + n["maybe"], 100.0 * n["both"] / max(n["run"], 1),
        100.0 * (n["both"] + n["maybe"]) / max(n["run"], 1), 100.0 * n["both"] / max(n["all"], 1),
        100.0 * (n["both"] + n["maybe"]) / max(n["all"], 1)))
    print("one outcome only: %d always taken, %d never taken; %d cannot be told (another jump leads to the same place)" % (
        n["always"], n["never"], n["maybe"]))
    return 0


def diff(a):
    """Compare two result folders record by record (everything but times)."""
    ra, rb = results(a.out), results(a.other)

    def strip(x):
        """A record without its times and without where the original's result came from."""
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if k not in ("wall", "base", "part")}
        return x
    both = sorted(set(ra) & set(rb))
    bad = [i for i in both if [strip(x) for x in ra[i][0]] != [strip(x) for x in rb[i][0]]]
    only = sorted(set(ra) ^ set(rb))
    how = lambda r: ", ".join("%d %s" % (n, k) for k, n in sorted(collections.Counter(x.get("base") for i in both for x in r[i][0]).items()))
    print("%s: original %s\n%s: original %s" % (a.out, how(ra), a.other, how(rb)))
    print("%d job(s) in both folders, %d with other results%s; %d in one folder only%s" % (
        len(both), len(bad), ": " + ", ".join(bad) if bad else "", len(only), ": " + ", ".join(only[:10]) if only else ""))
    return 1 if bad or only or not both else 0


def job_features(j, rows):
    """What a job is an example of, as texts (sample). rows: {ROM name: its expected row or None}."""
    act = j.get("action") or {}
    out = ["action " + ("+".join(sorted(act)) or "none"),
           "state " + (os.path.basename(j["state"]).split(".")[0] if j.get("state") else "power-on"),
           "port 2 " + j.get("port2", "none"), "coverage set " + j.get("set", "legit")]

    def profiles(name, opt):
        yield "input " + name
        for ph in opt.get("phases", ()):
            yield from profiles(ph[0], ph[2] if len(ph) > 2 else {})
        for k in opt:
            yield "option %s of %s" % (k, name)
    out += profiles(j.get("profile", "none"), j.get("profile_opt") or {})
    if "trigger" in act:
        out.append("trigger $%X00" % (int(act["trigger"]) >> 8))
    for r in j.get("require") or ():
        out += ["requires " + k for k in r if k not in ("why", "from", "until")]
    fixed = ("id", "state", "pokes", "action", "frames", "seed", "profile", "profile_opt", "input_after", "set", "require", "note", "port2")
    out += ["field " + k for k in j if k not in fixed] + (["field pokes"] if j.get("pokes") else [])
    for name, row in sorted(rows.items()):
        if row:
            ch = [k for k, v in zip([c for c, _ in CHANNELS] + ["spcio", "wram_safe"], row[1:]) if v != "="] + (["length"] if "/" in row[0] else [])
            out.append("%s: %s" % (name, "differs in " + "+".join(ch) if ch else "identical"))
    return out


def sample(a):
    """Choose a sample of the lists: for every feature (job_features) the cheapest jobs that have it, then
    the jobs that run the most code nothing chosen before runs, per frame, from the stored results of
    the original (none without them), up to --jobs."""
    import numpy as np
    from snesdis.emu import mesen
    jobs_, feats, groups = {}, {}, {}
    for lst in a.lists:
        stem = os.path.splitext(lst)[0]
        exp = {fn[len(os.path.basename(stem)) + 1:-4]: load_expect(os.path.join(os.path.dirname(lst) or ".", fn))[0]
               for fn in sorted(os.listdir(os.path.dirname(lst) or "."))
               if fn.startswith(os.path.basename(stem) + "_") and fn.endswith(".tsv")}
        for j in load_list(lst):
            k = (os.path.basename(lst), j["id"])
            jobs_[k] = j
            feats[k] = set(job_features(j, {n: row_of(r, j["id"]) for n, r in exp.items()}))
            groups.setdefault("group %s of %s" % (j["id"].split("_")[0], k[0]), []).append(k)
    for g, ks in groups.items():            # ids that start alike: the jobs of one purpose, when there are several
        for k in ks if len(ks) >= 8 else ():
            feats[k].add(g)
    left = {f: min(a.each, sum(f in v for v in feats.values())) for v in feats.values() for f in v}
    chosen = {}

    def take(k, why):
        chosen[k] = why
        for f in feats[k]:
            left[f] = max(0, left[f] - 1)
    while any(left.values()):
        k = max((k for k in jobs_ if k not in chosen),
                key=lambda k: (sum(left[f] > 0 for f in feats[k]) / (jobs_[k]["frames"] + 500.0), k))
        take(k, ", ".join(sorted(f for f in feats[k] if left[f] > 0)))
    print("%d jobs, %d frames cover all %d features" % (len(chosen), sum(jobs_[k]["frames"] for k in chosen), len(left)))
    st = BaseStore(store_dir(), _sha(a.a), _sha(mesen.DLL_PATH), harness_shas())
    code = {}
    for k, j in jobs_.items():
        r = st.get(st.key(j, _sha(os.path.join(a.states, "base", os.path.basename(j["state"]))) if j.get("state") and not j.get("sram") else None))
        if r is not None:
            code[k] = np.packbits(np.frombuffer(r[3], dtype=np.uint8) & 1)
    if code:
        bits = lambda x: int(np.bitwise_count(x).sum())
        every = np.bitwise_or.reduce(list(code.values()))
        have = np.bitwise_or.reduce([code[k] for k in chosen if k in code] or [np.zeros_like(every)])
        n0 = bits(have)
        while len(chosen) < a.jobs:
            gain = {k: bits(c & ~have) for k, c in code.items() if k not in chosen}
            k = max(gain, key=lambda k: (gain[k] / (jobs_[k]["frames"] + 500.0), k), default=None)
            if not gain.get(k):
                break
            take(k, "%d code bytes no job above runs" % gain[k])
            have = have | code[k]
        print("code bytes of the original run: %d by the jobs chosen for their features, %d by the sample, %d by all %d jobs with a stored result"
              % (n0, bits(have), bits(every), len(code)))
    lines = ["%s %s  # %s" % (k + (why,)) for k, why in sorted(chosen.items(), key=lambda t: jobs_[t[0]]["frames"])]
    with open(a.out, "w", encoding="utf-8", newline="\n") as f:
        f.write("# Sample for everyday changes: `jobcmp.py run --sample`. Lines: LIST ID  # what the job was chosen for.\n"
                "# Chosen by `jobcmp.py sample` (docs/emulator.md, \"The sample\"). %d jobs, %d frames per ROM.\n"
                % (len(chosen), sum(jobs_[k]["frames"] for k in chosen)) + "\n".join(lines) + "\n")
    print("%s: %d of %d jobs, %d of %d frames" % (a.out, len(chosen), len(jobs_), sum(jobs_[k]["frames"] for k in chosen), sum(j["frames"] for j in jobs_.values())))
    return 0


def store(a):
    d = store_dir()
    files = [os.path.join(r, f) for r, _, fs in os.walk(d) for f in fs]
    if a.clear:
        for f in files:
            os.remove(f)
    print("%s: %d stored results, %.0f MB%s" % (d, len(files), sum(os.path.getsize(f) for f in files if not a.clear) / 1e6,
                                                ", removed" if a.clear else ""))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("run", "worker"):
        p = sub.add_parser(cmd)
        p.add_argument("list", nargs="?" if cmd == "run" else None, help="job list (.jsonl) or sample (.txt); none with --sample")
        p.add_argument("out")
        p.add_argument("--states", required=True, help="directory with one subdirectory of states per ROM name")
        p.add_argument("--a", default=ROM, help="ROM A (name base)")
        p.add_argument("--b", action="append", default=[], help="NAME=ROM, repeatable; none: ROM A alone")
        p.add_argument("--ids", help="only these job ids (comma-separated, or @FILE: one per line)")
        p.add_argument("--keep-frames", action="store_true", help="keep the per-frame arrays of every job")
        p.add_argument("--wram", action="store_true", help="judge the channel wram_safe too")
        p.add_argument("--no-warm", action="store_true", help="no warm-up run")
        p.add_argument("--fresh-base", action="store_true", help="play the original too, although its results are stored, and "
                       "fail when they are not the stored ones")
        p.add_argument("--no-store", action="store_true", help="neither use nor write stored results of the original")
        p.add_argument("--wait-states", action="store_true", help="the start states of the moved ROMs are being made: play a "
                       "job when its state is there (OUT/STOP ends the wait)")
        if cmd == "run":
            p.add_argument("--sample", action="store_true", help="the jobs of the profile's sample ([emulator] sample)")
            p.add_argument("--workers", type=int, help="emulator processes at once (about 200 MB each; default: processors - 2)")
            p.add_argument("--adopt", metavar="FILE,...", help="continue a folder although these harness files differ from "
                           "its manifest: you say that the change cannot alter a result")
            p.add_argument("--redo", action="store_true", help="continue a folder in which jobs are now defined otherwise: "
                           "only those run again")
            p.add_argument("--respawns", type=int, default=10,
                           help="restarts per worker after its process ends with a non-zero status")
        else:
            p.add_argument("--worker", type=int, default=0)
            p.add_argument("--of-run", action="store_true", help=argparse.SUPPRESS)
    p = sub.add_parser("summary")
    p.add_argument("out")
    p.add_argument("--list", help="job list or sample: the jobs wanted (default: those of the folder's manifest)")
    p.add_argument("--sample", action="store_true", help="the jobs wanted are those of the profile's sample")
    p.add_argument("--b", action="append", default=[], help="only this ROM name")
    p.add_argument("--expect", help="expected-results file (one ROM B: give --b NAME when there are several), or `auto`: "
                   "LIST_NAME.tsv beside the list, or beside every list a sample is taken from")
    p.add_argument("--write-expect", metavar="FILE", help="write the rows as an expected-results file (one ROM B; look at every "
                   "row that is not all `=` first). Nothing is written when anything is wrong")
    p.add_argument("--other-rom", action="store_true", help="allow --expect rows recorded on another build of the moved ROM: "
                   "a changed row then needs a look, not always a fix")
    p.add_argument("--wram", action="store_true", help="judge the channel wram_safe too; with --write-expect: write its column")
    p.add_argument("--ids", help="check only these jobs (comma-separated, or @FILE); the output says PARTIAL")
    p.add_argument("--partial", action="store_true", help="check only the jobs with a record; the output says PARTIAL")
    p = sub.add_parser("lint")
    p.add_argument("list")
    p.add_argument("--a", default=ROM, help="ROM A (its tables)")
    p = sub.add_parser("branches")
    p.add_argument("file", help="code/data log of the original ROM (from `cdl`)")
    p = sub.add_parser("cdl")
    p.add_argument("out")
    p.add_argument("file")
    p = sub.add_parser("diff")
    p.add_argument("out")
    p.add_argument("other")
    p = sub.add_parser("sample")
    p.add_argument("lists", nargs="+")
    p.add_argument("--out", required=True)
    p.add_argument("--states", required=True, help="as for run; the stored results of the original are looked up by its states")
    p.add_argument("--jobs", type=int, default=50, help="size to fill up to with jobs that add code (default 50)")
    p.add_argument("--each", type=int, default=1, help="jobs per feature")
    p.add_argument("--a", default=ROM)
    p = sub.add_parser("store")
    p.add_argument("--clear", action="store_true", help="remove every stored result")
    a = ap.parse_args(argv)
    if a.cmd == "run" and a.workers is not None and a.workers < 1:
        ap.error("--workers must be at least 1")
    return {"run": run, "worker": worker, "cdl": cdl, "lint": lint, "branches": branches, "diff": diff, "store": store, "sample": sample,
            "summary": summary}[a.cmd](a)
