"""jobs.py -- one bounded emulator job: load a state, write RAM, make the game run something, play.

A job is a dict (JSON in the batch files):

    {"id": "door_012",              unique name
     "state": "build/.../x.mss",    savestate to start from (paths relative to the game root); without
                                    it (and without "sram") the job starts at power-on
     "pokes": [["7ECF20", "05"], ...],   WRAM writes before the first frame (hex address, hex bytes)
     "action": {"write": [[addr, hex], ...], "when": [[addr, mask, value], ...]}
                                    RAM writes at the first frame end where every (byte & mask) == value
                                    ("when" may be missing: the first frame end the game is ready). A game's
                                    plug-in adds its own actions (emu/game.py; for example {"warp": 18});
               null                 nothing: just play
     "frames": 900,                 frames to run after loading
     "seed": 1, "profile": "blind", seeded pad input (explore.py profiles; "none", the default: no input)
     "input_after": 0,              frames after the action fired before input starts
     "set": "legit" | "forced",     which coverage set the job's trace belongs to (batch.py)
     "sram": "x.srm",               power on with this battery file instead of loading a state
     "inputs": "x.inp",             input script / pad log played first (random input follows)
     "pad2": "blind",               random input on a second pad (seed + 7); it reaches the game
                                    only when something is plugged into port 2 (batch.py
                                    --port2, or the job's own "port2" in jobcmp.py)
     "port2": "pad" | "multitap",   what jobcmp.py plugs into controller port 2 for this job
                                    (mesen.Mesen port2); without it the port is empty
     "hooks": [{...}, ...],         WRAM writes or copies at frames counted from the action,
                                    with conditions on live RAM (see run_hooks below; forced)
     "repoke": [["7EE182", "E703"], ...],   WRAM writes repeated every frame after the action
                                    fired (keep the party alive in boss fights)
     "late_pokes": [[600, "7EE782", "0100"], ...]}   WRAM writes once, N frames after the action
                                    fired (lower a boss's hp so it reaches its last
                                    phases and its death); both make a job `forced`
     "require": [{...}, ...],       what the run must have done for the job to count: the
                                    instructions executed, RAM values, ... (class Require below;
                                    checked by jobcmp.py)
     "note": "..."}                 what the job is, where its name says something else; not used

plus the fields the plug-in handles (EmuGame.job_fields).

An action starts at the first frame end where the game is ready for it (EmuGame.ready). The pokes,
hooks and writes are the only changes made to a running game from outside; a job with writes that
change game state (party, items, flags) belongs in the `forced` set.
"""
import json
import os
import random

from snesdis.emu import ram, wramptr
from snesdis.emu.game import GAME, Requirement
from snesdis.emu.env import M, ROOT

CDL_CODE = 1


def rpath(p):
    return p if os.path.isabs(p) else os.path.join(ROOT, p)


def shift_map_of(rom):
    """The shift map beside a moved ROM, or None (the original has none)."""
    p = os.path.join(os.path.dirname(os.path.abspath(rom)), "shift-map.tsv")
    return p if os.path.exists(p) else None


_shift_maps = {}


def load_shift_map(path):
    """wramptr.ShiftMap of a path, read once per version of the file; None for None."""
    if path is None:
        return None
    key = (os.path.abspath(path), os.stat(path).st_mtime_ns)
    if key not in _shift_maps:
        _shift_maps[key] = wramptr.ShiftMap(path)
    return _shift_maps[key]


def use_rom(rom_path, shift_map=None):
    """Tell the plug-in which ROM runs next: in a shifted build (tools/build.py --shift) routines have
    moved. The addresses come from the build's shift map, by default shift-map.tsv beside the ROM;
    a ROM without one (the original, a MATCH build) keeps the original's."""
    GAME.use_rom(rom_path, load_shift_map(shift_map or shift_map_of(rom_path)))


class Action:
    """A job's action, checked: a generic one (`write`, `when`) or the plug-in's."""

    def __init__(self, action):
        self.when = self.write = self.game = None
        if "write" in action or "when" in action:
            if set(action) - {"write", "when"} or not action.get("write"):
                raise ValueError("unknown action %r" % (action,))
            self.when = _ram_tests(action.get("when", ()))
            self.write = [(int(a, 16), bytes.fromhex(h)) for a, h in action["write"]]
        else:
            self.game = GAME.compile_action(action)

    def ready(self, w):
        if self.when:
            return all(w[i] & mk == v for i, mk, v in self.when)
        return GAME.ready(w)

    def start(self, m):
        if self.write is None:
            GAME.start(m, self.game)
        else:
            for a, b in self.write:
                poke(m, a, b)


def poke(m, addr, data):
    for i, v in enumerate(data):
        m.write(addr + i, v)


def _hex_tests(conds):
    return [(int(a, 16), int(mk, 16), int(v, 16)) for a, mk, v in conds]


def _ram_tests(conds):
    """The same with offsets in the RAM image (ram.py) in place of the addresses."""
    out = [(ram.index(a), mk, v) for a, mk, v in _hex_tests(conds)]
    if any(i is None for i, _, _ in out):
        raise ValueError("a test of RAM names addresses 7E0000-7FFFFF%s: %r" % (", 003000-0037FF, 400000-..." if ram.size() > ram.WRAM else "", conds))
    return out


def parse_hooks(job):
    """job["hooks"]: a list of RAM hooks, run every frame from the frame the action fired
    (frame 0 when the job has no action), after the job's repoke / late_pokes writes
    and those of the plug-in and before the frame's input is set. Fields of one hook (rel = frames since the
    action fired):

        "at": 0, "until": 10**9    run while at <= rel <= until
        "every": 1                 ... on every n-th frame of that span, counted from "at"
        "if": [[addr, mask, value], ...]     run only when every (byte & mask) == value
        "stop": [[addr, mask, value], ...]   when all of these hold, the hook ends for good
                                   (tested before "if"; it does not run in that frame)
        "once": true               end after the first frame it ran
        and what it does (any of):
        "write": [addr, hex]       write the bytes
        "copy": [dst, src, add(, mask)]  16-bit: word(dst) = (word(src) + add) & mask
        "copy8": [dst, src, add]   8-bit: byte(dst) = byte(src) + add

    Addresses are 24-bit hex strings (7E0128), masks and values hex bytes, add a signed
    integer, mask a hex word (default FFFF)."""
    out = []
    for x in job.get("hooks", ()):
        h = {"at": int(x.get("at", 0)), "until": int(x.get("until", 10 ** 9)), "every": int(x.get("every", 1)),
             "if": _hex_tests(x.get("if", ())), "stop": _hex_tests(x.get("stop", ())), "once": bool(x.get("once")),
             "done": False, "write": None, "copy": None, "copy8": None}
        if "write" in x:
            h["write"] = (int(x["write"][0], 16), bytes.fromhex(x["write"][1]))
        if "copy" in x:
            c = x["copy"]
            h["copy"] = (int(c[0], 16), int(c[1], 16), int(c[2]), int(c[3], 16) if len(c) > 3 else 0xFFFF)
        if "copy8" in x:
            c = x["copy8"]
            h["copy8"] = (int(c[0], 16), int(c[1], 16), int(c[2]))
        out.append(h)
    return out


def run_hooks(m, hooks, rel):
    """One frame of parse_hooks() hooks, rel frames after the action fired."""
    def holds(tests):
        return all((m.read(a) & mk) == v for a, mk, v in tests)
    for h in hooks:
        if h["done"] or rel < h["at"] or rel > h["until"] or (rel - h["at"]) % h["every"]:
            continue
        if h["stop"] and holds(h["stop"]):
            h["done"] = True
            continue
        if h["if"] and not holds(h["if"]):
            continue
        if h["write"]:
            poke(m, *h["write"])
        if h["copy"]:
            d, s, add, mask = h["copy"]
            v = ((m.read(s) | m.read(s + 1) << 8) + add) & mask
            m.write(d, v & 0xFF)
            m.write(d + 1, (v >> 8) & 0xFF)
        if h["copy8"]:
            d, s, add = h["copy8"]
            m.write(d, (m.read(s) + add) & 0xFF)
        if h["once"]:
            h["done"] = True


# ---- what a run must have done ------------------------------------------------------------------

class Executed(Requirement):
    def __init__(self, want):
        self.want = want

    def prepare(self, v, rom, image):
        return {"offs": [image(int(a.replace(":", ""), 16)) for a in ([v] if isinstance(v, str) else v)]}

    def finish(self, it, cdl):
        ran = [bool(cdl[o] & CDL_CODE) for o in it["offs"]]
        if self.want and len(ran) > 1 and not all(ran):
            it["text"] += " (not executed: number %s)" % ", ".join(str(i + 1) for i, r in enumerate(ran) if not r)
        return all(ran) if self.want else not any(ran)


class RamHolds(Requirement):
    def prepare(self, v, rom, image):
        tests = _ram_tests(v)
        if not tests:
            raise ValueError("a ram requirement names addresses 7E0000-7FFFFF: %r" % (v,))
        return {"tests": tests}

    def frame(self, it, w):
        return all(w[a] & mk == v for a, mk, v in it["tests"])


class Require:
    """job["require"]: what a run must have done to be the test its job claims to be. A list of
    dicts, one requirement each (plus an optional "why" text); every one must be met. An address
    is one of the original ROM ("C1:1ED4"); on a moved ROM the byte is looked up through that
    ROM's shift map.

        {"exec": "C1:1ED4"}          the instruction at the address was executed (a list: all of
                                     them), by the emulator's code/data log
        {"not_exec": "C1:1ED4"}      it was not (a list: none of them): a job that shows a test refusing
        {"ram": [[addr, mask, value], ...], "from": 0, "until": 10**9}
                                     (byte & mask) == value for all of them at one frame end,
                                     from / until counted from the action

    and the kinds of the plug-in (EmuGame.requirements). ram and most kinds of a plug-in look at the
    frames after the action fired; exec and not_exec at the whole run (nothing the job aims at runs
    in the few frames before)."""

    KINDS = {"exec": Executed(True), "not_exec": Executed(False), "ram": RamHolds(), **GAME.requirements}

    def __init__(self, reqs, rom, shift_map=None):
        """rom: the ROM's bytes; shift_map: path of its shift map (None: the original)."""
        self.items = []
        sm = load_shift_map(shift_map)

        def image(a):
            n = sm.image(a) if sm else M.rom_off(a)
            if n is None:
                raise ValueError("%06X is not in %s" % (a, shift_map or "the ROM"))
            return n
        for r in reqs or ():
            kind = [k for k in self.KINDS if k in r]
            extra = set(r) - set(self.KINDS) - {"why", "from", "until"}
            if len(kind) != 1 or extra or (set(r) & {"from", "until"} and kind != ["ram"]):
                raise ValueError("bad requirement %r (known: %s)" % (r, ", ".join(self.KINDS)))
            k = kind[0]
            it = {"kind": k, "text": self.text(r), "met": False,
                  "from": int(r.get("from", 0)), "until": int(r.get("until", 10 ** 9))}
            it.update(self.KINDS[k].prepare(r[k], rom, image))
            self.items.append(it)

    @staticmethod
    def text(r):
        return " ".join("%s=%s" % (k, r[k] if isinstance(r[k], (str, int)) else json.dumps(r[k]))
                        for k in r if k != "why")

    def frame(self, w, rel):
        """One frame end, rel frames after the action fired; w = WRAM bytes."""
        for it in self.items:
            if not it["met"] and it["from"] <= rel <= it["until"]:
                it["met"] = bool(self.KINDS[it["kind"]].frame(it, w))

    def finish(self, cdl):
        """After the run, with the emulator's code/data log of it. Returns the texts of the
        requirements that were not met."""
        for it in self.items:
            done = self.KINDS[it["kind"]].finish(it, cdl)
            if done is not None:
                it["met"] = done
        return [it["text"] for it in self.items if not it["met"]]


def run_job(m, job, tracer=None, timeout=600, on_frame_extra=None, require=None):
    """Run one job on an already loaded emulator (mesen.Mesen). Returns a result dict.

    require: a Require object, shown every frame end from the one after the action fired; the caller
    calls its finish() with the code/data log.

    The tracer (tracer.Tracer) is begun after the state is loaded and ended at the end, so
    the trace covers exactly this job."""
    from snesdis.emu import explore
    from snesdis.emu import inputs as inp
    if job.get("sram") or not job.get("state"):
        # power-on with a battery file (the load screen reads it); the ROM is loaded again
        m.load(m.rom_path, sram=rpath(job["sram"]) if job.get("sram") else None)
        # The trace logger only starts delivering rows after the reset code's XCE has run,
        # so the E flag the core reports now (1, before reset) would be wrong for the whole
        # trace: run one untraced frame first; E is 0 from then on.
        m.run(lambda m_, f: m_.set_input([]), 1)
    else:
        m.load_state(rpath(job["state"]))
    for addr, hexbytes in job.get("pokes", ()):
        poke(m, int(addr, 16), bytes.fromhex(hexbytes))
    action = Action(job["action"]) if job.get("action") else None
    if tracer:
        tracer.begin(m, int(m.cpu().EmulationMode))
    prof = job.get("profile", "none")
    rng = random.Random(job.get("seed", 1))
    gen = None
    ctx = _Ctx(m)
    if prof != "none":
        gen = explore.PROFILES[prof](rng, ctx, job.get("profile_opt", {}))
    repoke = [(int(a, 16), bytes.fromhex(h)) for a, h in job.get("repoke", ())]
    late = [(int(n), int(a, 16), bytes.fromhex(h)) for n, a, h in job.get("late_pokes", ())]
    hooks = parse_hooks(job)
    script_in = inp.InputSource.from_file(rpath(job["inputs"])) if job.get("inputs") else None
    gen2 = None
    if job.get("pad2"):                    # second controller (worker started with port2)
        gen2 = explore.PROFILES[job["pad2"]](random.Random(job.get("seed", 1) + 7), _Ctx(m), {})
    st = {"fired": None if action else 0}
    own = GAME.new_run(job)
    input_after = int(job.get("input_after", 0))

    def on_frame(m, f):
        if st.get("crash") is None:
            # A run that went wild (program counter in the header or the vectors of bank 0, where no
            # program is) ends here; its result says so and its coverage chunk must be left out of
            # the merge
            c = m.cpu()
            if c.K == 0 and c.PC >= GAME.wild_from:
                st["crash"] = "%d:%02X%04X" % (f, c.K, c.PC)
                return True
        w = m.ram()
        GAME.watch(own, w, f)
        if require is not None and st["fired"] is not None:
            require.frame(w, f - st["fired"])
        if st["fired"] is None and action.ready(w):
            action.start(m)
            st["fired"] = f
        if st["fired"] is not None:
            rel = f - st["fired"]
            for a, b in repoke:
                poke(m, a, b)
            for n, a, b in late:
                if rel == n:
                    poke(m, a, b)
            GAME.job_frame(m, own, job, w, rel)
            if hooks:
                run_hooks(m, hooks, rel)
        if on_frame_extra:
            on_frame_extra(m, f, w)
        mask = None
        if script_in is not None:
            mask, _ = script_in.next(None)
        if mask is None:
            mask = 0
            if gen is not None and st["fired"] is not None and f >= st["fired"] + input_after:
                mask = next(gen)
        m.set_input(inp.mask_to_names(mask))
        if gen2 is not None and st["fired"] is not None:
            m.set_input(inp.mask_to_names(next(gen2)), port=1)

    try:
        m.run(on_frame, int(job["frames"]), timeout=timeout)
    finally:
        if tracer:
            tracer.end(m)
    return {"id": job["id"], "fired": st["fired"], "wall": round(getattr(m, "wall", 0), 2), **GAME.result(own, m.ram()),
            **({"crash": st["crash"]} if st.get("crash") else {}), **({"casts": ctx.castlog} if ctx.castlog else {})}


class _Ctx:
    """The context object the input profiles expect."""
    def __init__(self, m):
        self.m = m
        self.pos = (0, 0)
        self.visits = {}
        self.cell_of = lambda x, y: (x // 32, y // 32)
        self.castlog = []           # what a profile wants kept in the job's result ("casts")
